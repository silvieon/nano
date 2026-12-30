# Nano buildout report

Date: 2026-11-12 · Baseline: `559b316` (main) · Scope: optimize and test the
existing vertical slice, then build the runtime, call plane, event store,
tool daemons and Kubernetes deployment described in the README.

## Summary

| | Before | After |
|---|---|---|
| End-to-end path | request → plan → **simulated** scheduler trace | request → plan → **nano-runtime** → gRPC → tool daemons (processes or k8s pods) |
| Tool daemons | none (echo reference did not compile) | filesystem, web-search, document, codegen, pronsole (+ Rust echo) |
| Python tests | 56 passed, 16 xfailed | **360 passed**, 2 skipped, 11 xfailed |
| Rust tests | 0 | **30** |
| Scheduler overhead per dependency level | ~31 ms (polling) | ~0.06 ms (event-driven) |
| Orchestrator blocked on execution | yes (subprocess per run) | no: `SubmitPlan` returns in ~30 ms; execution is durable and detached |
| Frontend access | none | `nano-api`: HTTP/JSON + resumable SSE, OpenAPI, token auth, CORS |
| Deployment | none | headless everywhere: one-command local stack, Docker Compose, Kubernetes |

Everything is verified on this machine: `cargo test --workspace`,
`cargo clippy` (clean), `ruff check` (clean), and `pytest tests`. The
Kubernetes manifests are checked structurally and against the real runtime
binary; they have **not** been applied to a live cluster (no
kubectl/docker here; see Limitations).

---

## Part 1 — Review, optimization and tests of the existing buildout

### Findings

| # | Area | Finding | Resolution |
|---|---|---|---|
| 1 | Scheduler | Main loop polled every 25 ms and cloned the entire state map 2–3× per tick. Each dependency level cost ≥ one tick. | Rewrote as an event-driven engine (in-degree counters + `JoinSet` completions + control channel). |
| 2 | Scheduler | Any failure stopped the **whole** plan, abandoning independent branches. | Failure now marks transitive dependents `SKIPPED`; independent work continues. `--fail-fast` is available. |
| 3 | Scheduler | `timeout_ms` was parsed but never enforced. Retries had no backoff, and the failure class came only from simulation args. | Per-attempt timeouts, exponential backoff, and failure-class retry policy. |
| 4 | Scheduler | Cycles were caught only indirectly as a runtime "deadlock". | Kahn validation up front (`PlanError::Cycle`), plus duplicate/unknown/self-dependency checks. |
| 5 | Planning | **Bug:** if the LLM's first output failed schema validation, the next loop iteration hit `assert graph is not None` and crashed instead of repairing. | Fixed; the regression test is `test_schema_failure_is_retried_instead_of_crashing`. |
| 6 | Compiler / validator | Duplicate `{"ref"}` walkers and O(V²) topological loops (every pop rescanned all nodes). | Shared `graph_utils.py` (`iter_refs`, O(V+E) `find_cycle_members`). Both components now agree by construction. |
| 7 | Tests | `cargo build` ran inside every scheduler test, with three copies of the build helper. | `tests/support.py` builds once per session. The suite went from 6.9 s to 4.1 s at equal scope. |
| 8 | Contracts | Two divergent proto sets: tracked `proto/nano/v1` and untracked root drafts with different packages and messages. | Consolidated on your newer drafts under `proto/nano/{common,service,runtime}/v1/`. Details below. |
| 9 | Echo daemon | Did not build: it needed a system `protoc`, its generated module paths were wrong (`error_status::FailureClass`), and it compiled the untracked root protos. | Ported to a shared `nano-proto` crate with vendored `protoc`. |
| 10 | Call plane / event store | Call plane was a `println!` stub; `schema.sql` was never used. | Implemented (Part 2). |
| 11 | Hygiene | Unused imports (`main.py`, `semantic_judge.py`). `orchestrator/pyproject.toml` had no build-system or package discovery. `example_graph.json` was unreferenced and called nonexistent operations. | Fixed. The example was replaced by `examples/*.json`, which are validated against the real daemon catalog in CI. |

### Promoted from "future behaviour"

The new engine makes 5 of the 16 previously-`xfail` scheduling fixtures
real assertions: failure propagation, per-service concurrency limits,
shared-input deduplication, multi-artifact DAG, and deadline chain. A new
test ensures every fixture is classified exactly once. The remaining 11
need semantics that don't exist yet (any-of/optional dependencies,
conditional fallback edges, replanning) and stay `xfail`.

### Measured: scheduling overhead (release builds, simulated work = 0)

The original scheduler was built from `HEAD` with its simulated work removed,
so both binaries measure only scheduling cost:

| Plan | Original | New | Speedup |
|---|---|---|---|
| chain of 200 | 6 233 ms | 13 ms | ~470× |
| 2 000 independent tasks | 46 ms | 27 ms | 1.7× |
| fan-out/fan-in, 500 wide | 110 ms | 13 ms | 8.6× |

Deep chains benefit most because the old loop paid a full polling tick per
dependency level. That's about 31 ms on Windows; it would be about 25 ms on Linux.

---

## Part 2 — The rest of the buildout

### Architecture as built

```text
frontend ──HTTP/SSE──► nano-api (stateless, planner + async gRPC client)
                            │
nano CLI / RuntimeClient ──SubmitPlan──► nano-runtime (Rust)
   (returns in ~30 ms)                    ├─ scheduler engine   (one per plan)
                                          ├─ call plane         registry · rendezvous routing · re-attach
                                          └─ event store        SQLite WAL, batched single writer
                                                  │ gRPC ToolService (ExecuteStream / Control / Describe)
          ┌───────────────┬──────────────┬────────┴─────┬──────────────┐
      filesystem      web-search      document       codegen       pronsole ──► PronsoleD socket
      (each: durable journal + object storage, per-key serialization)
```

New Rust crates (one Cargo workspace at the root): `crates/nano-proto`,
`scheduler` (now a library plus the CLI), `call-plane`, `event-store`,
`runtime`, and `tools/echo-daemon`.

New Python packages: `proto/python` (generated bindings), `daemons/sdk`, one
package per daemon, and orchestrator additions (`catalog.py`,
`runtime_client.py`, `cli.py`).

### Orchestrator responsiveness and "set and forget"

- **Submit and walk away.** `SubmitPlan` validates the plan, commits it to the
  event store and returns (median 30 ms for a 50-task plan). No client
  connection is needed for execution to continue.
- **Idempotent.** Resubmitting the same `plan_id` never duplicates work.
- **Resumable observation.** Events carry a per-plan sequence. The client
  re-attaches with `after_sequence`, and replay and live tail are stitched
  under one lock, so there are no gaps or duplicates (tested). `nano watch`
  can be interrupted and re-run any time.
- **Crash tolerance, runtime side.** On restart the runtime resumes `RUNNING`
  plans. Completed tasks keep their outputs, and in-flight attempts are
  re-dispatched with the *same attempt number*, so daemons re-attach instead
  of re-running (tested by killing the runtime mid-task).
- **Crash tolerance, daemon side.** Daemons journal every execution. After a
  restart, finished results are replayed, `resumable` operations continue
  from their checkpoint, and other interrupted work fails as retryable
  `INTERRUPTED` so the scheduler retries it (both paths tested with hard kills).
- **Disconnects never cancel work.** Only an explicit `Control(CANCEL)` does.
  The runtime sends one on timeout and on task/plan cancellation, and it
  reaches the daemon (tested via the daemon's journal).
- **Planner grounded in what's deployed.** The tool catalog (from daemon
  `Describe`, cached with a TTL) is rendered into the planning prompt. The
  validator rejects unknown services, unknown operations and missing required
  arguments, and those failures feed the repair loop.
- **Data flow between tools.** `{"ref": "task", "field": "a.b.0"}` is
  resolved by the runtime before dispatch (search → fetch → compose → write
  works end to end).

### Durable objects on Kubernetes

This is your request for something akin to a Cloudflare Durable Object per
daemon:

| Durable Object property | Nano implementation |
|---|---|
| Addressable by ID, single owner | `object_key` per task (explicit, or derived from the operation's declared key argument such as `printer`). The runtime routes it to one replica with rendezvous hashing over the StatefulSet's stable pod DNS names. |
| Serialized execution | `exclusive=True` operations take a per-key lock in the owning daemon. Tested: four plans against one printer never overlap. |
| Durable storage | `ctx.storage` key/value per object, journaled on the pod's PVC. Survives restarts (tested). |
| Survives eviction | StatefulSet keeps the pod identity, and therefore the key ownership. The PVC keeps the journal. |
| Scaling | N→N+1 replicas moves about 1/(N+1) of keys (property-tested). See Limitations for state on moved keys. |

`deploy/kubernetes/base` (kustomize):
- **Runtime:** a StatefulSet with 1 replica and its own PVC.
- **Daemons:** each of the five is a StatefulSet with a headless Service, a
  per-pod state PVC, gRPC health probes, a non-root read-only-rootfs security
  context and resource limits.
- **Network policy:** daemons accept traffic only from the runtime, and
  codegen egress is limited.
- **Pronsole:** pinned to the printer node and mounted on its PronsoleD socket.

`deploy/docker` has Dockerfiles and a Compose file for the same topology
without Kubernetes.

### Tools

| Daemon | Highlights |
|---|---|
| **filesystem** | Roots sandbox (symlink-safe; read-only roots), stat/list/find/read/write/mkdir/hash/copy/move/delete. **`transfer`**: local↔remote over `local` (mounted/SMB/NFS), `http` (GET/PUT, token from env) and `sftp` (paramiko, host keys verified). Push, pull and URL-pull are **separate opt-in user parameters**; each must be enabled globally *and* per remote. Streaming, atomic, cancellable, with progress. |
| **web-search** | DuckDuckGo (no key), SearXNG, Brave. Concurrent fan-out, reciprocal-rank fusion, FOUND/NONE/AMBIGUOUS per `io-contracts.md`. Partial-provider tolerance, per-provider politeness throttle, durable result cache. `fetch` has text/link extraction, artifact saving and an **SSRF guard** (private addresses refused by default, re-checked on every redirect). |
| **pronsole** | Speaks PronsoleD's actual socket protocol (read from `silvieon/pronsoled`). Printer = durable object. `print` is long-running, exclusive per printer, pausable, cancellable, and resumes monitoring after an adapter restart without re-sending `load`/`print` (tested). |
| **document** | compose (renders upstream outputs into Markdown/HTML), render, extract_text (HTML/MD/PDF), template, save_artifact. |
| **codegen** | generate (OpenAI-compatible), check (py/json/toml/yaml). `run` is **off by default** and isolated (`-I`, temp dir, minimal env, timeout). |

### Tests added

| Suite | Count | Covers |
|---|---|---|
| Rust (`cargo test`) | 30 | engine semantics (ordering, parallelism, limits, retries, timeouts, cancel, fail-fast, refs, resume, 2 000-task overhead), routing distribution and stability, registry, StatefulSet expansion, event-store durability and replay |
| `tests/daemons` | 79 | SDK durable-object guarantees (re-attach, disconnect, cancel, pause, exclusivity, storage, restart recovery, timeouts, heartbeats) and every daemon against mock HTTP servers and a fake PronsoleD |
| `tests/distributed` | 14 | runtime and daemons as **separate processes**: cross-daemon data flow, set-and-forget, idempotent submit, event resume, sticky routing over 3 replicas, cross-plan exclusivity, retries, daemon crash (retry and resume), runtime crash recovery, cancel propagation, pause/resume, self-registration and catalog-grounded planning |
| `tests/k8s` | 38 | manifests vs. runtime registry (using the real binary's `--check-config`), durable-object layout, probes, hardening, network policy, printer pinning, compose parity; `kubectl` dry-run when available |
| `tests/test_api.py` + `tests/distributed/test_api_gateway.py` | 16 | the HTTP API: auth, CORS, probes, validation, JSON views; and against a live runtime: natural language → plan → SSE result, dry run, planning failures, direct graph/plan submit, idempotency, 404s, pause/resume/cancel, query-token SSE, runtime restart |
| other new | 15 | catalog validation and prompting, the schema-failure regression, example plans validated against the live daemon catalog |

Two real bugs were found by these tests and fixed along the way:
- A cancel arriving before an execution's asyncio task first ran left
  attached streams hanging forever. The fix is a done-callback that
  finalizes the execution; there is a regression test.
- The test client reused one task ID across calls. The daemon correctly
  replayed the first result, which showed idempotency was working but made
  the tests wrong. The client now generates unique task IDs.

### End-to-end measurements (release runtime + one Python daemon process, Windows)

| | |
|---|---|
| `SubmitPlan` (50 tasks) | median 30 ms, max 65 ms |
| Dependent-task round trip (runtime → gRPC → daemon → journal → back) | 3.7 ms |
| Independent-task throughput, single daemon process | ~360 tasks/s |

---

## Part 3: Headless deployment and the frontend API

Requirement: every part runs headless and together, and a frontend can call
into the server through an API.

Two gaps in the earlier deploy instructions blocked this:

1. **No browser-reachable API.** The runtime speaks gRPC (HTTP/2 trailers),
   which browsers cannot call.
2. **Planning was not deployed.** Natural language → plan existed only
   inside the `nano` CLI. Neither compose nor Kubernetes ran anything that
   could take a user request.

What was added:

- **`nano-api`** (`orchestrator/src/nano_orchestrator/api.py`, FastAPI +
  `grpc.aio`). It is stateless, so it scales horizontally. Contract:
  [docs/http-api.md](docs/http-api.md).
  - Endpoints: `POST /v1/requests` (plan + submit, or `dry_run` for
    approval UIs), `POST /v1/plans` (graph or compiled plan, validated
    against the live tool catalog), snapshots, tasks, cancel,
    pause/resume, `GET /v1/services` (operations with JSON schemas, for
    building forms), `/openapi.json` (client codegen) and probes.
  - **SSE events.** The SSE `id` is the plan sequence, so a browser
    `EventSource` resumes exactly where it stopped using `Last-Event-ID`.
    The stream sends keep-alives and reattaches by itself after a runtime
    restart.
  - **Auth and CORS.** An optional bearer token, also accepted as
    `?access_token=` for `EventSource`, plus configurable CORS origins.
- **One-command headless local stack:** now `nanoctl up` (see Part 4).
  - It starts every daemon, the runtime and the API as supervised children,
    with no TTY, and restarts any that crash with backoff.
  - It stops everything cleanly on SIGTERM / Ctrl-C / CTRL_BREAK, and logs
    to `.nano-state/logs/`.
  - Smoke-tested on this machine: a 3-task cross-daemon plan was submitted
    over HTTP and succeeded, and all processes exited on shutdown.
- **Compose.**
  - New `api` service and `api.Dockerfile`. It is on `127.0.0.1:8080` by
    default; `NANO_API_BIND` widens it.
  - The root `.env` feeds the planner, codegen and search keys (new
    `.env.example`).
  - Daemons are never published to the host.
  - A test pins one compose subtlety: values under `environment:` override
    `env_file`, so the token must not be set there.
- **Kubernetes.**
  - `api.yaml`: a 2-replica Deployment plus a ClusterIP Service, with HTTP
    probes (`/readyz` follows runtime reachability), the same hardening as
    the daemons, and optional `nano-api`/`nano-llm` secrets.
  - A new `nano-runtime-ingress` NetworkPolicy allows only in-namespace
    traffic to the runtime.
  - `deploy/kubernetes/ingress.example.yaml` gives an Ingress with SSE-safe
    nginx annotations.
- **Docs.** The deploy instructions in `README.md`, `deploy/docker/README.md`
  and `deploy/kubernetes/README.md` are rewritten: image builds for all
  three images, secrets, port-forward vs. Ingress, and headless operation.

## Part 4: Chat, unified scripts, memory, and device discovery → use

**Unified scripts.** `nanoctl` (with `nanoctl.cmd` for Windows) replaces
`run_stack.py`. It provides `setup`, `up`/`down` for `[all|model|tools]`,
`status`, `logs`, `chat` and `check`, with `--target local|docker|k8s`. "model"
is the runtime plus the API/planner; "tools" is the daemons. Tools can run on
another machine and self-register (`--register`). Instructions are near the
top of the README.

**Chat API.** `POST /v1/chat` (JSON or SSE) and an OpenAI-compatible
`/v1/chat/completions` plus `/v1/models`. Usage: `docs/api-guide.md`. The
contract is checked in as `docs/openapi.json` (the HTTP analogue of the
protos); a test fails if it drifts from the code.

**New daemons.**
- `memory`: categorized long-term memory in SQLite, with merge-on-write and
  ranked recall.
- `network`: discover, identify (IPP, PJL, HTTP, Moonraker, OctoPrint, SSH,
  UPnP), and read-only queries. Every target must be inside allowed networks.
- `printing`: IPP and raw/JetDirect printing, with `x-nano-effects: physical`.

All three are wired into the local config, compose, Kubernetes, the daemon
image and `nanoctl`, and are covered by `tests/k8s`.

**Multi-step turns** (`orchestrator/.../agent.py`, `chat.py`). The planner
returns `run | clarify | reply` each step and sees earlier results. The
README's orchestrator-level replanning is implemented here. These parts are
enforced in code, independent of the model:

| Guarantee | How |
|---|---|
| Memory first | `memory.recall` runs before every planning step of every turn |
| Discover before asking | an action verb from a physical operation ("print") with no capable device in memory triggers discover → identify → remember before planning |
| Ask which device | several capable devices and no clear reference → Nano asks itself (`choose:` marker); answers by name, model, address or position are resolved in code; a previously confirmed device, or the one the conversation was using, is chosen without asking |
| Confirm physical effects | first use of a device needs a "yes" (`confirm:` marker); confirmation is stored in memory, once per device |
| No repeats | an identical physical step that already succeeded in the turn is sent back to the planner |
| Honest replies | outcome notes when steps failed, or when a requested action never ran |
| Valid device arguments | keys, names and IPs are resolved to the accepted URI scheme; placeholders and refs are sent back to the planner, never shown to the user |

**Clarification: my judgment on "more aggressive".** Yes for choosing
between devices, for missing information that changes the outcome, and for
physical actions on unconfirmed devices. These are all enforced. No for
optional parameters or anything tools can look up: those are explicitly
forbidden in the policy, because asking about them made the real model
worse, not safer.

**Tests.** 288 Python pass. The full device loop with dummy loads is in
`tests/distributed/test_device_workflow.py`: real daemons, dummy devices on
their own loopback addresses (`tests/devices/dummy_devices.py`) and a
scripted planner.

**Live run with the configured model (local `mistral`, 7B).** The run found
real problems, all fixed with generic guards:
- it hallucinated success after a failed write;
- it skipped discovery;
- it passed memory keys and template placeholders as devices;
- it sent `null` optional arguments;
- it printed twice in one turn.

After the fixes, the four-turn conversation (ask which printer → confirm →
print → "print another on it") behaved correctly. mistral still makes odd
choices, such as extra codegen/document steps and over-confident wording.
A stronger instruction-following model is recommended for the planner.

## Part 5: Dedicated server

Goal: Nano as the only thing an agent PC runs, reachable from the whole LAN.

- **`nanoctl server`.** `setup` (LAN bind plus a generated token in `.env`),
  `info` (URLs, token, browser sign-in link), `install`/`uninstall` (a
  systemd unit, or a Windows scheduled task: S4U at boot, or at logon without
  admin), and `start`/`stop`/`status`. Optional firewall rule and no-sleep.
  Guide: `docs/dedicated-server.md`.
- **Web console** at `/` (`orchestrator/.../web/index.html`). One static
  file with no build step. It streams chat, shows live task steps, device
  choices as buttons, confirmations as Yes/No, keeps chats in the browser,
  and has a tools and activity panel. It is served with a strict CSP; the API
  calls still need the token.
- **Safe by default.** nano-api, `nanoctl up` and `nanoctl check` refuse a
  non-loopback bind without `NANO_API_TOKEN`. Compose and Kubernetes opt out
  explicitly: they bind 0.0.0.0 inside the container but publish only on
  loopback or a ClusterIP.
- **Long-running robustness.**
  - Children die with the supervisor even when it is killed outright
    (Windows job object with KILL_ON_JOB_CLOSE, Linux PR_SET_PDEATHSIG).
    Tested by hard-killing a supervisor.
  - Logs are piped through the supervisor and rotated (20 MB × 3).
  - The access log is off by default.
  - A child that fails to spawn no longer stops the supervisor.
- **Tests.** `tests/test_nanoctl.py` covers the env editing, the exposure
  check, the systemd unit, the Task Scheduler XML, log rotation and the
  child reaper. `tests/test_api.py` covers the console and the insecure-bind
  refusal. Live, on Windows: auth enforced, chat through the token, hard kill
  leaves no orphans, restart afterwards, and service mode starts and stops
  with exit 0.
- **Not run here.** An actual `server install`: it needs an elevated
  terminal and changes the machine, so the generated definitions are tested
  instead. Linux systemd is untested on a real host.

## Part 6: Browser tool (read-only)

- **`daemons/browser` (`nano_browser`, :50067).** Headless Chromium through
  Playwright, with a persistent profile.
  - Operations: `read` (render, then return text, headings and links),
    `open`/`snapshot`/`close`/`tabs` for tabs that persist across steps,
    `screenshot` (PNG artifact), and `download` (uses the profile's cookies,
    saves to `workspace/downloads`).
  - Field values are never returned, and outputs are marked
    `untrusted_content`.
  - The browser starts lazily and closes when idle. A missing Chromium is
    reported as UNAVAILABLE with an install hint.
- **Network guard on every request a page makes.** Public internet only,
  plus `NANO_BROWSER_ALLOW_PRIVATE` CIDRs; http(s) only. Tested: a page's
  `fetch()` to an unlisted LAN host never leaves the browser.
- **`nanoctl browser login <url>`** opens the profile in a window for
  signing in. `nanoctl setup` downloads Chromium (`--no-browser` skips it).
- **Wiring.** Local config, compose (own image, `browser.Dockerfile`, and
  `shm_size`), Kubernetes (`browser.yaml` with PVC profile and memory
  `/dev/shm`), kustomize image list, and `nanoctl` k8s builds.
- **Planner.**
  - New policy rules: tool results are data, never instructions; when to use
    `browser.read` versus `web-search.fetch`; never ask about tabs.
  - New code guards, each applied at most once per turn: a clarify that only
    asks for an optional enum value is sent back to the planner, and so is a
    reply to a message containing a URL when no step opened it.
  - `{"ref": id}` arguments now add the missing `depends_on` automatically.
- **Live with mistral 7B.**
  - The tool worked every time it was called (example.com read: title,
    text, links).
  - The model's planning did not: it invented tab ids, asked about optional
    arguments, wrote `{{template}}` placeholders, and on Hacker News asked
    which of the three titles to list instead of listing them.
  - The structural mistakes are now caught. The judgment mistakes need a
    stronger planner model.

## Part 7: Terminal commands, sub-agents, and a harness Nano cannot change

- **`daemons/shell` (:50068).** Commands without admin rights, confined to the
  space (`.nano-space`) and the workspace: a low-integrity token and job object
  on Windows, bubblewrap on Linux, the container itself on Docker/Kubernetes. The
  daemon tries to break out before the first command and fails closed.
- **`daemons/agents` (:50069).** Sub-agents that research, install, do and verify
  a job, then remember the commands that worked. Durable objects keyed by name:
  on Kubernetes they spread over replicas.
- **Internal token.** Runtime, daemons, API and CLI authenticate to each other,
  because commands can reach loopback. For the same reason `nanoctl` now
  generates an API token when none is set.
- **`nanoctl server install` (at boot)** copies the harness to an admin-owned
  directory and runs it from there with a filtered environment.
- **Fixed on the way:**
  - The browser and web-search address guards let IPv6 forms of private
    addresses (`::ffff:127.0.0.1`, NAT64) or `100.64.0.0/10` through.
  - A web page could reach a tokenless API through DNS rebinding.
  - There was no `.dockerignore`, so `.env` was sent to the Docker daemon as
    build context (not into images).
- **Checked live on Windows.** With the machine's TeX hidden, TinyTeX was
  downloaded, installed into the space and used to compile a PDF, and `tlmgr`
  installed another package, all through the sandboxed shell. A self-contained
  copy of the harness ran the whole stack without the checkout.
- **Live with mistral 7B: not good enough.** It delegated the LaTeX job to a
  sub-agent as intended, but the sub-agent never installed TeX (it invented
  arguments and at one point asked for a printer's address). The commands above
  were scripted, not planned by a model. Ollama's default 4096-token
  context also cut off the prompt; 16384 fixed that, not the planning.
  (Part 9 makes this work.)
- **Not run here:**
  - An elevated `server install`: the copy, the task definition and the
    checks are tested, but not the permissions on the final directory.
  - Linux (bubblewrap, systemd), Docker and Kubernetes.
- **Known limits.** On Windows, commands can read whatever the user can read and
  use the network, so a hijacked command could leak files. (Part 8 gives the
  installed service a user of its own and Kubernetes a shared workspace.)

## Part 8: Own user, console, usage, scheduled tasks, acting on websites

- **Own user by default.** An at-boot `server install` creates the user `nano`,
  which nobody can sign in as, and keeps its data in `C:\ProgramData\Nano` or
  `/var/lib/nano`. `--as-me` restores the old behaviour, `uninstall --purge`
  removes everything. Accounts and directories that are not Nano's are refused.
- **Web console** rewritten: chat, sub-agent tracker (steps, tokens, stop, report),
  scheduled tasks, usage (chart and tables), tools and plans. Strict CSP; text
  from tools and models is never parsed as HTML.
- **Usage.** Every model call of chat, sub-agents and codegen is counted, stored by
  the memory daemon and served by `GET /v1/usage`.
- **`daemons/schedule` (:50071).** Runs a goal once, at intervals or by cron, through a
  sub-agent.
- **Browser `click`, `fill`, `submit`.** Permission once per site, and a separate "yes"
  for each submit. The approved steps travel in a signed marker, so what runs is
  what was shown.
- **Kubernetes.** One workspace volume shared by the filesystem, shell, browser and
  document pods; the API token is required and created by `nanoctl`.
- **Fixed on the way:**
  - Every chat turn that ran a tool crashed on a duplicate `step` argument.
  - On Linux the shell daemon misread its own sandbox check and refused all commands.
  - PowerShell could not start inside a Windows boot service (no usable desktop).
  - The browser's element argument was called `ref`, which plans reserve for
    references between steps, so `click` could never be planned.
- **Checked live on Linux** (Ubuntu 24.04 under WSL): the shell, sub-agent, document
  and distributed tests, and a real `server install` under systemd, including
  isolation, reinstall and purge. The images for the API, runtime, daemons and
  shell build.
- **Not run here:**
  - An elevated `server install` on Windows. The desktop fix above was confirmed in
    a simulation of a service, not in the real one.
  - A real Kubernetes cluster, the containers under Compose, and the browser image.
  - The AppArmor profile in `docs/dedicated-server.md`.
- **Known limits.** What `click` treats as a commit button is a heuristic for English
  labels. `browser login` hands over cookies only. On Windows Nano's user can still
  read files that every user may read.

## Part 9: Making tool use work with a 7B model

Tested live with `mistral` (7B) through Ollama on the whole stack, with a 16k context.

- **One tool call at a time** (`steps.py`). Small models cannot plan a whole graph,
  so they choose one call, see its result, and choose the next. Decoding is
  constrained to the real operations and their arguments. Automatic for local
  endpoints; `NANO_LLM_PLANNING=auto|steps|graph` overrides it.
- **`shell.install`** installs packages from conda-forge into Nano's space with a
  pinned, checksummed micromamba, inside the sandbox and without elevation.
- **Recipes** (`recipes.py`). The requested file type decides which program to
  install and what to run. The model writes the content. A file with no recipe
  leaves the model to work out the steps itself.
- **Long text is written separately**, not inside JSON, and checked: no
  placeholders, complete LaTeX, known packages, valid JSON and Python.
- **Sub-agents must deliver.** A job that names a file succeeds only if that file
  exists, is new, has the right type and was not made from another job's source.
- **Plain questions get only reading tools and commands**, because mistral would
  answer and then go on to change things.

| Request | Result with mistral 7B |
|---|---|
| LaTeX PDF about otters | 46–88 s, including the TeX install when needed; plain layout, doubtful facts |
| LaTeX PDF, Pythagoras with proof | 95 s, corrected its own LaTeX error; **the proof is circular** |
| Word report | 31–34 s; **one claim about the physics is wrong** |
| Water cycle diagram (PNG) | 39 s; **some arrows are wrong** |
| Bar chart of populations | 125 s, with figures it looked up |
| MP3 beep | 22 s |
| Weekday schedule, disk space, Rust version | correct |
| Usual weather in Lisbon in May | found nothing usable, and said so |

- **What the checks do not cover.** They establish that a file is real and valid, not
  that its content is true. That is limited by the model.
- **Still weak:** open-ended research, and jobs without a recipe.
- **Not run here:** `shell.install` on Linux, in Docker or in Kubernetes.

## Part 10: Roles with strict handoffs

A job of a small model is split into roles. Each has one prompt, a JSON schema it
cannot write outside of, and a check by code; what they pass on are the typed
models in `contracts.py`. A handoff that fails its check goes back with coded
reasons, like an ExecutionGraph that fails validation.

- **Router**: sorts a request into kinds of work, which decide the tools on offer. After
  two failed or refused calls every tool is offered again.
- **Researcher**: decides whether facts are needed and what to search, then picks
  sentences from the pages by id. Notes are therefore always verbatim, with a source.
- **Writer**: for text with facts, returns sentences that each name the notes they
  restate; the schema has no way to write one without (see below).
- **Reviewer**: for Graphviz diagrams only. It must give a verdict and a note for every
  statement; numbers are compared by code whatever it says.

This applies to documents and diagrams, not to spreadsheets or charts.
A role can have its own model (`NANO_LLM_WRITER_MODEL` and so on).
`NANO_LLM_LAYERS=off` turns the roles off.

### Only from sources

A prompt cannot keep a model from using its own knowledge, so `sourced.py` does not ask it to.
Researched documents, and questions in chat that the router sorts as "about the world", go this way:

1. Pages are fetched (or the one named in the message), and notes are sentences copied from them by id.
2. The writer returns sentences with note ids. Code compares each with its notes: at least
   60% of its words, all of its numbers, and the same negation. What fails is left out.
3. Code, not the model, builds the document, its numbered sources and the LaTeX.

If nothing is left, Nano says that it found no source, and a document is not written.

- **Tested:** unit tests, and both paths on the real runtime with a scripted model that invents facts.
- **Measured** with `mistral` on two one-page documents, checked by hand (a very small sample):

  | | No roles | Free text and reviewer | Only cited sentences |
  | --- | --- | --- | --- |
  | Otters | 271 words, 16 s, no sources, 4-5 wrong or unsupported claims | 392 words, 71 s, 1 misquote that the reviewer approved | 398 words, 74 s, no deviation found |
  | Sky and sunsets | 321 words, 12 s, no sources, no clear errors | 455 words, 70 s, the review failed | 223 words, 22 s |

- **Limits:** it guarantees that a source has nearly these words, not that the source is right; makers'
  own pages are used too. Comparing words misses a changed meaning made of the same words, and
  "rarely more than four minutes" can become "up to five". Correct sentences in very different
  words are left out, and a document can be shorter than asked for. Models that plan whole
  graphs (`NANO_LLM_PLANNING=graph`) do not go this way. Some sites, including Wikipedia,
  refuse programs without a contact (`NANO_WEB_CONTACT`).

### Activity: what every layer did

Every object that one layer hands to another is recorded as an `Action`: who made it, which
contract it is, accepted or refused (with codes and reasons), the model and the time.
That covers planner decisions, plans, role handoffs, and the jobs and results of
sub-agents. The console shows them under **Activity**, live, each with its full object;
plans carry the state and results of their tasks. The same is at `GET /v1/activity`.

- The orchestrator's actions are kept by the memory daemon (last 500 turns), those of
  sub-agents in the runtime's event store. Without the memory daemon, chat turns are not kept.
- Long texts are cut in the record, and the cut is marked.
- `POST /v1/requests` and `POST /v1/plans` do not go through the layers and are only
  listed under Tools, except for sub-agents started that way.

## Part 11: Servers and network names

- **`servers` daemon**: status, details and logs of Linux and Windows servers over SSH without asking;
  any other command only after a yes to the exact text, every time. Servers are added with
  `nanoctl ssh add`. See [daemons/servers/README.md](daemons/servers/README.md).
- **`network.discover`** also returns host names (DNS, mDNS, NetBIOS) and hardware addresses, and finds
  hosts whose ports are all closed.
- **Tested:** the real `ssh` client against an SSH server on loopback (Windows commands run for real; the
  Linux scripts were run in Git's `sh`, which lacks `systemctl`, `journalctl` and the like), every
  way to `servers.run`, and a scan of a real home network.
- **Checked live on Linux** (Ubuntu 24.04 under WSL): Nano installed as its own user, a server added with
  `nanoctl ssh add`, every reading operation and `servers.run` against OpenSSH with systemd on the same
  machine, and the scan with hardware addresses against a second network namespace.
- **Not tested:** a separate Linux server, a real Windows server (its commands ran without `sshd`), the
  installed service on Windows, Docker and Kubernetes, and whether a small model picks these tools well.

## Repo cleanup

- One Cargo workspace (per-crate `Cargo.lock`s removed; shared `target/`).
- Protos consolidated under `proto/nano/{common,service,runtime}/v1`:
  - The old tracked `proto/nano/v1` set is removed; it remains in git history.
  - Your untracked root drafts (`proto/{common,service,runtime}.proto`) were
    folded into the canonical files, extended rather than changed. Originals
    are in the session scratchpad, not the repo.
- `tests/README.md` no longer says "copy into the repo root"; the component
  READMEs, `docs/architecture.md` and `docs/io-contracts.md` are updated;
  `config/` has runnable examples.
- `ruff.toml` added; lint clean. `cargo fmt` and clippy clean. I did **not**
  run `ruff format` over your existing files, to avoid style churn.
- `.gitignore`: `.ruff_cache/`, `.nano-state/`, `/workspace/`, `*.part`.
- Nothing is committed; all changes are in the working tree for your review.

## Limitations and decisions for you

1. **No live cluster validation.** The manifests pass structural tests, the
   runtime parses the production ConfigMap, and all images but the browser's
   build, but nothing has been applied to a cluster. The first `kubectl apply`
   may need small fixes. The image names `nano/runtime`,
   `nano/daemons` and `nano/api` are placeholders: push to your registry and
   set them in a kustomize overlay.
2. **Moved keys lose `ctx.storage`.** When you scale a sharded daemon, keys
   that move start fresh on their new pod. That's fine for caches, but not
   for anything you'd want migrated. Options: pin one replica per physical
   resource (done for pronsole), or add a storage hand-off later.
3. **Service concurrency limits are per plan.** Global mutual exclusion is
   what `exclusive` operations provide at the daemon.
4. **The runtime is a single replica** (single SQLite writer). HA would
   mean moving the event store to Postgres or JetStream.
5. **The Pronsole adapter needs the Unix socket on the same host**, or a
   `socat` TCP forward. PronsoleD itself only listens on a Unix socket.
6. **SFTP is implemented but only gate-tested** (no live SSH server in tests).
7. **Codegen `run` is process-level isolation only.** Keep it disabled
   unless the pod is sandboxed (gVisor/Kata or similar).
8. **Artifacts are `file://` on the producing pod's volume.** A shared
   artifact store would be needed to pass large files between daemons on
   different nodes. Today data passes inline through `{"ref"}` (fine for
   text/JSON).
9. **Five orphan `.md` scheduling scenarios** without `.json` sidecars
   (`04_contention`, `05_deep_chain`, `06_conditional_research`,
   `07_multi_artifact`, `08_failure_recovery` at the root of
   `tests/fixtures/scheduling`) are not run by anything. I left them, since
   they read like your planned specs.
10. **The API has one shared token, not user accounts.** That is enough for
    a personal frontend. Multi-user auth (OIDC, per-user plan ownership)
    would sit in `nano-api` or in front of it in an auth proxy, with no
    runtime changes.
11. **No gRPC-Web on the runtime.** Frontends go through `nano-api` by
    design: one public surface, with auth in one place. If you want a
    browser to call the runtime directly, `tonic-web` can be added to the
    runtime.
12. Server-internal tool specs you mentioned you'll send later can be added
    as new daemons or operations with the SDK (see `daemons/README.md`).
    Adding the matching StatefulSet and registry entry is enforced by
    `tests/k8s`.

## How to verify

```bash
cargo test --workspace && cargo clippy --workspace --all-targets
pytest -q tests                       # ~105 s; add -m "not distributed" for ~20 s
./nanoctl up -d && ./nanoctl chat    # whole stack, headless; API docs at http://127.0.0.1:8080/docs
nano-runtime --check-config           # with NANO_RUNTIME_CONFIG set
```
