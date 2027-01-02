# Nano tests

Run from the repository root:

```bash
cargo test --workspace                 # Rust: engine, routing, registry, event store
pytest -q tests                        # everything below
pytest -q tests -m "not distributed"   # skip multi-process cluster tests
```

| Path | What it covers |
|---|---|
| `test_api.py` | `nano-api` without a runtime: auth, CORS, probes, request validation, JSON views |
| `test_compiler.py`, `test_planning.py`, `test_catalog.py` | graph validation, compilation, repair loop, tool-catalog checks |
| `test_human_requests.py`, `test_scheduler_horizon.py` | deterministic fixtures through the Rust `nano-scheduler` CLI |
| `daemons/` | each daemon and the SDK over real gRPC (in-process); mock HTTP servers and a fake PronsoleD |
| `distributed/` | `nano-runtime` + daemons as separate processes: data flow, set-and-forget, event resume, durable-object routing, retries, daemon/runtime crash recovery, cancel, pause/resume, self-registration; `test_api_gateway.py` drives the HTTP API (planning, SSE resume, control, auth, runtime restart) |
| `k8s/` | Kubernetes manifests vs. runtime registry, durable-object layout, API Deployment, probes, security, compose topology; `kubectl` dry-run when available |
| `fixtures/scheduling/` | `.md` request + `.json` deterministic ExecutionGraph pairs |
| `fixtures/executiongraph/` | real-LLM observation corpus (`run_case.py --all-executiongraph`) |

The console and website tests (`distributed/test_console.py`,
`distributed/test_websites.py`, `daemons/test_browser.py`) drive a real Chromium.

| Variable | |
|---|---|
| `NANO_TEST_BIN` | directory with prebuilt `nano-runtime` and `nano-scheduler`, instead of building them |
| `NANO_TEST_SCREENSHOTS` | directory where the console test saves screenshots of every page |

Rust binaries are built once per test session (`support.py`). Scenarios that
need scheduler semantics not built yet (any-of/optional dependencies,
conditional fallback edges, replanning) are tracked as `xfail` in
`test_scheduler_horizon.py`.
