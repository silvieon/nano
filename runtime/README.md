# nano-runtime

The Nano runtime server: scheduler engine + call plane + event store behind
`nano.runtime.v1.RuntimeService` (gRPC, default `127.0.0.1:50050`).

```bash
NANO_RUNTIME_CONFIG=runtime.toml cargo run -p nano-runtime
nano-runtime --check-config      # print the resolved service registry and exit
```

Configuration: see `call-plane/src/config.rs` (TOML) and the examples in
`config/` and `deploy/`. Environment overrides: `NANO_RUNTIME_ADDR`,
`NANO_STATE_DIR`, `NANO_MAX_CONCURRENCY`, `NANO_SERVICE_<NAME>=url[,url]`.

Behaviour:

- `SubmitPlan` validates, records the plan durably and returns; execution runs
  in the background. Re-submitting the same `plan_id` is a no-op.
- `StreamPlanEvents(after_sequence, follow)` replays then tails with no gaps
  or duplicates; `GetPlan` works for live and historical plans.
- `ControlTask` cancels a task, or pauses/resumes it on its daemon;
  `CancelPlan` cancels everything still running.
- On start, plans that were `RUNNING` are resumed. Completed tasks keep their
  outputs, and in-flight attempts are re-dispatched with the same attempt
  number so durable daemons re-attach.
- gRPC health service for Kubernetes probes; graceful shutdown on SIGTERM.
