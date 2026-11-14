# Scheduler

Rust, event-driven, deterministic DAG engine (`nano_scheduler` library) plus
the `nano-scheduler` CLI.

Owns readiness, bounded concurrency (plan-wide and per service), retries with
backoff by failure class, per-attempt timeouts, cancellation, failure
propagation (`SKIPPED` dependents), `{"ref": ..., "field": ...}` data flow,
and resume-after-restart. Execution is delegated to an `Executor`:

- `sim::SimulatedExecutor` — used by the CLI and the deterministic fixtures
  (`simulate.outcomes`, `simulate.delay_ms`, `"hang"`, `"timeout"`, ...).
- `nano_call_plane::GrpcExecutor` — real daemons, used by `nano-runtime`.

```bash
cat plan.json | cargo run -q -p nano-scheduler -- [--json] [--fail-fast] \
    [--max-concurrency N] [--service-limit SVC=N] [--sim-delay-ms MS]
```

Does not own LLM reasoning.
