"""Durable ToolService daemon runtime.

A daemon is a set of decorated async handlers::

    daemon = ToolDaemon("filesystem", version="0.2.0")

    @daemon.operation("read", input_schema={...})
    async def read(ctx: TaskContext, args: dict) -> dict:
        ...

    if __name__ == "__main__":
        daemon.main()

Durable-object semantics implemented here:

* **Idempotent executions.** ``(task_id, attempt)`` identifies one execution.
  A repeated ``ExecuteStream`` for the same pair re-attaches (replaying
  events after ``after_sequence``) rather than running the work twice.
* **Disconnects never cancel work.** Streams are just subscribers; only
  ``Control(CANCEL)`` cancels.
* **Journal.** Executions and their durable events are written to SQLite,
  so results survive daemon restarts. On start-up, executions interrupted
  by a crash are resumed (``resumable=True`` operations) or failed as
  ``UNAVAILABLE`` (retryable) so the scheduler can retry them.
* **Per-object serialization.** ``exclusive=True`` operations run one at a
  time per object key (e.g. one print job per printer).
* **Object storage.** ``ctx.storage`` is key/value storage scoped to the
  task's object key and persisted in the journal.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import logging
import os
import signal
import socket
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import grpc
from google.protobuf import json_format, struct_pb2, timestamp_pb2

from nano.common.v1 import common_pb2
from nano.service.v1 import service_pb2, service_pb2_grpc
from nano_rpc import ServerAuth, aio_channel

from . import errors
from .journal import ExecutionRow, Journal, ObjectStorage

log = logging.getLogger("nano_daemon")

TS = common_pb2
TERMINAL = {TS.TASK_STATE_SUCCEEDED, TS.TASK_STATE_FAILED, TS.TASK_STATE_CANCELLED}
ACTIVE = {TS.TASK_STATE_ACCEPTED, TS.TASK_STATE_RUNNING, TS.TASK_STATE_PAUSED}

Handler = Callable[["TaskContext", dict[str, Any]], Awaitable[Any]]
Hook = Callable[["TaskContext"], Awaitable[None]]


# ---------------------------------------------------------------------------
# Results and operations
# ---------------------------------------------------------------------------


@dataclass
class Result:
    """Return this from a handler to attach artifacts to the output."""

    value: dict[str, Any] = field(default_factory=dict)
    artifacts: list[common_pb2.ArtifactRef] = field(default_factory=list)


@dataclass
class Operation:
    name: str
    handler: Handler
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)
    output_schema: dict[str, Any] = field(default_factory=dict)
    long_running: bool = False
    produces_artifacts: bool = False
    object_key_argument: str = ""
    exclusive: bool = False
    resumable: bool = False
    pausable: bool = False
    on_pause: Hook | None = None
    on_resume: Hook | None = None
    on_cancel: Hook | None = None

    def descriptor(self) -> service_pb2.OperationDescriptor:
        return service_pb2.OperationDescriptor(
            name=self.name,
            description=self.description,
            input_schema_json=json.dumps(self.input_schema, sort_keys=True),
            output_schema_json=json.dumps(self.output_schema, sort_keys=True),
            long_running=self.long_running,
            produces_artifacts=self.produces_artifacts,
            object_key_argument=self.object_key_argument,
            exclusive=self.exclusive,
            resumable=self.resumable,
        )


_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list,),
}


def validate_arguments(schema: dict[str, Any], args: dict[str, Any]) -> None:
    """Small, dependency-free check of required keys and top-level types."""
    missing = [k for k in schema.get("required", []) if k not in args]
    if missing:
        raise errors.InvalidInput(f"missing required arguments: {missing}")
    props = schema.get("properties", {})
    for name, value in args.items():
        spec = props.get(name)
        if not isinstance(spec, dict) or value is None:
            continue
        types = spec.get("type")
        if isinstance(types, str):
            types = [types]
        if not types:
            continue
        allowed: tuple[type, ...] = ()
        for t in types:
            allowed += _JSON_TYPES.get(t, (object,))
        if isinstance(value, bool) and "boolean" not in types:
            raise errors.InvalidInput(f"argument {name!r} must be {types}, got boolean")
        if not isinstance(value, allowed):
            raise errors.InvalidInput(
                f"argument {name!r} must be {types}, got {type(value).__name__}"
            )
        if "enum" in spec and value not in spec["enum"]:
            raise errors.InvalidInput(f"argument {name!r} must be one of {spec['enum']}")
    if schema.get("additionalProperties") is False:
        extra = set(args) - set(props)
        if extra:
            raise errors.InvalidInput(f"unknown arguments: {sorted(extra)}")


# ---------------------------------------------------------------------------
# Executions
# ---------------------------------------------------------------------------


def _now() -> timestamp_pb2.Timestamp:
    ts = timestamp_pb2.Timestamp()
    ts.GetCurrentTime()
    return ts


def to_struct(value: dict[str, Any]) -> struct_pb2.Struct:
    s = struct_pb2.Struct()
    s.update(json.loads(json.dumps(value, default=str)))
    return s


def from_struct(s: struct_pb2.Struct | None) -> dict[str, Any]:
    if s is None:
        return {}
    data = json_format.MessageToDict(s)
    return _ints(data)


def _ints(v: Any) -> Any:
    # protobuf Struct stores numbers as doubles; restore integral values.
    if isinstance(v, float) and v.is_integer() and abs(v) < 9e15:
        return int(v)
    if isinstance(v, dict):
        return {k: _ints(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_ints(x) for x in v]
    return v


class Execution:
    def __init__(
        self,
        daemon: ToolDaemon,
        row: ExecutionRow,
        operation: Operation | None,
    ) -> None:
        self.daemon = daemon
        self.row = row
        self.operation = operation
        self.events: list[service_pb2.ExecutionEvent] = []
        self.sequence = 0
        self.state = row.state
        self.subscribers: set[asyncio.Queue] = set()
        self.done = asyncio.Event()
        self.task: asyncio.Task | None = None
        self.cancel_requested = False
        self.not_paused = asyncio.Event()
        self.not_paused.set()
        self.output: dict[str, Any] | None = None
        self.artifacts: list[common_pb2.ArtifactRef] = []
        self.error: common_pb2.ErrorStatus | None = None
        self.context: TaskContext | None = None
        self.started_at = time.monotonic()

    @property
    def key(self) -> tuple[str, int]:
        return (self.row.task_id, self.row.attempt)

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL

    # -- event publication -------------------------------------------------

    def publish(self, durable: bool = True, **payload: Any) -> service_pb2.ExecutionEvent:
        if durable:
            self.sequence += 1
        event = service_pb2.ExecutionEvent(
            event_id=uuid.uuid4().hex,
            task_id=self.row.task_id,
            sequence=self.sequence if durable else 0,
            timestamp=_now(),
            **payload,
        )
        if durable:
            self.events.append(event)
            self.daemon.journal.append_event(self.row.task_id, self.row.attempt, event)
        for q in list(self.subscribers):
            q.put_nowait(event)
        return event

    def set_state(self, state: int, message: str = "", phase: str = "") -> None:
        self.state = state
        self.daemon.journal.set_state(self.row.task_id, self.row.attempt, state)
        self.publish(
            status=service_pb2.StatusEvent(
                state=state, attempt=self.row.attempt, phase=phase, message=message
            )
        )
        if state in TERMINAL:
            self.done.set()
            for q in list(self.subscribers):
                q.put_nowait(None)

    def restore(self, events: list[service_pb2.ExecutionEvent]) -> None:
        """Rebuild in-memory state from journaled events."""
        self.events = events
        self.sequence = max((e.sequence for e in events), default=0)
        for e in events:
            kind = e.WhichOneof("payload")
            if kind == "output":
                self.output = from_struct(e.output.value)
                self.artifacts = list(e.output.artifacts)
            elif kind == "error":
                self.error = e.error.error
        if self.terminal:
            self.done.set()

    # -- subscription ------------------------------------------------------

    async def subscribe(self, after: int):
        queue: asyncio.Queue = asyncio.Queue()
        backlog = [e for e in self.events if e.sequence > after]
        finished = self.terminal
        if not finished:
            self.subscribers.add(queue)
        try:
            last = after
            for e in backlog:
                last = max(last, e.sequence)
                yield e
            if finished:
                return
            while True:
                e = await queue.get()
                if e is None:
                    return
                if e.sequence and e.sequence <= last:
                    continue
                last = max(last, e.sequence)
                yield e
        finally:
            self.subscribers.discard(queue)


class TaskContext:
    """Handed to every handler."""

    def __init__(self, daemon: ToolDaemon, execution: Execution, resumed: bool) -> None:
        self._daemon = daemon
        self._execution = execution
        self.task_id = execution.row.task_id
        self.attempt = execution.row.attempt
        self.object_key = execution.row.object_key
        self.operation = execution.row.operation
        self.resumed = resumed
        self.storage = ObjectStorage(daemon.journal, execution.row.object_key)

    @property
    def cancelled(self) -> bool:
        return self._execution.cancel_requested

    @property
    def paused(self) -> bool:
        return not self._execution.not_paused.is_set()

    @property
    def config(self) -> dict[str, Any]:
        return self._daemon.config

    @property
    def artifact_dir(self) -> Path:
        safe = hashlib.sha256(self.task_id.encode()).hexdigest()[:16]
        path = self._daemon.state_dir / "artifacts" / f"{safe}-{self.attempt}"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def progress(self, fraction: float, message: str = "", phase: str = "") -> None:
        self._execution.publish(
            progress=service_pb2.ProgressEvent(
                progress=max(0.0, min(1.0, float(fraction))), phase=phase, message=message
            )
        )

    async def checkpoint(self) -> None:
        """Cooperative pause/cancel point for long-running handlers."""
        if self._execution.cancel_requested:
            raise asyncio.CancelledError()
        await self._execution.not_paused.wait()
        if self._execution.cancel_requested:
            raise asyncio.CancelledError()

    async def artifact(
        self, path: str | Path, mime_type: str = "application/octet-stream"
    ) -> common_pb2.ArtifactRef:
        path = Path(path)

        def digest() -> tuple[str, int]:
            h = hashlib.sha256()
            size = 0
            with path.open("rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
                    size += len(chunk)
            return h.hexdigest(), size

        sha, size = await asyncio.to_thread(digest)
        return common_pb2.ArtifactRef(
            artifact_id=f"{self._daemon.service}:{sha[:16]}",
            uri=path.resolve().as_uri(),
            mime_type=mime_type,
            size_bytes=size,
            sha256=sha,
        )


# ---------------------------------------------------------------------------
# Daemon
# ---------------------------------------------------------------------------


class ToolDaemon(service_pb2_grpc.ToolServiceServicer):
    def __init__(
        self,
        service: str,
        version: str = "0.1.0",
        *,
        state_dir: str | Path | None = None,
        heartbeat_interval: float | None = None,
        config: dict[str, Any] | None = None,
        retain_seconds: float = 7 * 24 * 3600,
        cache_size: int = 2048,
    ) -> None:
        self.service = service
        self.version = version
        self.operations: dict[str, Operation] = {}
        self.config: dict[str, Any] = config or {}
        self.instance_id = os.environ.get("HOSTNAME") or f"{socket.gethostname()}-{uuid.uuid4().hex[:6]}"
        self._state_dir = Path(
            state_dir or os.environ.get("NANO_DAEMON_STATE_DIR") or Path(".nano-state") / service
        )
        self.heartbeat_interval = float(
            heartbeat_interval
            if heartbeat_interval is not None
            else os.environ.get("NANO_HEARTBEAT_INTERVAL", "5")
        )
        self.retain_seconds = retain_seconds
        self.cache_size = cache_size
        self._journal: Journal | None = None
        self.executions: OrderedDict[tuple[str, int], Execution] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}
        self._server: grpc.aio.Server | None = None
        self._background: set[asyncio.Task] = set()
        self.port: int | None = None

    # -- registration ------------------------------------------------------

    def operation(
        self,
        name: str,
        *,
        description: str = "",
        input_schema: dict[str, Any] | None = None,
        output_schema: dict[str, Any] | None = None,
        long_running: bool = False,
        produces_artifacts: bool = False,
        object_key_argument: str = "",
        exclusive: bool = False,
        resumable: bool = False,
        pausable: bool = False,
    ) -> Callable[[Handler], Handler]:
        def decorator(fn: Handler) -> Handler:
            if not inspect.iscoroutinefunction(fn):
                raise TypeError(f"operation {name!r} handler must be async")
            self.operations[name] = Operation(
                name=name,
                handler=fn,
                description=description or (inspect.getdoc(fn) or "").split("\n")[0],
                input_schema=input_schema or {},
                output_schema=output_schema or {},
                long_running=long_running,
                produces_artifacts=produces_artifacts,
                object_key_argument=object_key_argument,
                exclusive=exclusive,
                resumable=resumable,
                pausable=pausable,
            )
            return fn

        return decorator

    def hooks(
        self,
        name: str,
        *,
        on_pause: Hook | None = None,
        on_resume: Hook | None = None,
        on_cancel: Hook | None = None,
    ) -> None:
        op = self.operations[name]
        op.on_pause = on_pause or op.on_pause
        op.on_resume = on_resume or op.on_resume
        op.on_cancel = on_cancel or op.on_cancel
        if on_pause or on_resume:
            op.pausable = True

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    @property
    def journal(self) -> Journal:
        if self._journal is None:
            self._journal = Journal(self._state_dir / "journal.sqlite3")
        return self._journal

    def describe(self) -> service_pb2.DescribeResponse:
        ops = sorted(self.operations.values(), key=lambda o: o.name)
        return service_pb2.DescribeResponse(
            service=self.service,
            version=self.version,
            instance_id=self.instance_id,
            operations=[o.descriptor() for o in ops],
            supports_streaming=True,
            supports_cancel=True,
            supports_pause=any(o.pausable for o in ops),
            supports_resume=any(o.pausable for o in ops),
            emits_heartbeats=self.heartbeat_interval > 0,
            durable=True,
        )

    # -- execution management ---------------------------------------------

    def _cache(self, ex: Execution) -> None:
        self.executions[ex.key] = ex
        self.executions.move_to_end(ex.key)
        while len(self.executions) > self.cache_size:
            oldest_key, oldest = next(iter(self.executions.items()))
            if not oldest.terminal:
                break  # never evict live work
            self.executions.pop(oldest_key)

    def _lock(self, object_key: str) -> asyncio.Lock:
        lock = self._locks.get(object_key)
        if lock is None:
            lock = self._locks[object_key] = asyncio.Lock()
        return lock

    def _get_or_start(self, request: service_pb2.ExecuteRequest) -> Execution:
        attempt = request.attempt or 1
        key = (request.task_id, attempt)
        ex = self.executions.get(key)
        if ex is not None:
            return ex

        row = self.journal.get_execution(*key)
        if row is not None:
            # Known execution not in memory: terminal history (or an
            # interrupted execution being recovered right now).
            ex = Execution(self, row, self.operations.get(row.operation))
            ex.restore(self.journal.load_events(*key))
            self._cache(ex)
            return ex

        op = self.operations.get(request.operation)
        args = from_struct(request.arguments) if request.HasField("arguments") else {}
        object_key = request.object_key
        if not object_key and op and op.object_key_argument:
            v = args.get(op.object_key_argument)
            object_key = "" if v is None else str(v)

        now = time.time()
        row = ExecutionRow(
            task_id=request.task_id,
            attempt=attempt,
            service=request.service or self.service,
            operation=request.operation,
            object_key=object_key,
            arguments=args,
            timeout_ms=request.timeout_ms,
            state=TS.TASK_STATE_ACCEPTED,
            created=now,
            updated=now,
        )
        self.journal.insert_execution(row)
        ex = Execution(self, row, op)
        self._cache(ex)
        self._spawn(ex, resumed=False)
        return ex

    def _spawn(self, ex: Execution, resumed: bool) -> None:
        ex.task = asyncio.create_task(self._run(ex, resumed), name=f"exec:{ex.row.task_id}")
        ex.task.add_done_callback(lambda _t: self._finalize_cancelled(ex))

    def _finalize_cancelled(self, ex: Execution) -> None:
        """Guarantee a terminal state for cancelled executions.

        A task cancelled before its first step never enters ``_run``'s
        ``try`` block, so the CANCELLED status would otherwise never be
        published and attached streams would wait forever.
        """
        if ex.terminal or not ex.cancel_requested:
            return  # finished normally, or interrupted by shutdown (journal stays ACTIVE)
        ex.error = common_pb2.ErrorStatus(
            code="CANCELLED", message="cancelled by control request",
            failure_class=common_pb2.FAILURE_CLASS_CANCELLED,
        )
        ex.publish(error=service_pb2.ErrorEvent(error=ex.error))
        ex.set_state(TS.TASK_STATE_CANCELLED, "cancelled")

    async def _run(self, ex: Execution, resumed: bool) -> None:
        op = ex.operation
        ex.set_state(TS.TASK_STATE_ACCEPTED, "resumed after restart" if resumed else "accepted")

        if op is None:
            self._fail(ex, errors.InvalidInput(
                f"service {self.service!r} has no operation {ex.row.operation!r}; "
                f"available: {sorted(self.operations)}",
                code="UNKNOWN_OPERATION",
            ))
            return

        try:
            validate_arguments(op.input_schema, ex.row.arguments)
        except errors.ToolError as e:
            self._fail(ex, e)
            return

        lock = self._lock(ex.row.object_key) if op.exclusive else contextlib.nullcontext()
        heartbeat: asyncio.Task | None = None
        try:
            async with lock:
                if ex.cancel_requested:
                    raise asyncio.CancelledError()
                ex.set_state(TS.TASK_STATE_RUNNING, "running")
                if self.heartbeat_interval > 0:
                    heartbeat = asyncio.create_task(self._heartbeat(ex))
                ctx = ex.context = TaskContext(self, ex, resumed)
                coro = op.handler(ctx, dict(ex.row.arguments))
                timeout = ex.row.timeout_ms / 1000 if ex.row.timeout_ms else None
                if timeout is not None and resumed:
                    timeout = None  # original deadline is owned by the scheduler
                result = await asyncio.wait_for(coro, timeout) if timeout else await coro
            if isinstance(result, Result):
                value, artifacts = result.value, result.artifacts
            elif isinstance(result, dict):
                value, artifacts = result, []
            elif result is None:
                value, artifacts = {}, []
            else:
                value, artifacts = {"value": result}, []
            ex.output, ex.artifacts = value, list(artifacts)
            ex.publish(output=service_pb2.OutputEvent(value=to_struct(value), artifacts=artifacts))
            ex.set_state(TS.TASK_STATE_SUCCEEDED, "completed")
        except asyncio.CancelledError:
            if ex.cancel_requested:
                if op.on_cancel and ex.context:
                    with contextlib.suppress(Exception):
                        await op.on_cancel(ex.context)
                ex.error = common_pb2.ErrorStatus(
                    code="CANCELLED", message="cancelled by control request",
                    failure_class=common_pb2.FAILURE_CLASS_CANCELLED,
                )
                ex.publish(error=service_pb2.ErrorEvent(error=ex.error))
                ex.set_state(TS.TASK_STATE_CANCELLED, "cancelled")
            else:
                # Daemon shutdown: leave the journal ACTIVE so a restarted
                # daemon resumes or fails it explicitly.
                raise
        except TimeoutError:
            self._fail(ex, errors.Timeout(f"operation exceeded {ex.row.timeout_ms} ms"))
        except errors.ToolError as e:
            self._fail(ex, e)
        except Exception as e:  # noqa: BLE001 - surface any handler bug as a typed failure
            log.exception("operation %s failed", ex.row.operation)
            self._fail(ex, errors.Permanent(f"{type(e).__name__}: {e}", code="INTERNAL"))
        finally:
            if heartbeat:
                heartbeat.cancel()

    def _fail(self, ex: Execution, e: errors.ToolError) -> None:
        ex.error = e.to_status()
        ex.publish(error=service_pb2.ErrorEvent(error=ex.error))
        ex.set_state(TS.TASK_STATE_FAILED, e.message)

    async def _heartbeat(self, ex: Execution) -> None:
        while not ex.terminal:
            await asyncio.sleep(self.heartbeat_interval)
            if ex.terminal:
                return
            ex.publish(
                durable=False,
                heartbeat=service_pb2.HeartbeatEvent(
                    phase="paused" if not ex.not_paused.is_set() else "running",
                    message=f"{self.instance_id} alive",
                ),
            )

    def recover(self) -> tuple[int, int]:
        """Resume or fail executions interrupted by a previous shutdown."""
        resumed = failed = 0
        self.journal.prune(TERMINAL, self.retain_seconds)
        for row in self.journal.executions_in_states(ACTIVE):
            op = self.operations.get(row.operation)
            ex = Execution(self, row, op)
            ex.restore(self.journal.load_events(row.task_id, row.attempt))
            self._cache(ex)
            if op is not None and op.resumable:
                self._spawn(ex, resumed=True)
                resumed += 1
            else:
                self._fail(ex, errors.Unavailable(
                    "execution was interrupted by a daemon restart",
                    code="INTERRUPTED",
                ))
                failed += 1
        return resumed, failed

    # -- gRPC servicer ---------------------------------------------------------

    async def ExecuteStream(self, request, context):
        ex = self._get_or_start(request)
        async for event in ex.subscribe(request.after_sequence):
            yield event

    async def Execute(self, request, context):
        ex = self._get_or_start(request)
        await ex.done.wait()
        return service_pb2.ExecuteResponse(
            task_id=ex.row.task_id,
            status=common_pb2.TaskStatus(
                state=ex.state, attempt=ex.row.attempt, progress=1.0,
                message="", timestamp=_now(),
            ),
            output=to_struct(ex.output or {}),
            artifacts=ex.artifacts,
            error=ex.error,
        )

    async def Control(self, request, context):
        candidates = [ex for (tid, _), ex in self.executions.items() if tid == request.task_id]
        live = [ex for ex in candidates if not ex.terminal]
        ex = max(live or candidates, key=lambda e: e.row.attempt, default=None)

        def reply(accepted: bool, message: str) -> service_pb2.ControlResponse:
            return service_pb2.ControlResponse(
                task_id=request.task_id,
                command_id=request.command_id,
                accepted=accepted,
                state=ex.state if ex else TS.TASK_STATE_UNSPECIFIED,
                message=message,
            )

        if ex is None:
            return reply(False, "unknown task")
        if ex.terminal:
            return reply(False, "task is already terminal")

        cmd = request.command
        if cmd == service_pb2.CONTROL_COMMAND_CANCEL:
            ex.cancel_requested = True
            ex.not_paused.set()
            ex.publish(control=service_pb2.ControlEvent(
                command_id=request.command_id, command="cancel", accepted=True,
                message=request.reason,
            ))
            if ex.task:
                ex.task.cancel()
            return reply(True, "cancelling")

        op = ex.operation
        if op is None or not op.pausable:
            return reply(False, f"operation {ex.row.operation!r} does not support pause/resume")

        if cmd == service_pb2.CONTROL_COMMAND_PAUSE:
            if not ex.not_paused.is_set():
                return reply(True, "already paused")
            ex.not_paused.clear()
            if op.on_pause and ex.context:
                await op.on_pause(ex.context)
            ex.set_state(TS.TASK_STATE_PAUSED, request.reason or "paused")
            return reply(True, "paused")

        if cmd == service_pb2.CONTROL_COMMAND_RESUME:
            if ex.not_paused.is_set():
                return reply(True, "not paused")
            if op.on_resume and ex.context:
                await op.on_resume(ex.context)
            ex.set_state(TS.TASK_STATE_RUNNING, request.reason or "resumed")
            ex.not_paused.set()
            return reply(True, "resumed")

        return reply(False, "unknown command")

    async def Describe(self, request, context):
        return self.describe()

    # -- server lifecycle ----------------------------------------------------

    async def start(self, address: str = "127.0.0.1:0") -> int:
        resumed, failed = self.recover()
        if resumed or failed:
            log.info("recovered executions: %d resumed, %d failed", resumed, failed)

        self._server = grpc.aio.server(
            interceptors=[ServerAuth()],
            options=[
                ("grpc.keepalive_time_ms", 20_000),
                ("grpc.keepalive_permit_without_calls", 1),
                ("grpc.http2.min_ping_interval_without_data_ms", 10_000),
                ("grpc.max_receive_message_length", 64 << 20),
                ("grpc.max_send_message_length", 64 << 20),
            ]
        )
        service_pb2_grpc.add_ToolServiceServicer_to_server(self, self._server)
        with contextlib.suppress(ImportError):
            from grpc_health.v1 import health, health_pb2, health_pb2_grpc

            hs = health.aio.HealthServicer()
            health_pb2_grpc.add_HealthServicer_to_server(hs, self._server)
            await hs.set("", health_pb2.HealthCheckResponse.SERVING)
            await hs.set("nano.service.v1.ToolService", health_pb2.HealthCheckResponse.SERVING)
        self.port = self._server.add_insecure_port(address)
        await self._server.start()

        runtime = os.environ.get("NANO_RUNTIME_ADDR")
        if runtime:
            advertise = os.environ.get("NANO_ADVERTISE_ADDR") or f"http://{_host(address)}:{self.port}"
            t = asyncio.create_task(self._register_loop(runtime, advertise))
            self._background.add(t)
        return self.port

    async def _register_loop(self, runtime_addr: str, advertise: str) -> None:
        from nano.runtime.v1 import runtime_pb2, runtime_pb2_grpc

        target = runtime_addr.removeprefix("http://")
        while True:
            try:
                async with aio_channel(target) as ch:
                    stub = runtime_pb2_grpc.RuntimeServiceStub(ch)
                    await stub.RegisterService(
                        runtime_pb2.RegisterServiceRequest(
                            service=self.service, endpoints=[advertise], descriptor=self.describe()
                        ),
                        timeout=5,
                    )
                log.info("registered %s at %s with runtime %s", self.service, advertise, runtime_addr)
                await asyncio.sleep(30)  # re-register: survives runtime restarts
            except asyncio.CancelledError:
                return
            except Exception as e:  # noqa: BLE001
                log.debug("registration failed: %s", e)
                await asyncio.sleep(2)

    async def stop(self, grace: float = 2.0) -> None:
        for t in self._background:
            t.cancel()
        if self._server is not None:
            await self._server.stop(grace)
        live = [ex.task for ex in self.executions.values() if ex.task and not ex.task.done()]
        for t in live:
            t.cancel()
        for t in live:
            with contextlib.suppress(BaseException):
                await t
        if self._journal is not None:
            self._journal.close()
            self._journal = None

    async def serve(self, address: str | None = None) -> None:
        address = address or os.environ.get("NANO_DAEMON_ADDR", "127.0.0.1:50060")
        port = await self.start(address)
        print(f"nano {self.service} daemon listening on {_host(address)}:{port}", flush=True)
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop.add_signal_handler(sig, stop.set)
        try:
            await stop.wait()
        finally:
            await self.stop()

    def main(self) -> None:
        logging.basicConfig(
            level=os.environ.get("NANO_LOG_LEVEL", "INFO"),
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(self.serve())


def _host(address: str) -> str:
    host = address.rsplit(":", 1)[0]
    return "127.0.0.1" if host in {"0.0.0.0", "[::]", ""} else host
