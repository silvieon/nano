# Nano Echo Daemon

Reference Rust implementation of Nano's language-neutral `ToolService`
contract (`proto/nano/service/v1/service.proto`), built on the shared
`nano-proto` crate.

```bash
NANO_ECHO_ADDR=127.0.0.1:50051 cargo run -p nano-echo-daemon
```

- `Execute`: synchronous execution
- `ExecuteStream`: lifecycle stream (ACCEPTED, RUNNING, HEARTBEAT, OUTPUT, SUCCEEDED)
- `Control`: acknowledged (echo work is always already terminal)
- `Describe`: capabilities

`echo` takes `{"text": "hello"}` and returns `{"text": "hello", "instance_id": ...}`.

Repeated calls with the same `(task_id, attempt)` replay the recorded events
(honouring `after_sequence`). That is the minimum re-attach behaviour the
runtime relies on. The Python SDK adds a durable journal on top.

The daemon does not infer task failure from a transport disconnect. The
runtime owns transport state; the daemon owns execution state.
