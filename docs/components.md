# Components

What is built, part by part. [ARCHITECTURE.md](ARCHITECTURE.md) has the ideas behind it.

## 1. Orchestrator — Python

Owns semantic reasoning:
- interpret user goals
- decompose work
- construct/revise execution graphs
- arbitrate search results
- decide when evidence is sufficient
- synthesize the final response

Input: user text, runtime state, relevant event history, service capabilities
(the **tool catalog**, built from daemon `Describe` responses via the runtime's
`ListServices`).

Output: typed task-graph objects submitted to the runtime.

LLM output may be JSON constrained by a schema/Pydantic model. That JSON is immediately validated and converted to typed Python objects; it is not the RPC protocol.

The planning loop validates every graph deterministically. When a catalog is
supplied, it also rejects unknown services, unknown operations and missing
required arguments. Failures are fed back to the LLM as a structured repair
prompt.

The orchestrator never waits on tool execution: `RuntimeClient.submit` returns
as soon as the runtime has recorded the plan, and observation (`events`,
`wait`) is optional and resumable.

### Front doors: `nano` CLI and `nano-api`

Clients reach the orchestrator through two entry points that share the same
planning and submission code:

- `nano`: the command line (gRPC to the runtime).
- `nano-api`: a headless, stateless HTTP/JSON gateway for frontends. It
  exposes planning, submission, snapshots, control and resumable
  Server-Sent Event streams, with OpenAPI, bearer auth and CORS. Browsers
  cannot speak the runtime's gRPC, and the runtime should not own LLM
  configuration, so this is the only public surface. The runtime and daemons
  stay internal. Contract: [http-api.md](http-api.md).

```text
frontend ─HTTP/SSE─► nano-api ─gRPC─► nano-runtime ─gRPC─► daemons
```

## 2. Scheduler — Rust (`scheduler/`)

Owns deterministic execution:
- DAG readiness (in-degree counters, event-driven — no polling)
- parallel fan-out/fan-in
- bounded concurrency (plan-wide and per service)
- retries with exponential backoff, by failure class
- per-attempt timeouts
- cancellation (plan and task) and failure propagation (`SKIPPED` dependents)
- runtime resolution of `{"ref": task, "field": "a.b"}` data flow
- resume from persisted state after a restart

The engine is a library with an `Executor` trait. `nano-scheduler` (CLI) runs
it against a simulated executor for the deterministic fixtures, and
`nano-runtime` runs it against the gRPC call plane.

No LLM reasoning belongs here.

## 3. Call Plane — Rust (`call-plane/`)

Owns transport:
- gRPC client pool (lazy, keep-alive channels per endpoint)
- service registration/discovery: static config, Kubernetes StatefulSet
  expansion, daemon self-registration
- **durable-object routing**: `object_key` → exactly one replica (rendezvous hashing)
- request correlation (`task_id = <plan>/<task>`, `attempt`)
- streaming events and re-attachment after disconnects
- explicit `Control(CANCEL)` when an attempt is abandoned

It does not decide task meaning.

## 4. Runtime — Rust (`runtime/`)

`nano-runtime` composes scheduler + call plane + event store behind
`RuntimeService` (submit, observe, control, registry). One engine runs per
plan. Plans are recorded durably before `SubmitPlan` returns, and plans that
were running when the process stopped are resumed on start.

## 5. Daemons — language agnostic (`daemons/`)

Each daemon owns actual resource execution. A daemon may be Python, Rust, Go, C/C++, etc., provided it implements the protobuf service contract.

Daemons own resource state and continue independently of an orchestrator connection.

### Durable objects

Every daemon instance behaves like a set of durable objects, in the spirit of
Cloudflare Durable Objects:

| Property | Mechanism |
|---|---|
| One owner per object | runtime routes `object_key` to one replica by rendezvous hashing over the StatefulSet's stable pod names |
| Serialized access | `exclusive` operations take a per-key lock inside the owning daemon |
| Durable storage | `ctx.storage` key/value, persisted in the daemon's journal on its PVC |
| Survives disconnects | `(task_id, attempt)` executions are idempotent; streams re-attach with `after_sequence` |
| Survives restarts | journal replays finished results; `resumable` operations restart from their stored checkpoint; others fail as retryable `INTERRUPTED` |

The Python SDK (`daemons/sdk`) implements all of this; tool authors write
plain async handlers. `tools/echo-daemon` is a minimal Rust implementation of
the wire contract.

Implemented daemons: `filesystem`, `web-search`, `document`, `codegen`,
`pronsole` (PronsoleD adapter).

## 6. Event Store (`event-store/`)

Canonical format: Protobuf events (`nano.runtime.v1.RuntimeEvent`).

SQLite (WAL) with append-only event rows containing the serialized protobuf
payload, plus `plans`/`tasks` snapshot tables used for crash recovery. A
single writer thread batches commits so event volume never blocks scheduling.
Heartbeats are live telemetry only and are not stored.

Exports are projections:
- CSV: tabular analysis
- JSON: human/API interchange
- Parquet: analytics

## 7. Physical/API I/O

Daemons may touch HTTP, filesystem, SMB, SSH, serial/USB, printers, GPUs, etc. The orchestrator should not directly own these resource connections.

Local↔remote movement in the filesystem daemon is opt-in. Pushing to a remote
needs `transfer.allow_push` and pulling needs `transfer.allow_pull`; each must
be enabled globally and also allowed for that remote.

## Kubernetes mapping

See `deploy/kubernetes/`:

- `nano-runtime`: StatefulSet, 1 replica (single SQLite writer), PVC for state.
- each tool daemon: StatefulSet + headless Service + per-pod PVC → one
  durable-object shard per pod with a stable DNS identity
  (`nano-<svc>-<n>.nano-<svc>.nano.svc.cluster.local`).
- the runtime config lists each service as a StatefulSet reference and the
  runtime expands it to those pod names (`nano-runtime --check-config` prints
  the result).
- NetworkPolicies restrict daemon ingress to the runtime.
- Physical-resource daemons (pronsole) are pinned to their host with a node
  label, or may run outside the cluster and be reached over gRPC.

Every component remains runnable without Kubernetes (plain processes or
`deploy/docker/compose.yaml`).
