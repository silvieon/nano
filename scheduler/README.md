# Scheduler

Rust async deterministic runtime.

Owns DAG readiness, concurrency, fan-out/fan-in, retries, cancellation, deadlines, task state, and RPC invocation.

Does not own LLM reasoning.

## Live call-plane execution

Set `NANO_CALL_PLANE_ADDR` to route scheduler tasks through the call plane:

```bash
NANO_CALL_PLANE_ADDR=127.0.0.1:50051 cargo run --manifest-path scheduler/Cargo.toml < runtime-plan.json
```

If the variable is unset, the existing deterministic simulation path remains available for compiler/scheduler tests.
