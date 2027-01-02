# nano-daemon-sdk

Build durable `ToolService` daemons from async Python handlers.

```python
@daemon.operation(
    "name",
    description="shown to the planner",
    input_schema={...},            # validated before the handler runs
    long_running=False,
    object_key_argument="",        # argument that names the durable object
    exclusive=False,               # serialize executions per object key
    resumable=False,               # resume after a daemon restart
    pausable=False,                # accept PAUSE/RESUME (use ctx.checkpoint())
    produces_artifacts=False,
)
async def handler(ctx: TaskContext, args: dict) -> dict | Result: ...
```

`TaskContext` gives handlers:

| | |
|---|---|
| `ctx.progress(fraction, message, phase)` | durable progress event |
| `await ctx.checkpoint()` | cooperative pause/cancel point |
| `ctx.storage.get/put/put_many/delete/items` | durable key/value storage for `ctx.object_key` |
| `await ctx.artifact(path, mime)` | `ArtifactRef` with sha256/size |
| `ctx.artifact_dir` | per-execution scratch directory on the state volume |
| `ctx.resumed`, `ctx.cancelled`, `ctx.paused`, `ctx.attempt`, `ctx.task_id` | execution state |

Raise typed errors (`InvalidInput`, `NotFound`, `PermissionDenied`,
`Permanent`, `Transient`, `Unavailable`, `ResourceExhausted`, `Timeout`). The
failure class drives the runtime's retry policy. Uncaught exceptions become
`PERMANENT/INTERNAL`.

Hooks for operations that control external resources:
`daemon.hooks("print", on_pause=..., on_resume=..., on_cancel=...)`.

Guarantees (see `docs/io-contracts.md`):
- `(task_id, attempt)` executions are idempotent, and streams re-attach with `after_sequence`.
- A disconnect never cancels work.
- Journaled results survive daemon restarts.
- Interrupted work that isn't resumable fails as retryable `INTERRUPTED`.
- A gRPC health service is included.
- Self-registration with the runtime is optional.

Testing: `nano_daemon.testing.running(daemon)` starts it on an ephemeral port
and yields a client with `call()` / `ok()` helpers.
