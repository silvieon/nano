# I/O Contracts

| Boundary | Input | Output | Canonical format |
|---|---|---|---|
| User -> orchestrator | text | goal/context | UTF-8 |
| Orchestrator <-> LLM | prompt/context + tool catalog | decision | text + schema-constrained JSON |
| Orchestrator -> runtime | runtime plan | plan id, events, snapshots | gRPC `nano.runtime.v1.RuntimeService` |
| Runtime (call plane) <-> daemon | requests/events | results/control | gRPC `nano.service.v1.ToolService` |
| Runtime -> event store | events | replay/query | Protobuf (`RuntimeEvent`) in SQLite |
| Daemon -> journal | executions, events, object storage | replay/resume | Protobuf + JSON in SQLite |
| Event store -> analytics | event projections | datasets | CSV/JSON/Parquet |
| Daemon -> resource | resource-specific | resource-specific | HTTP/SSH/serial/filesystem/etc. |

Proto sources: `proto/nano/{common,service,runtime}/v1/`.

## Task lifecycle

Runtime view:

```text
PENDING -> READY -> RUNNING -> SUCCEEDED
                       |  ^
                       v  |   (retryable failure + retry budget left)
                      READY
                       |
                       +-> FAILED | CANCELLED
PENDING/READY -> SKIPPED   (an upstream task did not succeed)
RUNNING <-> PAUSED          (daemon-reported, via ControlTask)
```

Daemon view: `ACCEPTED -> RUNNING [<-> PAUSED] -> SUCCEEDED | FAILED | CANCELLED`.

A running task can emit HEARTBEAT and PROGRESS events. Heartbeats are telemetry/observations, not leases; they carry sequence 0 and are never stored or replayed.

A transport disconnect must not implicitly terminate a task. Only an explicit
`Control(CANCEL)` cancels; the runtime sends one when an attempt times out or
a task/plan is cancelled.

## Failure classes and retries

| Class | Retried by default |
|---|---|
| `TRANSIENT`, `TIMEOUT`, `UNAVAILABLE`, `RESOURCE` | yes, within `retry_limit` |
| `PERMANENT`, `INVALID_INPUT`, `CANCELLED` | no |

Daemons may override per error (`ErrorStatus.retryable`).

## Durable execution contract (daemons)

- `(task_id, attempt)` identifies one execution. A repeated `ExecuteStream`
  with the same pair re-attaches; `after_sequence` skips events already seen.
- The runtime uses `task_id = "<plan_id>/<task_id>"`.
- Durable events have a per-execution monotonically increasing `sequence`
  starting at 1.
- After a daemon restart, finished executions are replayed from the journal;
  interrupted executions are resumed (`resumable` operations) or fail with
  `INTERRUPTED` / `UNAVAILABLE` / retryable.
- `object_key` routes all work for one object to one daemon instance;
  `exclusive` operations for a key run one at a time.

## Data flow between tasks

The only dependency-bearing argument form is:

```json
{"ref": "<task_id>"}
{"ref": "<task_id>", "field": "candidates.0.url"}
```

Before dispatch, the runtime replaces it with the producer's output (or the
selected dotted field). Every `ref` must also appear in `depends_on`.

## Event envelope

Every runtime event contains:
- plan ID
- task ID (empty for plan-level events)
- monotonically increasing **per-plan** sequence (the resume cursor)
- timestamp
- typed payload (`oneof`: task state, forwarded tool event, plan state)

## Search results

Search-oriented daemons should return normalized candidates:

FOUND -> candidates + source/evidence metadata
NONE -> reason
AMBIGUOUS -> candidates

Each search tool may return its closest match. The orchestrator owns semantic arbitration when multiple tools return plausible objects.

## Long-running work

Start -> Accepted -> Progress*/Heartbeat* -> Result/Failure

Control operations can include Pause, Resume, Cancel.

Large artifacts should be references, not embedded repeatedly in event messages.
