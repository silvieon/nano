"""``nano-api``: headless HTTP/JSON gateway for frontends.

Browsers cannot call the runtime's gRPC API directly, and LLM planning lives
in the orchestrator, so this service is the single entry point for UIs and
other HTTP clients:

    POST /v1/chat                        chat turn: plan -> run tools -> reply (JSON or SSE)
    POST /v1/chat/completions            the same, OpenAI-compatible (GET /v1/models)
    POST /v1/requests                    natural language -> plan -> submit
    POST /v1/plans                       submit an ExecutionGraph or RuntimePlan
    GET  /v1/plans                       list plans
    GET  /v1/plans/{id}                  snapshot (tasks, outputs, errors)
    GET  /v1/plans/{id}/tasks/{task}     one task
    GET  /v1/plans/{id}/events           Server-Sent Events, resumable
    POST /v1/plans/{id}/cancel
    POST /v1/plans/{id}/tasks/{task}/{pause|resume|cancel}
    GET  /v1/agents                      sub-agents: state, steps, tokens
    GET  /v1/usage                       model calls and tokens by day, model, source
    GET  /v1/schedules                   scheduled tasks (POST creates; DELETE /{name})
    POST /v1/schedules/{name}/{pause|resume|run}
    GET  /v1/services                    deployed daemons and operations
    GET  /healthz, /readyz               probes (no auth)
    GET  /docs, /openapi.json            interactive docs / client codegen

Every write returns as soon as the runtime has durably recorded it (set and
forget). Event streams carry the per-plan ``sequence`` as the SSE ``id``, so
``EventSource`` reconnects resume exactly where they stopped
(``Last-Event-ID``), and ``?after=N`` resumes from any cursor.

Configuration (environment):

    NANO_RUNTIME_ADDR       runtime gRPC address        (127.0.0.1:50050)
    NANO_API_ADDR           listen host:port            (127.0.0.1:8080)
    NANO_API_TOKEN          bearer token; unset = no auth (bind to localhost!)
    NANO_API_CORS_ORIGINS   comma-separated origins, or "*"
    NANO_API_ROOT_PATH      path prefix when served behind a proxy
    NANO_API_ACCESS_LOG     "1" logs every request (off)
    NANO_API_UI             "off" disables the built-in web console at / (on)
    NANO_API_ALLOW_INSECURE "1" allows listening beyond loopback without a token
    NANO_LLM_*              planner configuration (see llm.py)
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import grpc
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from google.protobuf import json_format
from pydantic import BaseModel, ConfigDict, Field, model_validator

from nano.runtime.v1 import runtime_pb2, runtime_pb2_grpc
from nano.service.v1 import service_pb2
from nano_rpc import aio_channel

from . import activity, trace
from .catalog import ToolCatalog
from .chat import ChatEvent, ChatOptions, normalize_messages, record_usage, run_chat, run_plan
from .compiler import PlanCompileError, compile_execution_graph
from .contracts import Action
from .llm import LLMClient
from .models import ExecutionGraph, RuntimePlan, RuntimeTask
from .runtime_client import _struct, plan_state_name, task_state_name
from .usage import Meter, metered, report_plan, usage_plan
from .validation import validate_execution_graph

log = logging.getLogger("nano.api")

API_VERSION = "1"
HEARTBEAT_SECONDS = 15.0
_ENUM_PREFIXES = ("TASK_STATE_", "PLAN_STATE_", "CONTROL_COMMAND_", "FAILURE_CLASS_")


# -- JSON views of runtime messages (stable frontend contract) --------------


def _strip_enums(value: Any) -> Any:
    if isinstance(value, str):
        for prefix in _ENUM_PREFIXES:
            if value.startswith(prefix):
                return value.removeprefix(prefix)
        return value
    if isinstance(value, dict):
        return {k: _strip_enums(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_strip_enums(v) for v in value]
    return value


def _msg(message: Any) -> dict[str, Any]:
    return _strip_enums(json_format.MessageToDict(message, preserving_proto_field_name=True))


def _error(err: Any) -> dict[str, Any] | None:
    if not err.code and not err.message:
        return None
    return {
        "code": err.code,
        "message": err.message,
        "retryable": err.retryable,
        "failure_class": _msg(err).get("failure_class"),
        "details": dict(err.details),
    }


def task_json(t: runtime_pb2.TaskSnapshot) -> dict[str, Any]:
    return {
        "task_id": t.task_id,
        "service": t.service,
        "operation": t.operation,
        "state": task_state_name(t.state),
        "attempt": t.attempt,
        "depends_on": list(t.depends_on),
        "object_key": t.object_key,
        "endpoint": t.endpoint,
        "output": json_format.MessageToDict(t.output) if t.HasField("output") else None,
        "artifacts": [_msg(a) for a in t.artifacts],
        "error": _error(t.error) if t.HasField("error") else None,
    }


def plan_json(s: runtime_pb2.PlanSnapshot) -> dict[str, Any]:
    return {
        "plan_id": s.plan_id,
        "state": plan_state_name(s.state),
        "created_unix_ms": s.created_unix_ms,
        "updated_unix_ms": s.updated_unix_ms,
        "labels": dict(s.labels),
        "last_sequence": s.last_sequence,
        "tasks": [task_json(t) for t in s.tasks],
    }


def event_json(e: runtime_pb2.RuntimeEvent) -> dict[str, Any]:
    kind = e.WhichOneof("payload") or "unknown"
    out: dict[str, Any] = {
        "plan_id": e.plan_id,
        "sequence": e.sequence,
        "task_id": e.task_id,
        "timestamp": e.timestamp.ToJsonString() if e.HasField("timestamp") else None,
        "type": kind,
    }
    if kind == "task_state":
        ts = e.task_state
        out["task_state"] = {
            "state": task_state_name(ts.state),
            "attempt": ts.attempt,
            "message": ts.message,
            "endpoint": ts.endpoint,
            "error": _error(ts.error) if ts.HasField("error") else None,
            "output": json_format.MessageToDict(ts.output) if ts.HasField("output") else None,
        }
    elif kind == "plan_state":
        out["plan_state"] = {"state": plan_state_name(e.plan_state.state), "message": e.plan_state.message}
    elif kind == "tool_event":
        out["tool_event"] = _msg(e.tool_event)
    return out


def _json_or_none(text: str) -> Any:
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def service_json(s: runtime_pb2.ServiceEntry) -> dict[str, Any]:
    d = s.descriptor
    return {
        "service": s.service,
        "source": s.source,
        "endpoints": list(s.endpoints),
        "version": d.version,
        "instance_id": d.instance_id,
        "durable": d.durable,
        "supports": {
            "cancel": d.supports_cancel, "pause": d.supports_pause,
            "resume": d.supports_resume, "streaming": d.supports_streaming,
        },
        "operations": [
            {
                "name": op.name,
                "description": op.description,
                "long_running": op.long_running,
                "exclusive": op.exclusive,
                "resumable": op.resumable,
                "object_key_argument": op.object_key_argument,
                "produces_artifacts": op.produces_artifacts,
                "input_schema": _json_or_none(op.input_schema_json),
                "output_schema": _json_or_none(op.output_schema_json),
            }
            for op in d.operations
        ],
    }


def _turn_error(e: Exception) -> dict[str, str]:
    if isinstance(e, grpc.aio.AioRpcError):
        return {"code": e.code().name, "message": e.details() or e.code().name}
    return {"code": "INTERNAL", "message": str(e) or type(e).__name__}


def _failures_json(failures) -> list[dict[str, Any]]:
    return [
        {"code": str(f.code), "node_id": f.node_id, "message": f.message, "source": f.source}
        for f in failures
    ]


# -- request bodies -----------------------------------------------------------


class SubmitOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: str | None = Field(None, description="Idempotency key; resubmitting the same id never duplicates work.")
    labels: dict[str, str] = Field(default_factory=dict)
    max_concurrency: int = Field(0, ge=0)
    fail_fast: bool = False


class NaturalLanguageRequest(SubmitOptions):
    request: str = Field(..., min_length=1, max_length=20_000)
    use_catalog: bool = Field(True, description="Constrain planning to the deployed tools.")
    dry_run: bool = Field(False, description="Plan and validate only; do not submit.")
    max_repairs: int = Field(2, ge=0, le=5)


class PlanSubmission(SubmitOptions):
    graph: ExecutionGraph | None = None
    plan: RuntimePlan | None = None
    validate_against_catalog: bool = True

    @model_validator(mode="after")
    def _one_of(self) -> PlanSubmission:
        if (self.graph is None) == (self.plan is None):
            raise ValueError("provide exactly one of 'graph' or 'plan'")
        return self


class ScheduleRequest(BaseModel):
    """What to do, and exactly one of ``cron``, ``every_minutes`` and ``at``."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., min_length=1, max_length=100, description="An existing task with this name is replaced.")
    goal: str = Field(..., min_length=1, max_length=8000)
    cron: str | None = Field(None, description="minute hour day month weekday, in the server's local time")
    every_minutes: int | None = Field(None, ge=5)
    at: str | None = Field(None, description="Date and time, e.g. 2027-01-31T08:30 (server's local time)")


class Reason(BaseModel):
    reason: str = ""


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")
    role: Literal["system", "user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[ChatMessage] = Field(
        default_factory=list, description="Full conversation so far; the last message is the user's turn."
    )
    message: str | None = Field(None, description="Shorthand for a single user message (appended to messages).")
    stream: bool = Field(False, description="Stream the turn as Server-Sent Events.")
    timeout_s: float = Field(300, gt=0, le=3600, description="How long to wait for tools before replying.")
    use_catalog: bool = True
    max_repairs: int = Field(2, ge=0, le=5)
    labels: dict[str, str] = Field(default_factory=dict)

    def normalized(self) -> list[dict[str, str]]:
        msgs = [m.model_dump() for m in self.messages]
        if self.message:
            msgs.append({"role": "user", "content": self.message})
        return msgs


class OpenAIChatRequest(BaseModel):
    """Subset of the OpenAI chat-completions request; unknown fields ignored."""

    model_config = ConfigDict(extra="ignore")
    model: str = "nano"
    messages: list[dict[str, Any]]
    stream: bool = False
    nano: dict[str, Any] | None = Field(None, description="Nano extensions: timeout_s, use_catalog.")


# -- application ----------------------------------------------------------------


class _State:
    def __init__(self, runtime_addr: str, llm_factory: Callable[[], LLMClient], catalog_ttl: float) -> None:
        self.runtime_addr = runtime_addr.removeprefix("http://")
        self.llm_factory = llm_factory
        self.catalog_ttl = catalog_ttl
        self.channel: grpc.aio.Channel | None = None
        self.stub: runtime_pb2_grpc.RuntimeServiceStub | None = None
        self._llm: LLMClient | None = None
        self._catalog: tuple[float, ToolCatalog] | None = None
        self._catalog_lock = asyncio.Lock()
        self.finished: dict[str, dict[str, Any]] = {}  # plans that will not change any more

    def llm(self) -> LLMClient:
        if self._llm is None:
            self._llm = self.llm_factory()
        return self._llm

    async def services(self) -> list[runtime_pb2.ServiceEntry]:
        resp = await self.stub.ListServices(runtime_pb2.ListServicesRequest(), timeout=10)
        return list(resp.services)

    async def catalog(self) -> ToolCatalog:
        async with self._catalog_lock:
            now = time.monotonic()
            if self._catalog and now - self._catalog[0] < self.catalog_ttl:
                return self._catalog[1]
            entries = await self.services()
            catalog = ToolCatalog.from_describe(e.descriptor for e in entries if e.HasField("descriptor"))
            self._catalog = (now, catalog)
            return catalog


def _default_llm_factory() -> LLMClient:
    from .llm import load_llm_client

    return load_llm_client()


_GRPC_HTTP = {
    grpc.StatusCode.NOT_FOUND: 404,
    grpc.StatusCode.INVALID_ARGUMENT: 400,
    grpc.StatusCode.ALREADY_EXISTS: 409,
    grpc.StatusCode.FAILED_PRECONDITION: 409,
    grpc.StatusCode.UNAVAILABLE: 503,
    grpc.StatusCode.DEADLINE_EXCEEDED: 504,
    grpc.StatusCode.PERMISSION_DENIED: 403,
    grpc.StatusCode.UNAUTHENTICATED: 401,
    grpc.StatusCode.RESOURCE_EXHAUSTED: 429,
}


WEB_UI = Path(__file__).with_name("web")
WEB_FILES = {"": ("index.html", "text/html"), "app.js": ("app.js", "text/javascript"),
             "style.css": ("style.css", "text/css")}
# The console keeps the token in localStorage and sends it as a header. A cookie would also go to
# every other port of this host, including servers that Nano's own commands may start. What
# protects localStorage is that no foreign or inline script can run here.
WEB_HEADERS = {
    "Cache-Control": "no-cache",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; "
                               "require-trusted-types-for 'script'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
}
_TOOL_HTTP = {"NOT_FOUND": 404, "INVALID_INPUT": 400, "PERMISSION_DENIED": 403}
LOOPBACK = ("127.0.0.1", "localhost", "::1", "[::1]")


def insecure_bind(host: str, token: str | None) -> bool:
    """True when the API would accept unauthenticated requests from the network."""
    return not token and host not in LOOPBACK


def local_host_header(host: str) -> bool:
    """An IP address or a name without a public domain: not something DNS rebinding can produce."""
    name = urlsplit(f"//{host}").hostname or ""
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return "." not in name or name.endswith((".local", ".localhost", ".lan", ".internal", ".svc", ".cluster.local"))


def create_app(
    runtime_addr: str | None = None,
    *,
    token: str | None = None,
    cors_origins: list[str] | None = None,
    llm_factory: Callable[[], LLMClient] | None = None,
    catalog_ttl: float = 30.0,
    root_path: str = "",
    ui: bool | None = None,
) -> FastAPI:
    runtime_addr = runtime_addr or os.environ.get("NANO_RUNTIME_ADDR", "127.0.0.1:50050")
    token = token if token is not None else (os.environ.get("NANO_API_TOKEN") or None)
    if cors_origins is None:
        cors_origins = [o.strip() for o in os.environ.get("NANO_API_CORS_ORIGINS", "").split(",") if o.strip()]
    state = _State(runtime_addr, llm_factory or _default_llm_factory, catalog_ttl)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        state.channel = aio_channel(
            state.runtime_addr,
            options=[("grpc.keepalive_time_ms", 20_000), ("grpc.max_receive_message_length", 64 << 20)],
        )
        state.stub = runtime_pb2_grpc.RuntimeServiceStub(state.channel)
        log.info("nano-api -> runtime %s (auth %s)", state.runtime_addr, "on" if token else "off")
        try:
            yield
        finally:
            await state.channel.close()

    app = FastAPI(
        title="Nano API",
        version=API_VERSION,
        description="Headless HTTP/JSON gateway to the Nano runtime and planner.",
        lifespan=lifespan,
        root_path=root_path or os.environ.get("NANO_API_ROOT_PATH", ""),
    )
    app.state.nano = state

    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "Last-Event-ID"],
            allow_credentials="*" not in cors_origins,
            expose_headers=["Location"],
        )

    @app.exception_handler(grpc.aio.AioRpcError)
    async def _rpc_error(_req: Request, exc: grpc.aio.AioRpcError) -> JSONResponse:
        status = _GRPC_HTTP.get(exc.code(), 502)
        return JSONResponse(
            {"error": {"code": exc.code().name, "message": exc.details() or exc.code().name}},
            status_code=status,
        )

    def require_auth(request: Request) -> None:
        if not token:
            # Without a token, being on this machine is the only credential. A web page
            # must not be able to borrow it by pointing its own domain at 127.0.0.1.
            if not local_host_header(request.headers.get("host", "")):
                raise HTTPException(403, "unexpected Host header; set NANO_API_TOKEN to serve other names")
            return
        supplied = ""
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            supplied = header[7:].strip()
        elif request.url.path.endswith("/events"):
            # EventSource cannot set headers. Elsewhere a token in the URL would only end up in logs.
            supplied = request.query_params.get("access_token", "")
        if not hmac.compare_digest(supplied.encode(), token.encode()):
            raise HTTPException(401, "missing or invalid bearer token", headers={"WWW-Authenticate": "Bearer"})

    auth = [Depends(require_auth)]

    # -- probes --------------------------------------------------------------

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz() -> JSONResponse:
        try:
            # Cheap, local to the runtime (ListServices would wait on every daemon).
            await state.stub.ListPlans(runtime_pb2.ListPlansRequest(limit=1), timeout=2)
        except grpc.aio.AioRpcError as e:
            return JSONResponse({"status": "runtime unavailable", "detail": e.code().name}, status_code=503)
        return JSONResponse({"status": "ok"})

    # -- web console ---------------------------------------------------------

    if ui is None:
        ui = os.environ.get("NANO_API_UI", "on").strip().lower() not in ("0", "off", "false", "no")
    if ui and WEB_UI.is_dir():
        @app.get("/", include_in_schema=False)
        async def root() -> RedirectResponse:
            return RedirectResponse("ui/", status_code=307)

        @app.get("/ui", include_in_schema=False)
        async def ui_bare() -> RedirectResponse:
            return RedirectResponse("ui/", status_code=307)

        @app.get("/ui/{name}", include_in_schema=False)
        async def ui_file(name: str) -> FileResponse:
            # Static files; the page authenticates its own API calls with the token the user enters.
            if name not in WEB_FILES:
                raise HTTPException(404)
            file, media_type = WEB_FILES[name]
            return FileResponse(WEB_UI / file, media_type=media_type, headers=WEB_HEADERS)

        @app.get("/ui/", include_in_schema=False)
        async def ui_page() -> FileResponse:
            return await ui_file("")

    # -- services ------------------------------------------------------------

    @app.get("/v1/services", dependencies=auth)
    async def list_services() -> dict[str, Any]:
        return {"services": [service_json(s) for s in await state.services()]}

    # -- submission ----------------------------------------------------------

    async def submit(plan: RuntimePlan, opts: SubmitOptions, extra_labels: dict[str, str] | None = None) -> str:
        labels = {**(extra_labels or {}), **opts.labels}
        request = runtime_pb2.SubmitPlanRequest(
            plan_id=opts.plan_id or str(uuid.uuid4()),
            tasks=[
                runtime_pb2.PlanTask(
                    task_id=t.id,
                    service=t.service,
                    operation=t.operation,
                    arguments=_struct(t.arguments),
                    depends_on=t.depends_on,
                    timeout_ms=t.timeout_ms,
                    retry_limit=t.retry_limit,
                    object_key=t.object_key,
                )
                for t in plan.tasks
            ],
            options=runtime_pb2.PlanOptions(
                max_concurrency=opts.max_concurrency, fail_fast=opts.fail_fast, labels=labels
            ),
        )
        resp = await state.stub.SubmitPlan(request, timeout=15, wait_for_ready=True)
        return resp.plan_id

    def accepted(body: dict[str, Any]) -> JSONResponse:
        headers = {"Location": f"{app.root_path}/v1/plans/{body['plan_id']}"} if body.get("plan_id") else {}
        return JSONResponse(body, status_code=202 if body.get("plan_id") else 200, headers=headers)

    @app.post("/v1/requests", dependencies=auth, status_code=202)
    async def submit_request(body: NaturalLanguageRequest) -> JSONResponse:
        from .planning import PlanningError, plan_request

        try:
            llm = state.llm()
        except Exception as e:  # noqa: BLE001 - configuration problem, not a client error
            raise HTTPException(503, f"planner not configured: {e}") from e
        catalog = await state.catalog() if body.use_catalog else None
        meter = Meter()
        try:
            result = await asyncio.to_thread(
                plan_request, body.request, metered(llm, meter), max_repairs=body.max_repairs, catalog=catalog
            )
        except PlanningError as e:
            return JSONResponse(
                {
                    "error": {"code": "PLANNING_FAILED", "message": str(e)},
                    "attempts": e.context.attempts,
                    "failures": _failures_json(e.context.failures),
                },
                status_code=422,
            )
        finally:
            if rows := meter.rows():
                await record_usage(state.stub, usage_plan(rows, "api"))
        rules = None if body.dry_run else catalog or await state.catalog()
        asks = [f"{t.service}.{t.operation}" for t in result.plan.tasks
                if rules and (op := rules.operation(t.service, t.operation)) and op.effects == "command"]
        if asks:  # nobody has seen what the model wants to run
            raise HTTPException(409, f"{', '.join(asks)} needs the user's approval: ask through /v1/chat")
        out: dict[str, Any] = {
            "plan_id": None,
            "attempts": result.context.attempts,
            "graph": result.graph.model_dump(mode="json"),
            "plan": result.plan.model_dump(mode="json"),
        }
        if not body.dry_run:
            out["plan_id"] = await submit(result.plan, body, {"request": body.request[:200]})
        return accepted(out)

    @app.post("/v1/plans", dependencies=auth, status_code=202)
    async def submit_plan(body: PlanSubmission) -> JSONResponse:
        catalog = await state.catalog() if body.validate_against_catalog else None
        if body.graph is not None:
            result = validate_execution_graph(body.graph, catalog)
            if result.failures:
                return JSONResponse(
                    {"error": {"code": "INVALID_GRAPH", "message": "graph failed validation"},
                     "failures": _failures_json(result.failures)},
                    status_code=422,
                )
            try:
                plan = compile_execution_graph(body.graph)
            except PlanCompileError as e:
                return JSONResponse({"error": {"code": "COMPILE_FAILED", "message": str(e)}}, status_code=422)
        else:
            plan = body.plan
            failures = catalog.validate_nodes(plan.tasks) if catalog is not None else []
            if failures:
                return JSONResponse(
                    {"error": {"code": "INVALID_PLAN", "message": "plan failed catalog validation"},
                     "failures": _failures_json(failures)},
                    status_code=422,
                )
        plan_id = await submit(plan, body)
        return accepted({"plan_id": plan_id, "plan": plan.model_dump(mode="json")})

    # -- observation ---------------------------------------------------------

    @app.get("/v1/plans", dependencies=auth)
    async def list_plans(
        limit: int = Query(20, ge=1, le=500), active: bool = False,
        background: bool = Query(True, description="Include Nano's own memory lookups and bookkeeping."),
    ) -> dict[str, Any]:
        scan = limit if background else min(limit * 4, 500)
        resp = await state.stub.ListPlans(runtime_pb2.ListPlansRequest(limit=scan, active_only=active), timeout=10)
        plans = [plan_json(p) for p in resp.plans
                 if background or p.labels.get("source") not in activity.BACKGROUND]
        return {"plans": plans[:limit]}

    @app.get("/v1/plans/{plan_id}", dependencies=auth)
    async def get_plan(plan_id: str) -> dict[str, Any]:
        return plan_json(await state.stub.GetPlan(runtime_pb2.GetPlanRequest(plan_id=plan_id), timeout=10))

    @app.get("/v1/plans/{plan_id}/tasks/{task_id}", dependencies=auth)
    async def get_task(plan_id: str, task_id: str) -> dict[str, Any]:
        resp = await state.stub.GetTask(runtime_pb2.GetTaskRequest(plan_id=plan_id, task_id=task_id), timeout=10)
        return task_json(resp.task)

    @app.get(
        "/v1/plans/{plan_id}/events",
        dependencies=auth,
        response_class=StreamingResponse,
        responses={200: {"content": {"text/event-stream": {}}}},
    )
    async def plan_events(
        request: Request,
        plan_id: str,
        after: int = Query(0, ge=0, description="Resume after this sequence number."),
        follow: bool = Query(True, description="Keep streaming live events; false = replay and close."),
        task_id: str | None = None,
    ) -> StreamingResponse:
        last_id = request.headers.get("last-event-id", "")
        cursor = max(after, int(last_id)) if last_id.isdigit() else after
        # Fail fast with a proper HTTP status if the plan does not exist.
        await state.stub.GetPlan(runtime_pb2.GetPlanRequest(plan_id=plan_id), timeout=10)
        return StreamingResponse(
            _sse(request, state, plan_id, cursor, follow, task_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # -- sub-agents, usage, schedules ----------------------------------------

    async def tool(service: str, plan: RuntimePlan) -> dict[str, Any]:
        """Run one small operation and return its output; tool errors become HTTP errors."""
        if service not in {s.service for s in await state.services()}:
            raise HTTPException(503, f"the {service} service is not deployed")
        task = task_json((await run_plan(state.stub, plan, {"source": "usage"}, 20)).tasks[0])
        if task["output"] is None:
            err = task["error"] or {"code": "UNAVAILABLE", "message": f"{service} did not answer"}
            raise HTTPException(_TOOL_HTTP.get(err["code"], 502), err["message"])
        return task["output"]

    def schedule(operation: str, **arguments: Any) -> RuntimePlan:
        return RuntimePlan(tasks=[RuntimeTask(id="schedule", service="schedule", operation=operation,
                                              arguments=arguments, timeout_ms=15_000)])

    @app.get("/v1/agents", dependencies=auth)
    async def list_agents(
        limit: int = Query(50, ge=1, le=200), scan: int = Query(400, ge=1, le=2000, description="Plans to look at.")
    ) -> dict[str, Any]:
        """Sub-agents, newest first, each with the steps it has taken so far."""
        resp = await state.stub.ListPlans(runtime_pb2.ListPlansRequest(limit=scan), timeout=20)
        found = await asyncio.to_thread(lambda: activity.agents([plan_json(p) for p in resp.plans]))
        return {"agents": found[:limit]}

    @app.get("/v1/activity", dependencies=auth)
    async def list_activity(limit: int = Query(40, ge=1, le=200)) -> dict[str, Any]:
        """Runs, newest first: chat turns, and sub-agents that no chat turn started."""
        resp = await state.stub.ListPlans(runtime_pb2.ListPlansRequest(limit=400), timeout=20)
        plans = await asyncio.to_thread(lambda: [plan_json(p) for p in resp.plans])
        try:
            turns = (await tool("memory", trace.list_plan(limit)))["runs"]
        except HTTPException as e:
            if e.status_code < 500:
                raise
            turns = []  # sub-agents can still be shown
        return {"runs": activity.runs(turns, plans, time.time())[:limit]}

    async def finished_plan(plan_id: str) -> dict[str, Any] | None:
        """A plan, asked for once when it is finished. None if the runtime no longer has it."""
        if plan_id in state.finished:
            return state.finished[plan_id]
        try:
            plan = await get_plan(plan_id)
        except grpc.aio.AioRpcError as e:
            if e.code() == grpc.StatusCode.NOT_FOUND:
                return None
            raise
        if plan["state"] not in ("PENDING", "RUNNING", "PAUSED"):
            while len(state.finished) >= 1000:
                state.finished.pop(next(iter(state.finished)))
            state.finished[plan_id] = plan
        return plan

    async def told(plan_id: str, task_id: str) -> list[Action]:
        """What a sub-agent recorded, from the events of its task."""
        texts = []
        stream = state.stub.StreamTaskEvents(runtime_pb2.StreamTaskEventsRequest(
            plan_id=plan_id, task_id=task_id, follow=False), timeout=20)
        async for ev in stream:
            if ev.WhichOneof("payload") == "tool_event" and ev.tool_event.WhichOneof("payload") == "progress" and (
                    ev.tool_event.progress.phase == trace.PHASE):
                texts.append(ev.tool_event.progress.message)
        return trace.read(texts)

    @app.get("/v1/activity/{run_id}", dependencies=auth)
    async def get_activity(run_id: str) -> dict[str, Any]:
        """Every action of a run, the orchestrator's and its sub-agents', and the plans they started."""
        actions: list[Action] = []
        plans: dict[str, dict[str, Any]] = {}
        run = None
        if run_id.startswith("chat-"):
            found = await tool("memory", trace.get_plan(run_id))
            actions = trace.read(found.pop("actions"))
            run = found
            todo = [a.plan_id for a in actions if a.plan_id]
        else:
            todo = [run_id]
        while todo:
            fetched = await asyncio.gather(*(finished_plan(p) for p in dict.fromkeys(todo) if p not in plans))
            todo = []
            for plan in filter(None, fetched):
                plans[plan["plan_id"]] = plan
                for task_id in activity.agent_tasks(plan):
                    theirs = await told(plan["plan_id"], task_id)
                    actions += theirs
                    todo += [a.plan_id for a in theirs if a.plan_id]
        if run is None and run_id not in plans:
            raise HTTPException(404, f"no run {run_id!r}")
        listed = activity.runs([run] if run else [], list(plans.values()) if run else [plans[run_id]], time.time())
        if not listed:
            raise HTTPException(404, f"plan {run_id!r} has no sub-agent")
        shown = activity.ordered(actions)
        return {"run": listed[0] | {"actions": len(shown), "refused": sum(a["status"] == "refused" for a in shown)},
                "actions": shown,
                "plans": {k: activity.plan_view(p) for k, p in plans.items()}}

    @app.get("/v1/usage", dependencies=auth)
    async def usage(days: int = Query(30, ge=1, le=366)) -> dict[str, Any]:
        """Model calls and tokens of the last ``days`` days."""
        return await tool("memory", report_plan(days))

    @app.get("/v1/schedules", dependencies=auth)
    async def list_schedules(runs: int = Query(5, ge=0, le=30)) -> dict[str, Any]:
        return await tool("schedule", schedule("list", runs=runs))

    @app.post("/v1/schedules", dependencies=auth, status_code=201)
    async def create_schedule(body: ScheduleRequest) -> dict[str, Any]:
        return await tool("schedule", schedule("create", **body.model_dump(exclude_none=True)))

    @app.delete("/v1/schedules/{name}", dependencies=auth)
    async def delete_schedule(name: str) -> dict[str, Any]:
        return await tool("schedule", schedule("delete", name=name))

    @app.post("/v1/schedules/{name}/{command}", dependencies=auth)
    async def control_schedule(name: str, command: Literal["pause", "resume", "run"]) -> dict[str, Any]:
        return await tool("schedule", schedule(command, name=name))

    # -- control -------------------------------------------------------------

    @app.post("/v1/plans/{plan_id}/cancel", dependencies=auth)
    async def cancel_plan(plan_id: str, body: Reason | None = None) -> dict[str, Any]:
        resp = await state.stub.CancelPlan(
            runtime_pb2.CancelPlanRequest(plan_id=plan_id, reason=(body.reason if body else "")), timeout=10
        )
        return {"plan_id": plan_id, "accepted": resp.accepted}

    @app.post("/v1/plans/{plan_id}/tasks/{task_id}/{command}", dependencies=auth)
    async def control_task(
        plan_id: str, task_id: str, command: Literal["pause", "resume", "cancel"], body: Reason | None = None
    ) -> dict[str, Any]:
        cmd = {
            "cancel": service_pb2.CONTROL_COMMAND_CANCEL,
            "pause": service_pb2.CONTROL_COMMAND_PAUSE,
            "resume": service_pb2.CONTROL_COMMAND_RESUME,
        }[command]
        resp = await state.stub.ControlTask(
            runtime_pb2.ControlTaskRequest(
                plan_id=plan_id, task_id=task_id, command=cmd,
                command_id=str(uuid.uuid4()), reason=(body.reason if body else ""),
            ),
            timeout=10,
        )
        return {
            "plan_id": plan_id,
            "task_id": task_id,
            "command": command,
            "accepted": resp.accepted,
            "state": task_state_name(resp.state),
            "message": resp.message,
        }

    # -- chat ----------------------------------------------------------------

    def chat_llm() -> LLMClient:
        try:
            return state.llm()
        except Exception as e:  # noqa: BLE001 - configuration problem, not a client error
            raise HTTPException(503, f"planner not configured: {e}") from e

    def chat_turn(messages: list[dict[str, str]], opts: ChatOptions) -> AsyncIterator[ChatEvent]:
        if not messages or messages[-1]["role"] != "user":
            raise HTTPException(422, "the last message must have role 'user'")
        return run_chat(
            messages, stub=state.stub, llm=chat_llm(), catalog=state.catalog, options=opts, event_json=event_json
        )

    @app.post("/v1/chat", dependencies=auth)
    async def chat(body: ChatRequest) -> Any:
        """One chat turn: plan → run tools → reply. Send the full history each time."""
        messages = body.normalized()
        opts = ChatOptions(use_catalog=body.use_catalog, max_repairs=body.max_repairs,
                           timeout_s=body.timeout_s, labels=body.labels)
        events = chat_turn(messages, opts)
        if body.stream:
            async def sse() -> AsyncIterator[bytes]:
                try:
                    async for ev in events:
                        data = json.dumps(ev.data, ensure_ascii=False, separators=(",", ":"))
                        yield f"event: {ev.type}\ndata: {data}\n\n".encode()
                except Exception as e:  # noqa: BLE001 - report instead of cutting the stream
                    log.exception("chat turn failed")
                    yield f"event: error\ndata: {json.dumps(_turn_error(e))}\n\n".encode()

            return StreamingResponse(_kept_alive(sse()), media_type="text/event-stream",
                                     headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        reply: dict[str, Any] = {}
        errors: list[dict[str, Any]] = []
        async for ev in events:
            if ev.type == "message":
                reply["message"] = ev.data
            elif ev.type == "error":
                errors.append(ev.data)
            elif ev.type == "done":
                reply.update({k: v for k, v in ev.data.items() if k != "error"})
        reply["errors"] = errors
        return reply

    @app.get("/v1/models", dependencies=auth)
    async def list_models() -> dict[str, Any]:
        """OpenAI-compatible model list: Nano is exposed as one model, ``nano``."""
        return {"object": "list", "data": [{"id": "nano", "object": "model", "created": 0, "owned_by": "nano"}]}

    @app.post("/v1/chat/completions", dependencies=auth)
    async def chat_completions(body: OpenAIChatRequest) -> Any:
        """OpenAI-compatible chat: works with OpenAI SDKs and chat UIs.

        Point a client at ``base_url = http://<host>:8080/v1`` with
        ``api_key = NANO_API_TOKEN`` (any string when auth is off) and
        ``model = "nano"``. Sampling parameters are accepted and ignored.
        """
        messages = normalize_messages(body.messages)
        nano = body.nano or {}
        opts = ChatOptions(timeout_s=float(nano.get("timeout_s", 300)),
                           use_catalog=bool(nano.get("use_catalog", True)))
        events = chat_turn(messages, opts)
        completion_id = f"chatcmpl-{uuid.uuid4().hex}"
        created = int(time.time())
        model = body.model or "nano"

        if body.stream:
            def chunk(delta: dict[str, Any], finish: str | None = None, extra: dict | None = None) -> bytes:
                obj = {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model,
                       "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                if extra:
                    obj["nano"] = extra
                return f"data: {json.dumps(obj, ensure_ascii=False, separators=(',', ':'))}\n\n".encode()

            async def sse() -> AsyncIterator[bytes]:
                yield chunk({"role": "assistant", "content": ""})
                try:
                    async for ev in events:
                        if ev.type == "delta":
                            yield chunk({"content": ev.data["content"]})
                        elif ev.type == "done":
                            yield chunk({}, "stop", ev.data)
                except Exception as e:  # noqa: BLE001 - OpenAI streams carry errors as a data object
                    log.exception("chat turn failed")
                    yield f"data: {json.dumps({'error': _turn_error(e)})}\n\n".encode()
                yield b"data: [DONE]\n\n"

            return StreamingResponse(_kept_alive(sse()), media_type="text/event-stream",
                                     headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

        content, done = "", {}
        async for ev in events:
            if ev.type == "message":
                content = ev.data["content"]
            elif ev.type == "done":
                done = ev.data
        used = done.get("usage") or {}
        return {
            "id": completion_id, "object": "chat.completion", "created": created, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": used.get("input_tokens", 0), "completion_tokens": used.get("output_tokens", 0),
                      "total_tokens": used.get("input_tokens", 0) + used.get("output_tokens", 0)},
            "nano": done,
        }

    return app


async def _kept_alive(stream: AsyncIterator[bytes], every_s: float = 15.0) -> AsyncIterator[bytes]:
    """``stream`` with a comment whenever it is silent, so that proxies do not cut a long step."""
    pending: asyncio.Future[bytes] | None = None
    try:
        while True:
            pending = pending or asyncio.ensure_future(anext(stream))
            done, _ = await asyncio.wait({pending}, timeout=every_s)
            if not done:
                yield b": keep-alive\n\n"
                continue
            try:
                chunk = pending.result()
            except StopAsyncIteration:
                return
            finally:
                pending = None
            yield chunk
    finally:
        if pending is not None:  # the client went away
            pending.cancel()
            await asyncio.wait({pending})
        await stream.aclose()


async def _sse(
    request: Request, state: _State, plan_id: str, cursor: int, follow: bool, task_id: str | None
) -> AsyncIterator[bytes]:
    """Runtime event stream as SSE; re-attaches to the runtime on drops.

    A reader task pumps the gRPC stream into a queue so that keep-alive
    comments can be sent without cancelling the in-flight read.
    """
    yield b"retry: 2000\n\n"
    done = object()
    while True:
        if task_id:
            call = state.stub.StreamTaskEvents(
                runtime_pb2.StreamTaskEventsRequest(
                    plan_id=plan_id, task_id=task_id, after_sequence=cursor, follow=follow
                )
            )
        else:
            call = state.stub.StreamPlanEvents(
                runtime_pb2.StreamPlanEventsRequest(plan_id=plan_id, after_sequence=cursor, follow=follow)
            )
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=1024)

        async def pump(call=call, queue=queue) -> None:
            try:
                async for ev in call:
                    await queue.put(ev)
                await queue.put(done)
            except grpc.aio.AioRpcError as e:
                await queue.put(e)

        reader = asyncio.create_task(pump())
        retry = False
        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_SECONDS)
                except TimeoutError:
                    if await request.is_disconnected():
                        return
                    yield b": keep-alive\n\n"
                    continue
                if item is done:
                    yield b"event: end\ndata: {}\n\n"
                    return
                if isinstance(item, grpc.aio.AioRpcError):
                    if item.code() in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.INTERNAL):
                        retry = True
                        break
                    err = {"code": item.code().name, "message": item.details()}
                    yield f"event: error\ndata: {json.dumps(err)}\n\n".encode()
                    return
                body = event_json(item)
                lines = []
                if item.sequence:  # live-only events (heartbeats/progress) carry no cursor
                    cursor = max(cursor, item.sequence)
                    lines.append(f"id: {item.sequence}")
                lines.append(f"event: {body['type']}")
                lines.append("data: " + json.dumps(body, ensure_ascii=False, separators=(",", ":")))
                yield ("\n".join(lines) + "\n\n").encode()
        finally:
            call.cancel()
            reader.cancel()
        if retry:
            if await request.is_disconnected():
                return
            await asyncio.sleep(0.5)


def main(argv: list[str] | None = None) -> int:
    import argparse

    import uvicorn

    load_dotenv()  # before the defaults below read the environment
    parser = argparse.ArgumentParser(prog="nano-api", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--listen", default=os.environ.get("NANO_API_ADDR", "127.0.0.1:8080"))
    parser.add_argument("--runtime", default=os.environ.get("NANO_RUNTIME_ADDR", "127.0.0.1:50050"))
    parser.add_argument("--log-level", default=os.environ.get("NANO_LOG_LEVEL", "info").lower())
    args = parser.parse_args(argv)
    host, _, port = args.listen.rpartition(":")
    token = os.environ.get("NANO_API_TOKEN")
    if insecure_bind(host, token):
        if os.environ.get("NANO_API_ALLOW_INSECURE") != "1":
            parser.exit(2, f"nano-api: refusing to listen on {host} without NANO_API_TOKEN "
                           "(anyone on the network could drive your tools). Set a token "
                           "(`nanoctl server setup` makes one) or NANO_API_ALLOW_INSECURE=1.\n")
        log.warning("NANO_API_TOKEN is unset and nano-api listens on %s: the API is unauthenticated", host)
    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(
        create_app(args.runtime),
        host=host.strip("[]") or "0.0.0.0",
        port=int(port),
        log_level=args.log_level,
        proxy_headers=True,
        access_log=os.environ.get("NANO_API_ACCESS_LOG", "0") == "1",
        timeout_graceful_shutdown=10,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
