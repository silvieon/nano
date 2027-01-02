//! Append-only SQLite event store for the Nano runtime.
//!
//! * Writes go through one dedicated writer thread that drains its queue in
//!   batches and commits each batch in a single transaction (WAL mode), so
//!   high-frequency progress events never block the scheduler.
//! * Plan creation is acknowledged only after it is durable, which is what
//!   makes `SubmitPlan` safe to treat as "set and forget".
//! * Reads use a separate connection; WAL lets them run concurrently with
//!   the writer.

use std::{
    path::{Path, PathBuf},
    sync::{mpsc as std_mpsc, Arc, Mutex},
    thread,
};

use nano_proto::{common, runtime as rt};
use prost::Message;
use rusqlite::{params, Connection, OptionalExtension};
use thiserror::Error;
use tokio::sync::oneshot;

pub const SCHEMA: &str = include_str!("../schema.sql");
pub const SCHEMA_VERSION: u32 = 1;

#[derive(Debug, Error)]
pub enum StoreError {
    #[error("sqlite: {0}")]
    Sqlite(#[from] rusqlite::Error),
    #[error("decode: {0}")]
    Decode(#[from] prost::DecodeError),
    #[error("event store writer has stopped")]
    Closed,
    #[error("join: {0}")]
    Join(String),
}

pub type Result<T> = std::result::Result<T, StoreError>;

#[derive(Debug, Clone)]
pub struct TaskRow {
    pub plan_id: String,
    pub task_id: String,
    pub state: i32,
    pub attempt: u32,
    pub output_json: Option<String>,
    pub error: Option<common::ErrorStatus>,
    pub artifacts_json: Option<String>,
    pub endpoint: String,
}

#[derive(Debug, Clone)]
pub struct PlanRow {
    pub plan_id: String,
    pub state: i32,
    pub request: rt::SubmitPlanRequest,
    pub created_unix_ms: i64,
    pub updated_unix_ms: i64,
    pub last_sequence: u64,
}

enum Write {
    CreatePlan {
        row: PlanRow,
        ack: oneshot::Sender<Result<bool>>,
    },
    PlanState {
        plan_id: String,
        state: i32,
        updated: i64,
    },
    Task(TaskRow),
    Event(rt::RuntimeEvent),
    Flush(oneshot::Sender<()>),
}

#[derive(Clone)]
pub struct EventStore {
    tx: std_mpsc::Sender<Write>,
    reader: Arc<Mutex<Connection>>,
    path: PathBuf,
}

fn open(path: &Path) -> Result<Connection> {
    let conn = Connection::open(path)?;
    conn.pragma_update(None, "journal_mode", "WAL")?;
    conn.pragma_update(None, "synchronous", "NORMAL")?;
    conn.pragma_update(None, "busy_timeout", 5000)?;
    conn.execute_batch(SCHEMA)?;
    Ok(conn)
}

fn event_type(e: &rt::RuntimeEvent) -> &'static str {
    use rt::runtime_event::Payload;
    match &e.payload {
        Some(Payload::TaskState(_)) => "task_state",
        Some(Payload::ToolEvent(_)) => "tool_event",
        Some(Payload::PlanState(_)) => "plan_state",
        None => "unknown",
    }
}

impl EventStore {
    /// Open (or create) the store. Use `":memory:"`-like temp paths in tests.
    pub fn open(path: impl Into<PathBuf>) -> Result<Self> {
        let path = path.into();
        if let Some(parent) = path.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        let writer = open(&path)?;
        let reader = open(&path)?;
        let (tx, rx) = std_mpsc::channel::<Write>();

        thread::Builder::new()
            .name("nano-event-store".into())
            .spawn(move || writer_loop(writer, rx))
            .expect("spawn event store writer");

        Ok(Self {
            tx,
            reader: Arc::new(Mutex::new(reader)),
            path,
        })
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Durably record a new plan. Returns `false` if the plan ID already
    /// existed (idempotent resubmission).
    pub async fn create_plan(&self, row: PlanRow) -> Result<bool> {
        let (ack, rx) = oneshot::channel();
        self.tx
            .send(Write::CreatePlan { row, ack })
            .map_err(|_| StoreError::Closed)?;
        rx.await.map_err(|_| StoreError::Closed)?
    }

    pub fn set_plan_state(&self, plan_id: &str, state: i32, updated: i64) {
        let _ = self.tx.send(Write::PlanState {
            plan_id: plan_id.into(),
            state,
            updated,
        });
    }

    pub fn upsert_task(&self, row: TaskRow) {
        let _ = self.tx.send(Write::Task(row));
    }

    pub fn append(&self, event: rt::RuntimeEvent) {
        let _ = self.tx.send(Write::Event(event));
    }

    /// Wait until every write queued before this call is committed.
    pub async fn flush(&self) {
        let (ack, rx) = oneshot::channel();
        if self.tx.send(Write::Flush(ack)).is_ok() {
            let _ = rx.await;
        }
    }

    async fn read<T: Send + 'static>(
        &self,
        f: impl FnOnce(&Connection) -> Result<T> + Send + 'static,
    ) -> Result<T> {
        let reader = self.reader.clone();
        tokio::task::spawn_blocking(move || {
            let conn = reader.lock().expect("reader poisoned");
            f(&conn)
        })
        .await
        .map_err(|e| StoreError::Join(e.to_string()))?
    }

    pub async fn load_plan(&self, plan_id: String) -> Result<Option<PlanRow>> {
        self.read(move |c| {
            c.query_row(
                "SELECT plan_id, state, request, created_unix_ms, updated_unix_ms, last_sequence
                 FROM plans WHERE plan_id = ?1",
                params![plan_id],
                plan_from_row,
            )
            .optional()?
            .transpose()
        })
        .await
    }

    /// Plans whose state is RUNNING (i.e. must be resumed after restart).
    pub async fn load_active_plans(&self) -> Result<Vec<PlanRow>> {
        self.read(|c| {
            let mut stmt = c.prepare(
                "SELECT plan_id, state, request, created_unix_ms, updated_unix_ms, last_sequence
                 FROM plans WHERE state = ?1 ORDER BY created_unix_ms",
            )?;
            let rows = stmt
                .query_map(params![rt::PlanState::Running as i32], plan_from_row)?
                .collect::<std::result::Result<Vec<_>, _>>()?;
            rows.into_iter().collect()
        })
        .await
    }

    pub async fn list_plans(&self, limit: u32, active_only: bool) -> Result<Vec<PlanRow>> {
        self.read(move |c| {
            let sql = if active_only {
                "SELECT plan_id, state, request, created_unix_ms, updated_unix_ms, last_sequence
                 FROM plans WHERE state = 1 ORDER BY created_unix_ms DESC LIMIT ?1"
            } else {
                "SELECT plan_id, state, request, created_unix_ms, updated_unix_ms, last_sequence
                 FROM plans ORDER BY created_unix_ms DESC LIMIT ?1"
            };
            let mut stmt = c.prepare(sql)?;
            let rows = stmt
                .query_map(params![limit.max(1)], plan_from_row)?
                .collect::<std::result::Result<Vec<_>, _>>()?;
            rows.into_iter().collect()
        })
        .await
    }

    pub async fn load_tasks(&self, plan_id: String) -> Result<Vec<TaskRow>> {
        self.read(move |c| {
            let mut stmt = c.prepare(
                "SELECT plan_id, task_id, state, attempt, output_json, error, artifacts_json, endpoint
                 FROM tasks WHERE plan_id = ?1",
            )?;
            let rows = stmt
                .query_map(params![plan_id], |r| {
                    let error: Option<Vec<u8>> = r.get(5)?;
                    Ok((
                        TaskRow {
                            plan_id: r.get(0)?,
                            task_id: r.get(1)?,
                            state: r.get(2)?,
                            attempt: r.get(3)?,
                            output_json: r.get(4)?,
                            error: None,
                            artifacts_json: r.get(6)?,
                            endpoint: r.get(7)?,
                        },
                        error,
                    ))
                })?
                .collect::<std::result::Result<Vec<_>, _>>()?;
            rows.into_iter()
                .map(|(mut row, err)| {
                    if let Some(bytes) = err {
                        row.error = Some(common::ErrorStatus::decode(bytes.as_slice())?);
                    }
                    Ok(row)
                })
                .collect()
        })
        .await
    }

    /// Stored events for a plan with `sequence > after`, in order.
    pub async fn load_events(
        &self,
        plan_id: String,
        after: u64,
        task_id: Option<String>,
    ) -> Result<Vec<rt::RuntimeEvent>> {
        self.read(move |c| {
            let mut out = Vec::new();
            let mut push = |bytes: Vec<u8>| -> Result<()> {
                out.push(rt::RuntimeEvent::decode(bytes.as_slice())?);
                Ok(())
            };
            match task_id {
                Some(t) => {
                    let mut stmt = c.prepare(
                        "SELECT payload FROM events WHERE plan_id = ?1 AND task_id = ?2 AND sequence > ?3
                         ORDER BY sequence",
                    )?;
                    let rows = stmt.query_map(params![plan_id, t, after as i64], |r| r.get(0))?;
                    for b in rows {
                        push(b?)?;
                    }
                }
                None => {
                    let mut stmt = c.prepare(
                        "SELECT payload FROM events WHERE plan_id = ?1 AND sequence > ?2 ORDER BY sequence",
                    )?;
                    let rows = stmt.query_map(params![plan_id, after as i64], |r| r.get(0))?;
                    for b in rows {
                        push(b?)?;
                    }
                }
            }
            Ok(out)
        })
        .await
    }
}

fn plan_from_row(r: &rusqlite::Row<'_>) -> rusqlite::Result<Result<PlanRow>> {
    let bytes: Vec<u8> = r.get(2)?;
    let plan_id: String = r.get(0)?;
    let state: i32 = r.get(1)?;
    let created: i64 = r.get(3)?;
    let updated: i64 = r.get(4)?;
    let last: i64 = r.get(5)?;
    Ok(rt::SubmitPlanRequest::decode(bytes.as_slice())
        .map(|request| PlanRow {
            plan_id,
            state,
            request,
            created_unix_ms: created,
            updated_unix_ms: updated,
            last_sequence: last as u64,
        })
        .map_err(StoreError::from))
}

fn writer_loop(mut conn: Connection, rx: std_mpsc::Receiver<Write>) {
    const MAX_BATCH: usize = 512;
    while let Ok(first) = rx.recv() {
        let mut batch = vec![first];
        while batch.len() < MAX_BATCH {
            match rx.try_recv() {
                Ok(w) => batch.push(w),
                Err(_) => break,
            }
        }

        let mut acks = Vec::new();
        let mut flushes = Vec::new();
        let result = (|| -> rusqlite::Result<()> {
            let tx = conn.transaction()?;
            for w in batch {
                match w {
                    Write::CreatePlan { row, ack } => {
                        let inserted = tx.execute(
                            "INSERT OR IGNORE INTO plans
                             (plan_id, state, request, created_unix_ms, updated_unix_ms, last_sequence)
                             VALUES (?1, ?2, ?3, ?4, ?5, 0)",
                            params![
                                row.plan_id,
                                row.state,
                                row.request.encode_to_vec(),
                                row.created_unix_ms,
                                row.updated_unix_ms
                            ],
                        )?;
                        acks.push((ack, inserted > 0));
                    }
                    Write::PlanState {
                        plan_id,
                        state,
                        updated,
                    } => {
                        tx.execute(
                            "UPDATE plans SET state = ?2, updated_unix_ms = ?3 WHERE plan_id = ?1",
                            params![plan_id, state, updated],
                        )?;
                    }
                    Write::Task(t) => {
                        tx.execute(
                            "INSERT INTO tasks
                             (plan_id, task_id, state, attempt, output_json, error, artifacts_json, endpoint)
                             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)
                             ON CONFLICT(plan_id, task_id) DO UPDATE SET
                               state = excluded.state, attempt = excluded.attempt,
                               output_json = excluded.output_json, error = excluded.error,
                               artifacts_json = excluded.artifacts_json, endpoint = excluded.endpoint",
                            params![
                                t.plan_id,
                                t.task_id,
                                t.state,
                                t.attempt,
                                t.output_json,
                                t.error.map(|e| e.encode_to_vec()),
                                t.artifacts_json,
                                t.endpoint
                            ],
                        )?;
                    }
                    Write::Event(e) => {
                        let ts = e
                            .timestamp
                            .as_ref()
                            .map(|t| t.seconds * 1000 + (t.nanos / 1_000_000) as i64)
                            .unwrap_or(0);
                        let event_id = format!("{}:{}", e.plan_id, e.sequence);
                        tx.execute(
                            "INSERT OR IGNORE INTO events
                             (event_id, plan_id, task_id, sequence, timestamp_unix_ms, producer,
                              schema_version, event_type, payload)
                             VALUES (?1, ?2, ?3, ?4, ?5, 'nano-runtime', ?6, ?7, ?8)",
                            params![
                                event_id,
                                e.plan_id,
                                e.task_id,
                                e.sequence as i64,
                                ts,
                                SCHEMA_VERSION,
                                event_type(&e),
                                e.encode_to_vec()
                            ],
                        )?;
                        tx.execute(
                            "UPDATE plans SET last_sequence = MAX(last_sequence, ?2), updated_unix_ms = ?3
                             WHERE plan_id = ?1",
                            params![e.plan_id, e.sequence as i64, ts],
                        )?;
                    }
                    Write::Flush(ack) => flushes.push(ack),
                }
            }
            tx.commit()
        })();

        match result {
            Ok(()) => {
                for (ack, inserted) in acks {
                    let _ = ack.send(Ok(inserted));
                }
            }
            Err(e) => {
                tracing::error!("event store batch failed: {e}");
                for (ack, _) in acks {
                    let _ = ack.send(Err(StoreError::Sqlite(rusqlite::Error::InvalidQuery)));
                }
            }
        }
        for f in flushes {
            let _ = f.send(());
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use nano_proto::{json, time};

    fn temp_db(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("nano-es-{}-{}", name, std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        dir.join("events.sqlite3")
    }

    fn event(plan: &str, seq: u64, task: &str) -> rt::RuntimeEvent {
        rt::RuntimeEvent {
            plan_id: plan.into(),
            sequence: seq,
            task_id: task.into(),
            timestamp: Some(time::now()),
            payload: Some(rt::runtime_event::Payload::TaskState(rt::TaskStateEvent {
                state: common::TaskState::Running as i32,
                attempt: 1,
                ..Default::default()
            })),
        }
    }

    #[tokio::test]
    async fn plan_creation_is_idempotent_and_durable() {
        let path = temp_db("idem");
        let store = EventStore::open(&path).unwrap();
        let row = PlanRow {
            plan_id: "p1".into(),
            state: rt::PlanState::Running as i32,
            request: rt::SubmitPlanRequest {
                plan_id: "p1".into(),
                ..Default::default()
            },
            created_unix_ms: 1,
            updated_unix_ms: 1,
            last_sequence: 0,
        };
        assert!(store.create_plan(row.clone()).await.unwrap());
        assert!(!store.create_plan(row).await.unwrap());

        // A second store on the same file sees the plan (durability).
        let reopened = EventStore::open(&path).unwrap();
        let active = reopened.load_active_plans().await.unwrap();
        assert_eq!(active.len(), 1);
        assert_eq!(active[0].plan_id, "p1");
    }

    #[tokio::test]
    async fn events_replay_in_order_after_cursor_and_by_task() {
        let store = EventStore::open(temp_db("replay")).unwrap();
        store
            .create_plan(PlanRow {
                plan_id: "p".into(),
                state: 1,
                request: Default::default(),
                created_unix_ms: 0,
                updated_unix_ms: 0,
                last_sequence: 0,
            })
            .await
            .unwrap();
        for seq in 1..=50u64 {
            store.append(event("p", seq, if seq % 2 == 0 { "even" } else { "odd" }));
        }
        store.flush().await;
        let after = store.load_events("p".into(), 40, None).await.unwrap();
        assert_eq!(
            after.iter().map(|e| e.sequence).collect::<Vec<_>>(),
            (41..=50).collect::<Vec<_>>()
        );
        let even = store
            .load_events("p".into(), 0, Some("even".into()))
            .await
            .unwrap();
        assert_eq!(even.len(), 25);
        assert_eq!(
            store
                .load_plan("p".into())
                .await
                .unwrap()
                .unwrap()
                .last_sequence,
            50
        );
    }

    #[tokio::test]
    async fn task_rows_upsert_with_output_and_error() {
        let store = EventStore::open(temp_db("tasks")).unwrap();
        let mut row = TaskRow {
            plan_id: "p".into(),
            task_id: "t".into(),
            state: common::TaskState::Running as i32,
            attempt: 1,
            output_json: None,
            error: None,
            artifacts_json: None,
            endpoint: "http://a".into(),
        };
        store.upsert_task(row.clone());
        row.state = common::TaskState::Failed as i32;
        row.attempt = 2;
        row.output_json = Some(
            serde_json::to_string(&json::from_struct(&json::to_struct(
                &serde_json::json!({"x": 1}),
            )))
            .unwrap(),
        );
        row.error = Some(common::ErrorStatus {
            code: "E".into(),
            ..Default::default()
        });
        store.upsert_task(row);
        store.flush().await;
        let rows = store.load_tasks("p".into()).await.unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].attempt, 2);
        assert_eq!(rows[0].error.as_ref().unwrap().code, "E");
    }
}
