//! Nano runtime: the scheduler engine + call plane + event store behind the
//! `RuntimeService` gRPC API.
//!
//! Responsiveness / "set and forget" properties:
//!
//! * `SubmitPlan` returns as soon as the plan row is durable (one batched
//!   SQLite commit); execution happens on background tasks.
//! * Execution never depends on a connected client. Clients re-attach with
//!   `StreamPlanEvents(after_sequence)`; replay and live tail are stitched
//!   under one lock so no event is lost or duplicated.
//! * Plans that were running when the runtime stopped are resumed on start:
//!   completed tasks keep their outputs and in-flight attempts are
//!   re-dispatched with the same attempt number, so durable daemons
//!   re-attach instead of re-executing.

#![allow(clippy::result_large_err)]

pub mod convert;
pub mod service;

use std::{
    collections::{HashMap, VecDeque},
    sync::{Arc, Mutex, RwLock},
    time::Duration,
};

use nano_call_plane::{executor::CallEvent, GrpcExecutor, Registry, RuntimeConfig};
use nano_event_store::{EventStore, PlanRow, TaskRow};
use nano_proto::{common, json, runtime as rt, service as svc, time};
use nano_scheduler::{
    Engine, EngineConfig, EngineEvent, EngineHandle, ResumeState, RuntimePlan, RuntimeTask,
    TaskError, TaskSuccess,
};
use tokio::sync::{broadcast, mpsc};

use convert::{class_to_proto, task_error_to_status};

/// Finished plans kept in memory for fast reads (older ones are served from
/// the event store).
const FINISHED_PLAN_CACHE: usize = 256;

pub struct PlanEntry {
    pub plan_id: String,
    pub request: rt::SubmitPlanRequest,
    inner: Mutex<PlanInner>,
    tx: broadcast::Sender<rt::RuntimeEvent>,
    handle: Mutex<Option<EngineHandle>>,
}

struct PlanInner {
    state: rt::PlanState,
    tasks: Vec<rt::TaskSnapshot>,
    index: HashMap<String, usize>,
    /// Durable events retained for gap-free replay while the plan is live.
    events: Vec<rt::RuntimeEvent>,
    sequence: u64,
    created: i64,
    updated: i64,
    last_error: HashMap<String, TaskError>,
}

impl PlanEntry {
    pub fn snapshot(&self) -> rt::PlanSnapshot {
        let inner = self.inner.lock().unwrap();
        rt::PlanSnapshot {
            plan_id: self.plan_id.clone(),
            state: inner.state as i32,
            tasks: inner.tasks.clone(),
            created_unix_ms: inner.created,
            updated_unix_ms: inner.updated,
            labels: self
                .request
                .options
                .as_ref()
                .map(|o| o.labels.clone())
                .unwrap_or_default(),
            last_sequence: inner.sequence,
        }
    }

    pub fn task(&self, task_id: &str) -> Option<rt::TaskSnapshot> {
        let inner = self.inner.lock().unwrap();
        inner.index.get(task_id).map(|&i| inner.tasks[i].clone())
    }

    pub fn is_finished(&self) -> bool {
        self.inner.lock().unwrap().state != rt::PlanState::Running
    }

    /// Atomically take the retained events after `after` and subscribe to
    /// live events, so the caller sees every event exactly once.
    pub fn attach(
        &self,
        after: u64,
    ) -> (
        Vec<rt::RuntimeEvent>,
        broadcast::Receiver<rt::RuntimeEvent>,
        bool,
    ) {
        let inner = self.inner.lock().unwrap();
        let backlog = inner
            .events
            .iter()
            .filter(|e| e.sequence > after)
            .cloned()
            .collect();
        (
            backlog,
            self.tx.subscribe(),
            inner.state != rt::PlanState::Running,
        )
    }

    pub fn events_after(&self, after: u64) -> Vec<rt::RuntimeEvent> {
        self.inner
            .lock()
            .unwrap()
            .events
            .iter()
            .filter(|e| e.sequence > after)
            .cloned()
            .collect()
    }

    pub fn engine_handle(&self) -> Option<EngineHandle> {
        self.handle.lock().unwrap().clone()
    }
}

pub struct Runtime {
    pub config: RuntimeConfig,
    pub store: EventStore,
    pub executor: Arc<GrpcExecutor>,
    plans: RwLock<HashMap<String, Arc<PlanEntry>>>,
    finished: Mutex<VecDeque<String>>,
}

#[derive(Debug, thiserror::Error)]
pub enum SubmitError {
    #[error("invalid plan: {0}")]
    Invalid(String),
    #[error("event store: {0}")]
    Store(#[from] nano_event_store::StoreError),
}

impl Runtime {
    pub fn new(config: RuntimeConfig) -> Result<Arc<Self>, nano_event_store::StoreError> {
        let store = EventStore::open(
            std::path::Path::new(&config.runtime.state_dir).join("runtime.sqlite3"),
        )?;
        let registry = Arc::new(Registry::from_config(&config));
        let executor = Arc::new(GrpcExecutor::new(
            registry,
            Duration::from_millis(config.runtime.connect_grace_ms),
        ));
        Ok(Arc::new(Self {
            config,
            store,
            executor,
            plans: RwLock::new(HashMap::new()),
            finished: Mutex::new(VecDeque::new()),
        }))
    }

    pub fn registry(&self) -> &Arc<Registry> {
        self.executor.registry()
    }

    pub fn plan(&self, plan_id: &str) -> Option<Arc<PlanEntry>> {
        self.plans.read().unwrap().get(plan_id).cloned()
    }

    fn engine_config(&self, options: Option<&rt::PlanOptions>) -> EngineConfig {
        let rc = &self.config.runtime;
        EngineConfig {
            max_concurrency: options
                .map(|o| o.max_concurrency as usize)
                .filter(|&n| n > 0)
                .unwrap_or(rc.max_concurrency),
            service_limits: self.registry().service_limits(),
            fail_fast: options.map(|o| o.fail_fast).unwrap_or(false),
            retry_backoff_base_ms: rc.retry_backoff_base_ms,
            retry_backoff_max_ms: rc.retry_backoff_max_ms,
        }
    }

    /// Validate, persist and start a plan. Returns (plan_id, created).
    pub async fn submit(
        self: &Arc<Self>,
        mut request: rt::SubmitPlanRequest,
    ) -> Result<(String, bool), SubmitError> {
        if request.plan_id.is_empty() {
            request.plan_id = uuid::Uuid::new_v4().to_string();
        }
        let plan_id = request.plan_id.clone();

        if self.plan(&plan_id).is_some() {
            return Ok((plan_id, false));
        }

        let plan = to_runtime_plan(&request);
        nano_scheduler::validate_plan(&plan).map_err(|e| SubmitError::Invalid(e.to_string()))?;

        let now = time::now_ms();
        let created = self
            .store
            .create_plan(PlanRow {
                plan_id: plan_id.clone(),
                state: rt::PlanState::Running as i32,
                request: request.clone(),
                created_unix_ms: now,
                updated_unix_ms: now,
                last_sequence: 0,
            })
            .await?;
        if !created {
            return Ok((plan_id, false));
        }

        self.start(request, plan, HashMap::new(), Vec::new(), 0, now);
        Ok((plan_id, true))
    }

    /// Re-start plans that were running when the runtime last stopped.
    pub async fn recover(self: &Arc<Self>) -> Result<usize, nano_event_store::StoreError> {
        let active = self.store.load_active_plans().await?;
        let count = active.len();
        for row in active {
            let tasks = self.store.load_tasks(row.plan_id.clone()).await?;
            let events = self.store.load_events(row.plan_id.clone(), 0, None).await?;
            let mut resume = HashMap::new();
            for t in tasks {
                let state =
                    common::TaskState::try_from(t.state).unwrap_or(common::TaskState::Unspecified);
                let rs = match state {
                    common::TaskState::Succeeded => ResumeState::Succeeded(TaskSuccess {
                        output: t
                            .output_json
                            .as_deref()
                            .and_then(|s| serde_json::from_str(s).ok())
                            .unwrap_or_default(),
                        artifacts: t
                            .artifacts_json
                            .as_deref()
                            .and_then(|s| serde_json::from_str(s).ok())
                            .unwrap_or_default(),
                    }),
                    common::TaskState::Failed => ResumeState::Failed(TaskError::new(
                        nano_scheduler::FailureClass::Permanent,
                        "FAILED_BEFORE_RESTART",
                        t.error.map(|e| e.message).unwrap_or_default(),
                    )),
                    common::TaskState::Cancelled => ResumeState::Cancelled("before restart".into()),
                    common::TaskState::Skipped => ResumeState::Skipped("before restart".into()),
                    common::TaskState::Running
                    | common::TaskState::Accepted
                    | common::TaskState::Paused => ResumeState::InFlight {
                        attempt: t.attempt.max(1),
                    },
                    // Waiting for a retry: continue with the next attempt.
                    _ if t.attempt > 0 => ResumeState::InFlight {
                        attempt: t.attempt + 1,
                    },
                    _ => continue,
                };
                resume.insert(t.task_id, rs);
            }
            let plan = to_runtime_plan(&row.request);
            tracing::info!(plan_id = %row.plan_id, "resuming plan after restart");
            self.start(
                row.request,
                plan,
                resume,
                events,
                row.last_sequence,
                row.created_unix_ms,
            );
        }
        Ok(count)
    }

    fn start(
        self: &Arc<Self>,
        request: rt::SubmitPlanRequest,
        plan: RuntimePlan,
        resume: HashMap<String, ResumeState>,
        prior_events: Vec<rt::RuntimeEvent>,
        sequence: u64,
        created: i64,
    ) {
        let plan_id = request.plan_id.clone();
        let mut tasks = Vec::with_capacity(plan.tasks.len());
        let mut index = HashMap::new();
        for (i, t) in plan.tasks.iter().enumerate() {
            index.insert(t.id.clone(), i);
            let (state, output) = match resume.get(&t.id) {
                Some(ResumeState::Succeeded(s)) => (
                    common::TaskState::Succeeded,
                    Some(json::to_struct(&s.output)),
                ),
                Some(ResumeState::Failed(_)) => (common::TaskState::Failed, None),
                Some(ResumeState::Cancelled(_)) => (common::TaskState::Cancelled, None),
                Some(ResumeState::Skipped(_)) => (common::TaskState::Skipped, None),
                _ => (common::TaskState::Pending, None),
            };
            tasks.push(rt::TaskSnapshot {
                task_id: t.id.clone(),
                service: t.service.clone(),
                operation: t.operation.clone(),
                state: state as i32,
                attempt: match resume.get(&t.id) {
                    Some(ResumeState::InFlight { attempt }) => attempt.saturating_sub(1),
                    _ => 0,
                },
                output,
                depends_on: t.depends_on.clone(),
                object_key: t.object_key.clone(),
                ..Default::default()
            });
        }

        let (tx, _) = broadcast::channel(1024);
        let entry = Arc::new(PlanEntry {
            plan_id: plan_id.clone(),
            request: request.clone(),
            inner: Mutex::new(PlanInner {
                state: rt::PlanState::Running,
                tasks,
                index,
                events: prior_events,
                sequence,
                created,
                updated: time::now_ms(),
                last_error: HashMap::new(),
            }),
            tx,
            handle: Mutex::new(None),
        });

        let (ev_tx, ev_rx) = mpsc::unbounded_channel();
        let (engine, handle) = Engine::new(
            plan_id.clone(),
            plan,
            self.executor.clone(),
            self.engine_config(request.options.as_ref()),
            ev_tx,
        )
        .expect("plan validated before start");
        let engine = engine.with_resume(resume);

        // Register before the engine runs so readers can attach immediately.
        {
            *entry.handle.lock().unwrap() = Some(handle);
            self.plans
                .write()
                .unwrap()
                .insert(plan_id.clone(), entry.clone());

            let rt = self.clone();
            let pump_entry = entry.clone();
            tokio::spawn(async move { rt.pump(pump_entry, ev_rx).await });
            tokio::spawn(async move {
                engine.run().await;
            });
        }
    }

    /// Convert engine events into runtime events: update the snapshot,
    /// persist, and fan out to subscribers.
    async fn pump(
        self: Arc<Self>,
        entry: Arc<PlanEntry>,
        mut rx: mpsc::UnboundedReceiver<EngineEvent<CallEvent>>,
    ) {
        while let Some(event) = rx.recv().await {
            let finished = matches!(event, EngineEvent::PlanFinished { .. });
            self.apply(&entry, event);
            if finished {
                self.store.flush().await;
                self.retire(&entry.plan_id);
                break;
            }
        }
    }

    fn retire(&self, plan_id: &str) {
        let mut finished = self.finished.lock().unwrap();
        finished.push_back(plan_id.to_string());
        while finished.len() > FINISHED_PLAN_CACHE {
            if let Some(old) = finished.pop_front() {
                self.plans.write().unwrap().remove(&old);
            }
        }
    }

    fn apply(&self, entry: &PlanEntry, event: EngineEvent<CallEvent>) {
        use rt::runtime_event::Payload;
        let mut inner = entry.inner.lock().unwrap();
        let now = time::now_ms();
        inner.updated = now;

        let task_event = |state: common::TaskState,
                          attempt: u32,
                          message: String,
                          error: Option<common::ErrorStatus>,
                          output: Option<prost_types::Struct>| {
            Payload::TaskState(rt::TaskStateEvent {
                state: state as i32,
                attempt,
                message,
                error,
                output,
                endpoint: String::new(),
            })
        };

        let (task_id, payload, persist): (String, Payload, bool) = match event {
            EngineEvent::Ready { task_id } => {
                let attempt = inner.task_mut(&task_id).map(|t| t.attempt).unwrap_or(0);
                if attempt > 0 {
                    // READY after a failed attempt is reported by RetryScheduled.
                    return;
                }
                inner.set_state(&task_id, common::TaskState::Ready);
                (
                    task_id,
                    task_event(common::TaskState::Ready, 0, String::new(), None, None),
                    true,
                )
            }
            EngineEvent::Started {
                task_id, attempt, ..
            } => {
                if let Some(t) = inner.task_mut(&task_id) {
                    t.state = common::TaskState::Running as i32;
                    t.attempt = attempt;
                    t.error = None;
                }
                (
                    task_id,
                    task_event(
                        common::TaskState::Running,
                        attempt,
                        String::new(),
                        None,
                        None,
                    ),
                    true,
                )
            }
            EngineEvent::AttemptFailed { task_id, error, .. } => {
                inner.last_error.insert(task_id, error);
                return;
            }
            EngineEvent::RetryScheduled {
                task_id,
                next_attempt,
                remaining,
                delay_ms,
            } => {
                let err = inner
                    .last_error
                    .remove(&task_id)
                    .map(|e| task_error_to_status(&e));
                if let Some(t) = inner.task_mut(&task_id) {
                    t.state = common::TaskState::Ready as i32;
                    t.error = err.clone();
                }
                let attempt = next_attempt - 1;
                (
                    task_id,
                    task_event(
                        common::TaskState::Ready,
                        attempt,
                        format!("retrying as attempt {next_attempt} in {delay_ms} ms ({remaining} retries left)"),
                        err,
                        None,
                    ),
                    true,
                )
            }
            EngineEvent::Succeeded {
                task_id,
                attempt,
                result,
            } => {
                let out = json::to_struct(&result.output);
                let artifacts = convert::artifacts_from_json(&result.artifacts);
                if let Some(t) = inner.task_mut(&task_id) {
                    t.state = common::TaskState::Succeeded as i32;
                    t.output = Some(out.clone());
                    t.artifacts = artifacts;
                    t.error = None;
                }
                inner.last_error.remove(&task_id);
                (
                    task_id,
                    task_event(
                        common::TaskState::Succeeded,
                        attempt,
                        String::new(),
                        None,
                        Some(out),
                    ),
                    true,
                )
            }
            EngineEvent::Failed {
                task_id,
                attempt,
                error,
            } => {
                let status = task_error_to_status(&error);
                if let Some(t) = inner.task_mut(&task_id) {
                    t.state = common::TaskState::Failed as i32;
                    t.error = Some(status.clone());
                }
                inner.last_error.remove(&task_id);
                (
                    task_id,
                    task_event(
                        common::TaskState::Failed,
                        attempt,
                        error.message.clone(),
                        Some(status),
                        None,
                    ),
                    true,
                )
            }
            EngineEvent::Skipped { task_id, cause } => {
                inner.set_state(&task_id, common::TaskState::Skipped);
                (
                    task_id,
                    task_event(common::TaskState::Skipped, 0, cause, None, None),
                    true,
                )
            }
            EngineEvent::Cancelled { task_id, reason } => {
                let status = common::ErrorStatus {
                    code: "CANCELLED".into(),
                    message: reason.clone(),
                    failure_class: class_to_proto(nano_scheduler::FailureClass::Cancelled) as i32,
                    retryable: false,
                    details: Default::default(),
                };
                if let Some(t) = inner.task_mut(&task_id) {
                    t.state = common::TaskState::Cancelled as i32;
                    t.error = Some(status.clone());
                }
                (
                    task_id,
                    task_event(common::TaskState::Cancelled, 0, reason, Some(status), None),
                    true,
                )
            }
            EngineEvent::Tool {
                task_id,
                event:
                    CallEvent::Routed {
                        endpoint,
                        object_key,
                        ..
                    },
            } => {
                if let Some(t) = inner.task_mut(&task_id) {
                    t.endpoint = endpoint;
                    t.object_key = object_key;
                }
                self.persist_task(entry, &inner, &task_id);
                return;
            }
            EngineEvent::Tool {
                task_id,
                event: CallEvent::Daemon(ev),
            } => {
                let heartbeat = matches!(
                    ev.payload,
                    Some(svc::execution_event::Payload::Heartbeat(_))
                );
                if let Some(svc::execution_event::Payload::Status(s)) = &ev.payload {
                    if s.state == common::TaskState::Paused as i32
                        || s.state == common::TaskState::Running as i32
                    {
                        inner.set_state(&task_id, common::TaskState::try_from(s.state).unwrap());
                    }
                }
                (task_id, Payload::ToolEvent(ev), !heartbeat)
            }
            EngineEvent::PlanFinished { state } => {
                let ps = match state {
                    nano_scheduler::PlanState::Succeeded => rt::PlanState::Succeeded,
                    nano_scheduler::PlanState::Failed => rt::PlanState::Failed,
                    nano_scheduler::PlanState::Cancelled => rt::PlanState::Cancelled,
                };
                inner.state = ps;
                self.store.set_plan_state(&entry.plan_id, ps as i32, now);
                (
                    String::new(),
                    Payload::PlanState(rt::PlanStateEvent {
                        state: ps as i32,
                        message: String::new(),
                    }),
                    true,
                )
            }
        };

        // Heartbeats are live telemetry: not sequenced, retained or stored.
        let sequence = if persist {
            inner.sequence += 1;
            inner.sequence
        } else {
            0
        };
        let event = rt::RuntimeEvent {
            plan_id: entry.plan_id.clone(),
            sequence,
            task_id: task_id.clone(),
            timestamp: Some(time::now()),
            payload: Some(payload),
        };
        if persist {
            if !task_id.is_empty() {
                self.persist_task(entry, &inner, &task_id);
            }
            self.store.append(event.clone());
            inner.events.push(event.clone());
        }
        let _ = entry.tx.send(event);
    }

    fn persist_task(&self, entry: &PlanEntry, inner: &PlanInner, task_id: &str) {
        let Some(&i) = inner.index.get(task_id) else {
            return;
        };
        let t = &inner.tasks[i];
        self.store.upsert_task(TaskRow {
            plan_id: entry.plan_id.clone(),
            task_id: t.task_id.clone(),
            state: t.state,
            attempt: t.attempt,
            output_json: t.output.as_ref().map(|s| json::from_struct(s).to_string()),
            error: t.error.clone(),
            artifacts_json: Some(convert::artifacts_to_json(&t.artifacts).to_string()),
            endpoint: t.endpoint.clone(),
        });
    }

    /// Snapshot from memory, else reconstructed from the store.
    pub async fn get_plan(&self, plan_id: &str) -> Option<rt::PlanSnapshot> {
        if let Some(entry) = self.plan(plan_id) {
            return Some(entry.snapshot());
        }
        let row = self.store.load_plan(plan_id.to_string()).await.ok()??;
        let tasks = self.store.load_tasks(plan_id.to_string()).await.ok()?;
        let by_id: HashMap<_, _> = tasks.into_iter().map(|t| (t.task_id.clone(), t)).collect();
        Some(rt::PlanSnapshot {
            plan_id: row.plan_id.clone(),
            state: row.state,
            tasks: row
                .request
                .tasks
                .iter()
                .map(|pt| {
                    let stored = by_id.get(&pt.task_id);
                    rt::TaskSnapshot {
                        task_id: pt.task_id.clone(),
                        service: pt.service.clone(),
                        operation: pt.operation.clone(),
                        state: stored
                            .map(|s| s.state)
                            .unwrap_or(common::TaskState::Pending as i32),
                        attempt: stored.map(|s| s.attempt).unwrap_or(0),
                        output: stored
                            .and_then(|s| s.output_json.as_deref())
                            .and_then(|j| serde_json::from_str(j).ok())
                            .map(|v| json::to_struct(&v)),
                        artifacts: stored
                            .and_then(|s| s.artifacts_json.as_deref())
                            .and_then(|j| serde_json::from_str::<Vec<serde_json::Value>>(j).ok())
                            .map(|v| convert::artifacts_from_json(&v))
                            .unwrap_or_default(),
                        error: stored.and_then(|s| s.error.clone()),
                        depends_on: pt.depends_on.clone(),
                        object_key: pt.object_key.clone(),
                        endpoint: stored.map(|s| s.endpoint.clone()).unwrap_or_default(),
                    }
                })
                .collect(),
            created_unix_ms: row.created_unix_ms,
            updated_unix_ms: row.updated_unix_ms,
            labels: row
                .request
                .options
                .as_ref()
                .map(|o| o.labels.clone())
                .unwrap_or_default(),
            last_sequence: row.last_sequence,
        })
    }
}

impl PlanInner {
    fn task_mut(&mut self, task_id: &str) -> Option<&mut rt::TaskSnapshot> {
        let i = *self.index.get(task_id)?;
        self.tasks.get_mut(i)
    }

    fn set_state(&mut self, task_id: &str, state: common::TaskState) {
        if let Some(t) = self.task_mut(task_id) {
            t.state = state as i32;
        }
    }
}

pub fn to_runtime_plan(request: &rt::SubmitPlanRequest) -> RuntimePlan {
    RuntimePlan {
        version: 1,
        tasks: request
            .tasks
            .iter()
            .map(|t| RuntimeTask {
                id: t.task_id.clone(),
                service: t.service.clone(),
                operation: t.operation.clone(),
                arguments: json::from_opt_struct(t.arguments.as_ref()),
                depends_on: t.depends_on.clone(),
                timeout_ms: if t.timeout_ms == 0 {
                    nano_scheduler::plan::default_timeout()
                } else {
                    t.timeout_ms
                },
                retry_limit: t.retry_limit,
                object_key: t.object_key.clone(),
            })
            .collect(),
    }
}
