# Call Plane

The Nano call plane is the execution boundary between the deterministic scheduler and resource-owning tools/daemons.

It owns:

- gRPC transport
- request correlation
- capability discovery
- tool routing
- structured execution errors
- call lifecycle events
- connection/lifecycle boundaries

It does **not** decide task meaning, dependency ordering, or semantic retry policy.

## Local development node

The initial implementation runs a local node in the same process as the call-plane server. This keeps the first vertical slice easy to run while preserving the boundary that later remote daemons will use.

Start it with:

```bash
cargo run --manifest-path call-plane/Cargo.toml
```

The default endpoint is `127.0.0.1:50051`.

Set `NANO_FILESYSTEM_ROOT` to constrain filesystem tools to a particular directory.

## Initial capabilities

- `web.search`
- `http.request`
- `filesystem.read`
- `filesystem.write`
- `filesystem.list`
- `filesystem.delete`

The scheduler talks to capabilities by semantic name. Implementation details such as `curl`, `cat`, or a particular search provider are not exposed in the runtime plan.
