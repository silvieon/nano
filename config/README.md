# Configuration

Infrastructure configuration only:
- listen addresses
- service endpoints / StatefulSet references
- event-store location
- concurrency limits
- retry backoff and connect grace
- daemon policies (filesystem roots, transfer permissions, search providers)

Semantic task policy belongs in runtime/task definitions.

Examples:

- `runtime.local.toml` — runtime with locally started daemons
- `filesystem.example.toml` — roots + opt-in remote transfer
- Kubernetes ConfigMaps: `deploy/kubernetes/base/*.yaml`
- Docker Compose: `deploy/docker/runtime.compose.toml`
