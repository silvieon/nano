# Docker

| File | |
|---|---|
| `runtime.Dockerfile` | `nano/runtime`: `nano-runtime` + `nano-scheduler` (multi-stage Rust build) |
| `daemons.Dockerfile` | `nano/daemons`: every Python tool daemon; choose one with `-m <module>` |
| `api.Dockerfile` | `nano/api`: `nano-api`, the HTTP/JSON + SSE gateway for frontends |
| `compose.yaml` | full stack without Kubernetes, all headless |
| `runtime.compose.toml` | runtime registry for compose (plain endpoints) |

## Run the stack

From the repository root:

```bash
docker compose -f deploy/docker/compose.yaml up -d --build
docker compose -f deploy/docker/compose.yaml --profile printer up -d   # also the pronsole adapter
docker compose -f deploy/docker/compose.yaml logs -f api runtime
```

Every service runs detached with `restart: unless-stopped` and needs no TTY.
Plans survive container restarts: the runtime's event store and every
daemon's journal live on named volumes.

| Host endpoint | Service | Used by |
|---|---|---|
| `http://127.0.0.1:8080` | `nano-api` (`/docs`, `/openapi.json`) | frontends, scripts ([docs/http-api.md](../../docs/http-api.md)) |
| `127.0.0.1:50050` | `nano-runtime` gRPC | the `nano` CLI |

Tool daemons are not published to the host. Only the runtime calls them.

## Configuration

Compose reads the repository-root `.env` (optional; see `.env.example`) into
the `api`, `web-search`, `codegen` and `agents` containers:

| Variable | |
|---|---|
| `NANO_LLM_PROVIDER`, `NANO_LLM_BASE_URL`, `NANO_LLM_MODEL`, `NANO_LLM_API_KEY` | planner for `POST /v1/requests`; codegen also uses these |
| `NANO_API_TOKEN` | bearer token for `/v1/*`. Set it before using `NANO_API_BIND`. |
| `NANO_API_CORS_ORIGINS` | browser origins for your frontend, e.g. `http://localhost:5173` |
| `NANO_SEARCH_PROVIDERS`, `NANO_BRAVE_API_KEY`, `NANO_SEARXNG_URL` | web search |

The API port binds to loopback. To reach it from other machines, set
`NANO_API_BIND=0.0.0.0` in your shell or in `deploy/docker/.env` (it is a
compose interpolation variable, not a container setting), and only once
`NANO_API_TOKEN` is set.

An LLM running on the host (Ollama, LM Studio and similar) is reachable from
the containers as `http://host.docker.internal:<port>/v1`.

Compose needs `NANO_INTERNAL_TOKEN`, which keeps the commands Nano runs from
calling the runtime. `nanoctl up --target docker` generates it. If you call
`docker compose` yourself, export a random value first.

The `shell` container is the sandbox for those commands. It has a read-only image,
no capabilities, its own network (without the API), and the `space` and
`workspace` volumes. `docker volume rm nano_space` removes what Nano installed.

The `filesystem`, `shell`, `browser` and `document` (read-only) containers share the
`workspace` volume. The `schedule` container runs scheduled tasks in the time zone
`TZ` from `.env`, UTC if it is not set.

## Build images individually

```bash
docker build -f deploy/docker/runtime.Dockerfile -t nano/runtime:0.2.0 .
docker build -f deploy/docker/daemons.Dockerfile -t nano/daemons:0.2.0 .
docker build -f deploy/docker/api.Dockerfile     -t nano/api:0.2.0 .
docker build -f deploy/docker/browser.Dockerfile -t nano/browser:0.2.0 .
docker build -f deploy/docker/shell.Dockerfile   -t nano/shell:0.2.0 .
```
