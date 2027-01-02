# Nano

Nano is a distributed, agentic execution runtime designed to turn human-readable requests into **executable, observable, and recoverable work**.

The central design principle is a strict separation between **semantic reasoning** and **deterministic execution**. An LLM decides what work should be done; structured intermediary representations translate that intent into an execution plan; a deterministic runtime schedules the work; and concrete tools execute behind a typed service boundary.

```text
Human request
      │
      ▼
┌───────────────────┐
│       LLM         │
│ semantic reasoning│
└─────────┬─────────┘
          │
          │ ExecutionGraph
          ▼
┌───────────────────┐
│  Plan Compiler    │
│ semantic → runtime│
└─────────┬─────────┘
          │
          │ RuntimePlan
          ▼
┌───────────────────┐
│  Rust Scheduler   │
│ deterministic     │
│ execution         │
└─────────┬─────────┘
          │
          │ typed calls
          ▼
┌───────────────────┐
│    Call Plane     │
│ gRPC service      │
│ boundary          │
└─────────┬─────────┘
          │
          ▼
┌────────────────────────────┐
│ Tools / Daemons             │
│ filesystem · printer · ...  │
└────────────┬────────────────┘
             │
             │ result / status / failure
             ▼
        Runtime / Orchestrator
```

## Why Nano?

Most agentic systems place tool execution directly inside an agent loop:

```text
LLM → tool → LLM → tool → LLM → ...
```

Nano instead treats agentic reasoning and execution as separate systems:

```text
                 semantic layer
                       │
                       ▼
              ┌────────────────┐
              │ ExecutionGraph │
              └───────┬────────┘
                      │
                strict IR boundary
                      │
                      ▼
               ┌─────────────┐
               │ RuntimePlan │
               └──────┬──────┘
                      │
             deterministic layer
                      │
                      ▼
               ┌─────────────┐
               │  Scheduler  │
               └──────┬──────┘
                      │
                 call boundary
                      │
                      ▼
               ┌─────────────┐
               │  Call Plane │
               └──────┬──────┘
                      │
                      ▼
                 real systems
```

This separation provides the foundation for:

- **LLM-provider independence**
- **strict intermediary representations**
- **deterministic execution**
- **typed tool boundaries**
- **concurrent execution**
- **structured failure propagation**
- **observable execution**
- **long-running work**
- **runtime recovery**
- **distributed tool execution**
- **model-driven replanning only when semantic intervention is necessary**

The ideas are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [docs/DESIGN.md](docs/DESIGN.md), the
research position in [docs/NOVELTY.md](docs/NOVELTY.md) and the plan in [docs/ROADMAP.md](docs/ROADMAP.md).
[docs/components.md](docs/components.md) describes what is built.

## Quick start

One script, `nanoctl`, sets up, runs and talks to everything. Use `./nanoctl`
on Linux/macOS/Git Bash and `.\nanoctl` in PowerShell or cmd.

```bash
./nanoctl setup          # .venv, all packages, release build of nano-runtime, .env from .env.example
#   edit .env: NANO_LLM_BASE_URL / NANO_LLM_MODEL / NANO_LLM_API_KEY (any OpenAI-compatible endpoint)
./nanoctl check          # validates Python, .env, planner settings, runtime config
./nanoctl up -d          # whole stack, headless, in the background; returns when healthy
./nanoctl chat "what tools do you have?"
./nanoctl chat           # interactive chat session
./nanoctl status         # processes, health, registered tools
./nanoctl logs api -f    # follow one component's log
./nanoctl down
```

The stack has two halves that can run together or separately:

| Group | What runs | Start it alone |
|---|---|---|
| `model` | the harnessed model: **nano-runtime** (scheduler, routing, event store) and **nano-api** (LLM planner, chat, HTTP/SSE API) | `./nanoctl up model -d` |
| `tools` | the tool daemons: filesystem, web-search, document, codegen, memory, network, printing, browser, shell, agents, schedule, servers (pronsole with `--with-pronsole`) | `./nanoctl up tools -d` |

Every command takes `--target local|docker|k8s`; the default is `local`
(supervised child processes on this machine). For example,
`./nanoctl up -d --target docker` runs the same stack with Docker Compose, and
`./nanoctl up --target k8s` builds the images and applies the Kubernetes
manifests. To run tools on another machine than the model, use
`./nanoctl up tools -d --register <model-host>:50050 --advertise-host <this-host>`.

Once it's up, a frontend talks to **one HTTP endpoint**,
`http://127.0.0.1:8080`. [docs/api-guide.md](docs/api-guide.md) explains how
to use it (chat, streaming, the device workflow, plans, auth), and
[docs/openapi.json](docs/openapi.json) is the machine-readable contract for
generating clients. Interactive docs are served at `/docs`, and a built-in
web console (chat, sub-agents, scheduled tasks, usage) is served at `/`.

### Dedicated server (an agent PC)

To make Nano the one thing a machine runs, reachable from every other device
on your network and started at boot:

```bash
./nanoctl setup
./nanoctl server setup        # listen on the LAN, generate NANO_API_TOKEN (written to .env)
./nanoctl server install      # start at boot as a user of its own (needs admin/sudo)
./nanoctl server info         # URLs, the token, and a sign-in link for browsers
```

Then open `http://<agent-pc>:8080/` from a phone or laptop, or point your own
frontend or any OpenAI-compatible client at `http://<agent-pc>:8080/v1`.
`server start|stop|status|uninstall` manage the service. The API refuses to
listen beyond loopback without a token. [docs/dedicated-server.md](docs/dedicated-server.md)
covers the details: boot vs. logon, firewall, sleep, the LLM at boot, Docker,
updates and backups.

## Current status

Nano runs end to end: human request → LLM plan → validated `ExecutionGraph` →
`RuntimePlan` → **nano-runtime** (Rust scheduler + gRPC call plane + SQLite
event store) → **tool daemons** running as separate processes or Kubernetes pods.

```text
human-readable input
        ↓
LLM (planning prompt includes the deployed tool catalog)
        ↓
ExecutionGraph ──► deterministic validator (+ catalog checks) ──► repair loop
        ↓
Plan Compiler ──► RuntimePlan
        ↓
nano-runtime  SubmitPlan returns immediately ("set and forget")
   ├─ scheduler engine: readiness, concurrency, retries, timeouts,
   │  cancellation, failure propagation, {"ref": ...} data flow
   ├─ call plane: service registry, durable-object routing, re-attach
   └─ event store: append-only log + plan/task snapshots (crash recovery)
        ↓ gRPC ToolService
tool daemons (durable objects): filesystem · web-search · document · codegen · memory · network · printing · browser · shell · agents · schedule · servers · pronsole
```

What works today:

- **Set-and-forget execution.** `SubmitPlan` returns once the plan is durable.
  Work continues with no client connected; clients re-attach to the event
  stream from any sequence number, or poll `GetPlan`.
- **Crash tolerance.** A restarted runtime resumes in-flight plans and re-attaches to
  work still running in daemons. A restarted daemon replays finished results
  from its journal, resumes `resumable` operations, and fails others as
  retryable `INTERRUPTED`.
- **Durable objects.** Every task has an `object_key` (e.g. a printer). The
  runtime routes each key to exactly one daemon replica (rendezvous hashing).
  The daemon serializes `exclusive` work per key and gives handlers per-object
  durable storage (`ctx.storage`).
- **Tools:**
  - filesystem: sandboxed local operations, plus opt-in local↔remote transfer
    over SFTP, HTTP or mounted shares.
  - web search: multi-provider with rank fusion, and SSRF-guarded fetch.
  - document composition.
  - code generation: generate and check; execution is opt-in.
  - memory: categorized long-term memory (devices, people, preferences,
    places, procedures, facts) with search.
  - network: scans allowed networks (host names, addresses, ports) and identifies devices
    (IPP, PJL, HTTP, Moonraker, OctoPrint, SSH, UPnP) and read-only queries.
  - printing: IPP and raw/JetDirect.
  - browser: headless Chromium (Playwright) with a persistent profile: renders JavaScript pages,
    uses sites you signed in to (`nanoctl browser login`), screenshots, downloads. It can click, fill in and submit
    forms, after you allow the site and approve each step that commits to something.
  - shell: terminal commands without admin rights, confined to a directory of
    Nano's own (the *space*) where it can install software. They cannot change Nano.
  - agents: sub-agents that look up how to do something, install what is
    missing, do it, verify it and remember how.
  - schedule: jobs that run later or regularly, each done by a sub-agent.
  - servers: status and logs of your servers over SSH, and commands after your yes.
  - PronsoleD printer adapter.
- **Chat that gets things done.** `POST /v1/chat` (and an OpenAI-compatible
  `/v1/chat/completions`) runs multi-step turns: memory first, then plan,
  run, look at the results, and decide again. For example, "print this on the
  printer" with no known printer discovers, identifies and remembers the
  printers, asks which one if there are several, and asks for confirmation
  before the first physical use of a device.
- **HTTP API for frontends.** `nano-api` is a stateless gateway that exposes
  planning (natural language → plan), submission, snapshots, control and
  resumable Server-Sent Event streams as HTTP/JSON, with OpenAPI, bearer-token
  auth and CORS. See [docs/http-api.md](docs/http-api.md).
- **Headless deployment.** Every component runs headless, as supervised
  local processes, with Docker Compose, or on Kubernetes, all through `nanoctl`.
- **Kubernetes.** Each daemon is a StatefulSet with a headless Service and a
  per-pod PVC; the API is a Deployment. Manifests are in
  `deploy/kubernetes/base`; a Docker Compose equivalent is in `deploy/docker`.

The deterministic scheduling fixtures still run through the standalone
`nano-scheduler` CLI against a simulated executor. Remaining scheduler work
(any-of / optional dependencies, conditional fallback edges, replanning) is
tracked as explicit future-behaviour tests. See [BUILDOUT_REPORT.md](BUILDOUT_REPORT.md)
for the full engineering report.

## Running Nano

`nanoctl` (see [Quick start](#quick-start)) wraps everything below. This
section covers what it does, for when you want to run pieces by hand.

Prerequisites: Rust (stable) and Python 3.12. No system `protoc` is needed;
the Rust build uses a vendored compiler, and the Python bindings are
checked in under `proto/python` (regenerate with
`python tools/scripts/gen_python_proto.py`).

```bash
# what `nanoctl setup` does
python -m venv .venv
.venv/bin/python -m pip install -e proto/python -e daemons/sdk -e "orchestrator[api]" \
    -e "daemons/filesystem[sftp]" -e daemons/web-search -e daemons/document -e daemons/codegen \
    -e daemons/pronsole -e daemons/memory -e daemons/network -e daemons/printing -e daemons/browser \
    -e daemons/shell -e daemons/agents -e daemons/schedule -e daemons/servers
cargo build --release -p nano-runtime
```

### Run the test suite

```bash
cargo test --workspace                 # engine, routing, registry, event store
pytest -q tests                        # orchestrator, API, daemons, distributed, k8s manifests
pytest -q tests -m "not distributed"   # skip the multi-process cluster tests
```

The suite uses deterministic LLM fixtures, mock HTTP servers, a fake PronsoleD
and dummy network devices (printers, a 3D printer, a router on their own
loopback addresses), so it needs no network access, no model and no hardware.

### Local processes (`--target local`)

`nanoctl up` starts every tool daemon, the runtime (`config/runtime.local.toml`)
and the API as supervised child processes. It needs no TTY, restarts anything
that crashes, and stops everything cleanly on `nanoctl down`, Ctrl-C or
SIGTERM, so it also runs under a service manager (systemd, NSSM, launchd).
Logs and state are in `.nano-state/`.

| Endpoint | |
|---|---|
| `http://127.0.0.1:8080` | **nano-api**: HTTP/JSON + Server-Sent Events for frontends ([docs/api-guide.md](docs/api-guide.md)) |
| `127.0.0.1:50050` | nano-runtime gRPC, used by the `nano` CLI |
| `127.0.0.1:50060-50069` | tool daemons (only the runtime calls them) |

```bash
TOKEN=$(cat .nano-state/run/api.token)       # or NANO_API_TOKEN from .env
curl -s localhost:8080/v1/chat -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
     -d '{"message": "Search for PETG first-layer tips and save a short report to reports/petg.md"}'
curl -N -H "Authorization: Bearer $TOKEN" localhost:8080/v1/plans/<plan-id>/events     # live SSE; resumable with ?after=N

nano services                       # low-level CLI straight to the runtime (gRPC)
nano run --detach "..."             # set and forget: prints the plan id
nano watch <plan-id>                # re-attach any time; Ctrl-C does not stop the plan
```

The API always wants a token locally, because the commands Nano runs could
otherwise call it too. `nanoctl up` prints a sign-in link, and `nanoctl chat`
uses the token by itself. A frontend needs `NANO_API_TOKEN` in `.env`, or the
generated one. `NANO_SHELL=off` (or `NANO_API_ALLOW_INSECURE=1`) turns this off.

To try the device workflow without hardware, start the dummy LAN
(`python tests/devices/dummy_devices.py`), copy the network settings it
prints into `.env`, then `./nanoctl up -d` and
`./nanoctl chat "print 'hello' on the printer"`.

### Docker Compose (`--target docker`)

```bash
./nanoctl up -d --target docker      # = docker compose -f deploy/docker/compose.yaml up -d --build
```

This is the same topology in containers, with state on named volumes. The API
is on `127.0.0.1:8080` and the runtime on `127.0.0.1:50050`. See
[deploy/docker/README.md](deploy/docker/README.md).

### Kubernetes (`--target k8s`)

`./nanoctl up --target k8s` builds the images and applies the manifests.
By hand:

```bash
# 1. Build the images and make them pullable by the cluster
docker build -f deploy/docker/runtime.Dockerfile -t nano/runtime:0.2.0 .
docker build -f deploy/docker/daemons.Dockerfile -t nano/daemons:0.2.0 .
docker build -f deploy/docker/api.Dockerfile     -t nano/api:0.2.0 .
docker build -f deploy/docker/browser.Dockerfile -t nano/browser:0.2.0 .
docker build -f deploy/docker/shell.Dockerfile   -t nano/shell:0.2.0 .
#    kind:      kind load docker-image nano/runtime:0.2.0 nano/daemons:0.2.0 nano/api:0.2.0 nano/browser:0.2.0 nano/shell:0.2.0
#    minikube:  minikube image load nano/api:0.2.0   (repeat per image)
#    registry:  docker tag/push, then in deploy/kubernetes/base:
#               kustomize edit set image nano/api=<registry>/nano/api:0.2.0   (same for the others)

# 2. Namespace and secrets (both optional, both recommended)
kubectl apply -f deploy/kubernetes/base/namespace.yaml
kubectl -n nano create secret generic nano-api --from-literal=token="$(openssl rand -hex 24)"
kubectl -n nano create secret generic nano-llm \
    --from-literal=base-url=https://api.example.com/v1 \
    --from-literal=model=<model> --from-literal=api-key=<key>

# 3. Deploy and wait
kubectl label node <printer-host> nano.dev/printer-host=true   # only with the pronsole adapter
kubectl apply -k deploy/kubernetes/base
kubectl -n nano rollout status statefulset/nano-runtime deploy/nano-api

# 4. Reach the API
kubectl -n nano port-forward svc/nano-api 8080:8080
TOKEN=$(kubectl -n nano get secret nano-api -o jsonpath='{.data.token}' | base64 -d)
curl -H "Authorization: Bearer $TOKEN" localhost:8080/v1/services
```

Without the `nano-api` secret the API is unauthenticated, which is acceptable
only behind a port-forward. Without `nano-llm`, chat returns 503, but
submitting plans still works. For LAN discovery, set `NANO_NET_ALLOWED` on the
`nano-network` StatefulSet to your LAN's CIDR. To serve a frontend from outside
the cluster, start from `deploy/kubernetes/ingress.example.yaml` and set
`NANO_API_CORS_ORIGINS` on the `nano-api` Deployment. See
[deploy/kubernetes/README.md](deploy/kubernetes/README.md) for the
durable-object layout and scaling shards.

## LLM architecture

Nano does **not** depend on a particular LLM provider.

The orchestrator depends on an `LLMClient` interface whose job is to turn human-readable input into a validated `ExecutionGraph`.

```python
class LLMClient(Protocol):
    def generate_execution_graph(
        self,
        prompt: str,
    ) -> ExecutionGraph:
        ...
```

This allows the model/provider to be selected independently from the runtime.

Supported paths currently include:

- deterministic JSON fixtures for reproducible tests
- OpenAI-compatible APIs
- user-defined Python adapters

An OpenAI-compatible endpoint can be configured with:

```bash
export NANO_LLM_PROVIDER=openai-compatible
export NANO_LLM_BASE_URL=https://example.com/v1
export NANO_LLM_API_KEY=your-api-key
export NANO_LLM_MODEL=your-model
```

A local OpenAI-compatible server can be used in the same way.

Custom providers can implement `LLMClient` and be selected through configuration without modifying the compiler or scheduler.

## Scenario tools

### Run one scheduling scenario

Available scenarios can be listed with:

```bash
python tests/run_case.py --list
```

Run an individual fixture:

```bash
python tests/run_case.py 04_retries/retry_once
```

This displays:

1. the human-readable request
2. the compiled runtime plan
3. the Rust scheduler trace
4. the scheduler exit code

### Run arbitrary human input

With an LLM provider configured:

```bash
python tests/run_case.py --input \
    "Check the printer status and save the result."
```

This exercises the real planning boundary:


```text
your input
    ↓
configured LLM
    ↓
ExecutionGraph
    ↓
compiler
    ↓
RuntimePlan
    ↓
Rust scheduler
    ↓
console trace
```

## Execution model

The semantic planning layer produces an `ExecutionGraph`.

The compiler translates that graph into a simpler runtime representation suitable for deterministic execution.

The Rust scheduler then manages task execution without requiring LLM reasoning for ordinary scheduling decisions.

Conceptually:

```text
ExecutionGraph
      │
      │ compile
      ▼
 RuntimePlan
      │
      │ execute
      ▼
 Rust Scheduler
      │
      ├── dependency resolution
      ├── readiness
      ├── parallel execution
      ├── retries
      ├── failure propagation
      └── state transitions
```

The scheduler should remain deterministic and operational. Agentic reasoning belongs above it.

## Testing horizon

The scheduling test corpus is organized around increasingly complex execution behavior:

```text
tests/
└── fixtures/
    └── scheduling/
        ├── 01_basic/
        ├── 02_dependencies/
        ├── 03_failures/
        ├── 04_retries/
        ├── 05_recovery/
        ├── 06_time/
        ├── 07_control/
        ├── 08_resources/
        ├── 09_artifacts/
        └── 10_agentic/
```

Each scenario uses a pair of files:

```text
scenario.md
scenario.json
```

The `.md` file contains the human-readable request.

The `.json` file is a deterministic stand-in for the schema-constrained LLM response.

This makes the compiler and scheduler testable independently of a live model while preserving the same `ExecutionGraph` boundary used by the real LLM path.

Some scenarios are intentionally marked as future behavior. Those tests describe capabilities that are part of the intended runtime model but are not yet fully implemented.

## Architecture boundaries

Nano deliberately keeps several responsibilities separate.

### LLM

The LLM handles semantic reasoning:

- interpreting human requests
- decomposing work
- selecting appropriate operations
- determining semantic dependencies
- producing an `ExecutionGraph`
- replanning when execution produces information that changes the required work

### Plan Compiler

The compiler translates the rich semantic execution graph into a runtime-oriented representation.

It is the boundary between:

```text
semantic plan
```

and:

```text
deterministic execution plan
```

### Rust Scheduler

The scheduler handles deterministic runtime behavior:

- task state
- dependency resolution
- readiness
- execution
- concurrency
- retries
- failure propagation
- cancellation
- runtime events

The scheduler does not become an LLM agent.

### Daemons

Actual tools and resource integrations are intended to live behind daemonized services.

A daemon owns the details of its resource or tool rather than requiring the scheduler to understand those details.

Examples include:

- 3D printers
- filesystem operations
- search services
- external APIs
- hardware resources

### Replanning

Agentic replanning belongs at the orchestrator boundary.

The intended flow is:

```text
Human request
     ↓
LLM
     ↓
ExecutionGraph
     ↓
Compiler
     ↓
RuntimePlan
     ↓
Scheduler
     ↓
execution event / failure / discovered fact
     ↓
Orchestrator
     ↓
LLM replan
     ↓
new ExecutionGraph
```

This keeps the scheduler deterministic while allowing the overall system to remain agentic.

## Repository layout

```text
nano/
├── Cargo.toml                 Rust workspace
├── proto/
│   ├── nano/{common,service,runtime}/v1/*.proto   canonical contracts
│   └── python/                generated Python bindings (nano-proto)
├── crates/nano-proto/         generated Rust bindings + JSON<->Struct helpers
├── scheduler/                 engine library + nano-scheduler CLI (simulated executor)
├── call-plane/                registry, durable-object routing, gRPC executor
├── event-store/               SQLite append-only log + snapshots
├── runtime/                   nano-runtime server (RuntimeService)
├── orchestrator/              planning, validation, compiler, catalog, runtime client,
│                              `nano` CLI, `nano-api` HTTP gateway
├── daemons/
│   ├── sdk/                   nano-daemon-sdk: durable ToolService daemons in Python
│   ├── filesystem/            local ops + opt-in local<->remote transfer
│   ├── web-search/            search providers + fetch
│   ├── document/              compose / render / extract
│   ├── codegen/               generate / check / (opt-in) run
│   ├── memory/                categorized long-term memory
│   ├── network/               discovery, identification, queries
│   ├── printing/              IPP + raw/JetDirect printing
│   ├── browser/               headless Chromium (Playwright), persistent profile
│   └── pronsole/              PronsoleD printer adapter
├── nanoctl, nanoctl.cmd       one entry point: setup / up / down / status / logs / chat
├── tools/
│   ├── echo-daemon/           reference Rust ToolService
│   └── scripts/               nanoctl.py (setup/run/chat), OpenAPI + proto generation
├── deploy/
│   ├── kubernetes/base/       kustomize manifests (StatefulSet per daemon, API Deployment)
│   └── docker/                Dockerfiles + compose
├── docs/                      architecture, I/O contracts, API guide + reference, openapi.json
├── examples/                  runnable ExecutionGraphs (`nano submit examples/...`)
├── config/                    runtime / daemon config examples
└── tests/
    ├── test_*.py              orchestrator + scheduler fixtures
    ├── daemons/               per-daemon tests over real gRPC
    ├── distributed/           multi-process runtime + daemon tests
    ├── k8s/                   deployment-model tests
    └── fixtures/
```

## Design direction

Nano is being developed toward a distributed runtime in which:

- the LLM provides semantic intelligence
- the compiler translates semantic intent into executable runtime IR
- Rust provides deterministic scheduling
- daemons own concrete tools and resources
- communication uses typed service contracts
- execution can be observed and persisted
- long-running work can survive individual process or connection failures
- Kubernetes can serve as a deployment substrate without becoming an architectural dependency

## ExecutionGraph observation corpus

The repository also contains a real-LLM planning corpus under:

```text
tests/
└── fixtures/
    └── executiongraph/
        ├── 01_basic/
        ├── 02_dependencies/
        ├── 03_parallelism/
        ├── 04_fanout_fanin/
        ├── 05_conditionals/
        ├── 06_retries_and_recovery/
        ├── 07_artifacts/
        ├── 08_complex_requests/
        ├── 09_agentic/
        ├── 10_ambiguity/
        └── 11_stress/
```

Unlike the deterministic scheduling fixtures, these cases intentionally do
not contain expected `.json` graphs. The human-readable `.md` prompt is sent
to the configured real LLM so that Nano's actual planning behavior can be
observed.

List the corpus:

```bash
python tests/run_case.py --list-executiongraph
```

Run one case:

```bash
python tests/run_case.py --executiongraph 02_dependencies/01_sequential_chain
```

Run a small smoke test:

```bash
python tests/run_case.py --all-executiongraph --limit 5
```

Run the complete corpus:

```bash
python tests/run_case.py --all-executiongraph
```

Each case records its observed artifacts under:

```text
tests/results/executiongraph/<case>/
    input.md
    execution_graph.json
    runtime_plan.json
    scheduler_trace.txt
    result.json
```

These results are intentionally ignored by Git. The corpus is for observing
model behavior first; it should not assume that a particular LLM will produce
one exact graph for every natural-language request.

The current vertical slice intentionally starts smaller: human input → plan → Rust scheduler → observable trace.

The goal is to build the distributed runtime around that boundary without collapsing semantic reasoning and deterministic execution into the same component.

## Plugging in different LLMs

Nano is intentionally **LLM-provider agnostic**.

The orchestrator does not depend on OpenAI, Anthropic, Google, or any particular model. The only contract between Nano and the model layer is:

```python
class LLMClient(Protocol):
    def generate_execution_graph(
        self,
        prompt: str,
    ) -> ExecutionGraph:
        ...
```

The selected LLM's job is to turn human-readable input into a schema-valid `ExecutionGraph`. Everything after that is handled by Nano's compiler and runtime.

### Hosted / corporate LLMs

For a hosted model, there are two approaches.

#### OpenAI-compatible APIs

If the provider exposes an OpenAI-compatible chat-completions endpoint, configure Nano with:

```bash
export NANO_LLM_PROVIDER=openai-compatible
export NANO_LLM_BASE_URL="https://provider.example/v1"
export NANO_LLM_API_KEY="your-api-key"
export NANO_LLM_MODEL="your-model"
```

Then:

```bash
python tests/run_case.py --input \
    "Check the printer status and save the result."
```

Nano sends the request to the configured endpoint and validates the returned `ExecutionGraph` before compiling it.

This interface is useful because the runtime does not need to know which company operates the endpoint.

#### Native provider adapters

Some providers expose APIs or SDKs whose interfaces differ from the OpenAI-compatible interface.

For those providers, Nano can use a dedicated adapter implementing `LLMClient`.

Conceptually:

```text
                    Nano
                     │
                     ▼
                 LLMClient
                /    |     \
               /     |      \
              ▼      ▼       ▼
           OpenAI  Anthropic  Google
           adapter  adapter   adapter
```

Each adapter translates between the provider's native API and Nano's common `ExecutionGraph` contract.

This keeps provider-specific authentication, request formatting, SDK usage, and response parsing outside the rest of Nano.

### Open-source and local LLMs

Open-source models can be integrated using the same boundary.

A common deployment pattern is:

```text
┌──────────────────────┐
│   Nano Orchestrator  │
└──────────┬───────────┘
           │
           │ OpenAI-compatible HTTP
           ▼
┌──────────────────────┐
│ Model Server         │
│                      │
│ Ollama               │
│ vLLM                 │
│ llama.cpp server     │
│ or another server    │
└──────────┬───────────┘
           │
           ▼
      Local / remote
       open model
```

For example, if the model server exposes an OpenAI-compatible endpoint:

```bash
export NANO_LLM_PROVIDER=openai-compatible
export NANO_LLM_BASE_URL="http://localhost:11434/v1"
export NANO_LLM_API_KEY="local"
export NANO_LLM_MODEL="your-model"
```

Nano then treats the local model exactly like any other compatible LLM endpoint.

The model itself can live:

- on the same machine as Nano
- on another machine on the local network
- on a dedicated GPU server
- inside a container
- inside a Kubernetes deployment

Nano does not need to know where the model is running.

### Writing a custom LLM adapter

If a model or provider does not expose an interface Nano already supports, implement `LLMClient`.

For example:

```python
from nano_orchestrator.models import ExecutionGraph


class MyLLM:
    def generate_execution_graph(
        self,
        prompt: str,
    ) -> ExecutionGraph:
        response = call_my_model(prompt)

        return ExecutionGraph.model_validate(
            response
        )
```

Then configure Nano to load it:

```bash
export NANO_LLM_PROVIDER=custom
export NANO_LLM_ADAPTER=my_adapter:MyLLM
```

The rest of Nano remains unchanged.

### The important boundary

Adding a new model should **not** require changes to:

- the Rust scheduler
- the plan compiler
- daemon implementations
- runtime task semantics
- the event system
- resource integrations

The adapter only needs to turn:

```text
human-readable request
        ↓
     your LLM
        ↓
ExecutionGraph
```

Once Nano has the `ExecutionGraph`, the model has effectively handed control to the runtime:

```text
LLM
 │
 │ ExecutionGraph
 ▼
Compiler
 │
 │ RuntimePlan
 ▼
Rust Scheduler
 │
 ▼
Tools / Daemons
```

This separation allows Nano to switch between large hosted models, smaller local models, and custom models without changing the execution runtime.