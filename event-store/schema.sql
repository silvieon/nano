-- Nano runtime event store (SQLite, WAL mode).
--
-- `events` is the canonical append-only log: one row per RuntimeEvent with
-- the serialized protobuf in `payload`. `plans` and `tasks` are snapshot
-- projections maintained alongside the log so the runtime can recover
-- in-flight plans after a restart without replaying every event.

CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    timestamp_unix_ms INTEGER NOT NULL,
    producer TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    payload BLOB NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_plan_sequence
ON events(plan_id, sequence);

CREATE INDEX IF NOT EXISTS idx_events_task_sequence
ON events(plan_id, task_id, sequence);

CREATE TABLE IF NOT EXISTS plans (
    plan_id TEXT PRIMARY KEY,
    state INTEGER NOT NULL,
    request BLOB NOT NULL,          -- serialized SubmitPlanRequest
    created_unix_ms INTEGER NOT NULL,
    updated_unix_ms INTEGER NOT NULL,
    last_sequence INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_plans_state ON plans(state);

CREATE TABLE IF NOT EXISTS tasks (
    plan_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    state INTEGER NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 0,
    output_json TEXT,
    error BLOB,                     -- serialized ErrorStatus
    artifacts_json TEXT,
    endpoint TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (plan_id, task_id)
);
