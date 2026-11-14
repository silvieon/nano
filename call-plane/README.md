# Call Plane

Rust library implementing Nano's transport between the scheduler and tool daemons.

- `registry` — service → replica endpoints. Sources: static TOML/env config,
  Kubernetes StatefulSet references (expanded to stable pod DNS names), and
  daemon self-registration (`RegisterService`).
- `routing` — durable-object placement. `owner(object_key, endpoints)` uses
  rendezvous hashing: deterministic, coordination-free, and scaling N→N+1
  replicas moves only ~1/(N+1) of keys.
- `executor` — `GrpcExecutor`, the scheduler `Executor` for real daemons. It
  streams `ExecuteStream`, forwards daemon events, re-attaches after
  disconnects with `after_sequence`, reports unreachable owners as retryable
  `UNAVAILABLE`, and sends `Control(CANCEL)` when an attempt is abandoned.
- `config` — the `runtime.toml` schema shared with `nano-runtime`.

It does not perform semantic planning.
