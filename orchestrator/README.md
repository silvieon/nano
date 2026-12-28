# Nano Orchestrator

The Nano orchestrator owns semantic planning and compilation, and talks to
the runtime. It does not depend on a specific LLM provider.

```text
human input
    │
    ▼
LLMClient  ◄── tool catalog (ListServices → Describe), cached
    │
    ▼
ExecutionGraph ──► validation (structure + catalog) ──► repair loop
    │
    ▼
Plan Compiler ──► RuntimePlan
    │
    ▼
RuntimeClient.submit()  → plan id (returns immediately)
RuntimeClient.events()/wait()  → optional, resumable observation
```

Two front doors share this pipeline: the `nano` CLI and `nano-api`, the
headless HTTP/JSON + SSE gateway for frontends
([docs/http-api.md](../docs/http-api.md)).

| Module | |
|---|---|
| `models.py` | `ExecutionGraph`, `RuntimePlan` (Pydantic, `extra="forbid"`) |
| `validation.py` | deterministic structural checks; catalog checks when given one |
| `graph_utils.py` | shared `{"ref": ...}` walking and O(V+E) cycle detection |
| `compiler.py` | ExecutionGraph → RuntimePlan |
| `planning.py` | `plan_request(request, llm, catalog=...)`: generate → validate → repair |
| `steps.py` | one tool call at a time, for small local models: call schema, prompts, checks on written text |
| `recipes.py` | how to make a file of a given type (which tool to install, what to run), used with `steps.py` |
| `catalog.py` | `ToolCatalog`: deployed services/operations, prompt rendering, validation |
| `llm.py` | `LLMClient` protocol, OpenAI-compatible client, custom adapters |
| `runtime_client.py` | gRPC client for `nano-runtime` |
| `api.py` | `nano-api`: FastAPI gateway (async gRPC to the runtime, SSE event streams, bearer auth, CORS) |
| `cli.py` | `nano` command (`run`, `submit`, `watch`, `status`, `cancel`, `pause`, `resume`, `services`, `plans`) |

```bash
pip install -e proto/python -e "orchestrator[api]"
nano --runtime 127.0.0.1:50050 run --detach "Fetch the PETG first-layer guide and save it to notes/petg.md"
NANO_RUNTIME_ADDR=127.0.0.1:50050 nano-api        # http://127.0.0.1:8080/docs
```
