# Nano HTTP API (`nano-api`)

`nano-api` is the one service a frontend talks to. It runs headless next to
the runtime and exposes planning, submission, observation and control as
HTTP/JSON, with live progress as Server-Sent Events. The runtime and the tool
daemons stay internal and speak gRPC only.

```text
browser / app ──HTTP+SSE──► nano-api ──gRPC──► nano-runtime ──gRPC──► tool daemons
                             (stateless,        (event store,          (durable-object
                              N replicas)        1 replica)             shards)
```

This is the endpoint reference. For a walkthrough (chat, streaming, the device
workflow, examples in curl, JavaScript and Python), see [api-guide.md](api-guide.md).

The contract is checked in as [openapi.json](openapi.json); regenerate it with
`python tools/scripts/gen_openapi.py`, and a test fails if it drifts. The live
schema is also served at `/openapi.json`, with interactive docs at `/docs`.

## Auth and CORS

| Setting | Effect |
|---|---|
| `NANO_API_TOKEN` | When set, every `/v1/*` call needs `Authorization: Bearer <token>`. `EventSource` cannot send headers, so the plan events stream (and nothing else) also accepts `?access_token=<token>`. `/healthz` and `/readyz` are always open. |
| `NANO_API_CORS_ORIGINS` | A comma-separated list of browser origins allowed to call the API, e.g. `http://localhost:5173`. Leave it empty for same-origin or server-side callers. |
| `NANO_API_ROOT_PATH` | A path prefix, for serving the API behind a proxy under `/api`. |

Without a token the API is open, so keep it on loopback (the default bind
everywhere). Set a token before exposing it through an Ingress or a LAN bind.

## Endpoints

| Method and path | Purpose | Success |
|---|---|---|
| `POST /v1/chat` | Chat turn: memory → plan → run tools (several steps if needed) → reply, clarifying question or confirmation request. JSON, or SSE with `stream: true`. See [api-guide.md](api-guide.md#2-chat). | 200 |
| `POST /v1/chat/completions`, `GET /v1/models` | The same, in the OpenAI chat format (model `nano`) | 200 |
| `GET /v1/services` | Deployed daemons, their operations, and the JSON schemas of their inputs and outputs | 200 |
| `POST /v1/requests` | Natural language → LLM plan → validate → submit | 202 (200 with `dry_run`) |
| `POST /v1/plans` | Submit an `ExecutionGraph` (`graph`) or a compiled `RuntimePlan` (`plan`) | 202 |
| `GET /v1/plans?limit=20&active=false` | Recent plans | 200 |
| `GET /v1/plans/{plan_id}` | Snapshot: state, tasks, outputs, errors, `last_sequence` | 200 |
| `GET /v1/plans/{plan_id}/tasks/{task_id}` | One task | 200 |
| `GET /v1/plans/{plan_id}/events` | SSE event stream (see below) | 200 `text/event-stream` |
| `GET /v1/agents?limit=50` | Sub-agents, newest first, with their steps, tokens and reports | 200 |
| `GET /v1/activity?limit=40` | Runs, newest first: chat turns, and sub-agents that no chat started | 200 |
| `GET /v1/activity/{id}` | Every action of a run as a typed object: `actor`, `agent`, `contract`, `status` (`accepted`, `refused`), `problems`, `payload`. `plans` has the state of the plans they started | 200 |
| `GET /v1/usage?days=30` | Model calls and tokens: total, by day, source, model and sub-agent | 200 |
| `GET /v1/schedules?runs=5` | Scheduled tasks with their next run and last reports | 200 |
| `POST /v1/schedules` | Create or replace one: `name`, `goal` and one of `cron`, `every_minutes`, `at` | 201 |
| `POST /v1/schedules/{name}/{pause\|resume\|run}`, `DELETE /v1/schedules/{name}` | Control or delete it | 200 |
| `POST /v1/plans/{plan_id}/cancel` | Cancel the plan. Body `{"reason": "..."}` is optional. | 200 |
| `POST /v1/plans/{plan_id}/tasks/{task_id}/{pause\|resume\|cancel}` | Control one running task | 200 |
| `GET /healthz`, `GET /readyz` | Liveness; readiness (whether the runtime is reachable) | 200 / 503 |

A submission returns as soon as the runtime has durably recorded the plan,
typically in tens of milliseconds. The work then runs whether or not anyone
is watching. `202` responses carry `Location: /v1/plans/{plan_id}`.

### `POST /v1/requests`

```json
{
  "request": "Search for PETG first-layer tips and save a short report to reports/petg.md",
  "dry_run": false,
  "use_catalog": true,
  "max_repairs": 2,
  "plan_id": "optional-idempotency-key",
  "labels": {"ui.session": "abc"},
  "max_concurrency": 0,
  "fail_fast": false
}
```

Response: `{"plan_id", "attempts", "graph", "plan"}`. With `dry_run` the
`plan_id` is `null` and nothing runs, so a UI can show the plan for approval
and then submit `graph` through `POST /v1/plans`.

If planning fails after the repair loop, the response is
`422 {"error": {"code": "PLANNING_FAILED"}, "attempts", "failures": [{"code", "node_id", "message"}]}`.
If the planner is not configured (`NANO_LLM_*`), the response is `503`.

### `POST /v1/plans`

```json
{"graph": {"version": 1, "nodes": [{"id": "w", "service": "filesystem", "operation": "write",
                                     "arguments": {"path": "a.txt", "content": "hi"}}]},
 "plan_id": "optional", "labels": {}, "validate_against_catalog": true}
```

The plan is checked against the deployed tool catalog. An invalid graph or
plan returns `422` with `failures` (`UNKNOWN_SERVICE`, `UNKNOWN_OPERATION`,
`MISSING_REQUIRED_ARGUMENT`, `DEPENDENCY_CYCLE`, …). Re-sending the same
`plan_id` is idempotent: it never runs the work twice.

### Plan and task JSON

```json
{
  "plan_id": "…", "state": "RUNNING", "created_unix_ms": 1731400000000,
  "updated_unix_ms": 1731400000500, "labels": {"request": "…"}, "last_sequence": 14,
  "tasks": [{
    "task_id": "read", "service": "filesystem", "operation": "read",
    "state": "SUCCEEDED", "attempt": 1, "depends_on": ["seed"], "object_key": "",
    "endpoint": "http://nano-filesystem-0.nano-filesystem.nano.svc.cluster.local:50060",
    "output": {"content": "…"}, "artifacts": [], "error": null
  }]
}
```

- Plan `state` is one of `RUNNING`, `SUCCEEDED`, `FAILED` or `CANCELLED`.
- Task `state` is one of `PENDING`, `READY`, `ACCEPTED`, `RUNNING`, `PAUSED`, `SUCCEEDED`, `FAILED`, `CANCELLED` or `SKIPPED`. A timeout is `FAILED` with `error.failure_class` set to `TIMEOUT`.
- `error` is `{"code", "message", "retryable", "failure_class", "details"}`.

### Events (SSE)

`GET /v1/plans/{plan_id}/events?after=0&follow=true[&task_id=…]`

```text
retry: 2000

id: 3
event: task_state
data: {"plan_id":"…","sequence":3,"task_id":"read","timestamp":"…","type":"task_state",
       "task_state":{"state":"RUNNING","attempt":1,"endpoint":"…","message":"","error":null,"output":null}}

id: 5
event: tool_event
data: {"sequence":5,"type":"tool_event","tool_event":{"progress":{"progress":0.4,"phase":"","message":"…"}}, …}

event: tool_event
data: {"sequence":0,"type":"tool_event","tool_event":{"heartbeat":{…}}, …}

id: 9
event: plan_state
data: {"type":"plan_state","plan_state":{"state":"SUCCEEDED","message":""}, …}

event: end
data: {}
```

- `id` is the plan's monotonic `sequence`. Stored events always carry one. Daemon heartbeats are live-only: they have `sequence` 0 and no `id`, are never replayed, and do not move the cursor.
- **Resume** with `?after=<last id>` or the `Last-Event-ID` header. A browser `EventSource` sends that header on reconnect automatically, so a dropped connection resumes without losing or duplicating events.
- With `follow=false` the stream replays stored events and ends. With `follow=true` (the default) it continues live and ends with `event: end` after the plan finishes.
- `: keep-alive` comments are sent every 15 s through idle periods. If the runtime restarts, the gateway reattaches by itself.

```js
const es = new EventSource(`/v1/plans/${id}/events?access_token=${token}`);
es.addEventListener("task_state", (e) => update(JSON.parse(e.data)));
es.addEventListener("plan_state", (e) => finish(JSON.parse(e.data)));
es.addEventListener("end", () => es.close());
```

### Errors

Every error body is `{"error": {"code", "message"}}` or FastAPI's
`{"detail": …}` for request-validation errors. Runtime gRPC statuses map to
HTTP as follows:

| gRPC status | HTTP |
|---|---|
| `NOT_FOUND` | 404 |
| `INVALID_ARGUMENT` | 400 |
| `ALREADY_EXISTS`, `FAILED_PRECONDITION` | 409 |
| `UNAVAILABLE` | 503 |
| `DEADLINE_EXCEEDED` | 504 |
