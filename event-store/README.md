# Event Store

Rust crate `nano-event-store`. Backend: SQLite (WAL). Schema: `schema.sql`.

- `events` — canonical append-only log of serialized `nano.runtime.v1.RuntimeEvent`,
  indexed by `(plan_id, sequence)`; replayable from any cursor.
- `plans` / `tasks` — snapshot projections used to resume in-flight plans
  after a runtime restart.

A single writer thread batches writes into one transaction per drain, so
event volume never blocks scheduling. Plan creation is acknowledged only once
durable, which is what makes `SubmitPlan` safe to fire and forget.

Possible later backends: PostgreSQL, NATS JetStream, Kafka/Redpanda, etc.

CSV/JSON/Parquet are export projections only.
