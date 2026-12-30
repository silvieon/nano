"""Chat on top of plan → execute: one user message in, one assistant reply out.

A chat turn:

1. **plan**: the conversation so far is turned into an ExecutionGraph
   against the deployed tool catalog. A purely conversational message
   ("hi", "what did you just do?") may plan to *no* tools.
2. **execute**: the plan is submitted to the runtime and followed until it
   finishes (or the turn's timeout passes; the plan keeps running either way).
3. **reply**: the LLM writes the answer from the conversation plus the task
   results. If the configured LLM client cannot chat, a deterministic
   summary of the results is returned instead.

Conversation state is held by the caller, as in OpenAI-style chat APIs: every
request carries the full message history, so ``nano-api`` stays stateless.

:func:`run_chat` yields events, so the same turn can be returned as one JSON
body, streamed as native SSE, or streamed as OpenAI ``chat.completion.chunk``s.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field, replace
from typing import Any

import grpc

from nano.runtime.v1 import runtime_pb2, runtime_pb2_grpc

from . import approvals, contracts, layers, recipes, sourced
from . import steps as step_planning
from .catalog import ToolCatalog
from .llm import LLMClient
from .models import RuntimePlan, RuntimeTask
from .runtime_client import PLAN_TERMINAL, _struct, plan_state_name, task_state_name
from .trace import Tracer, add_plan, on_loop
from .usage import Meter, metered, usage_plan

MAX_HISTORY_MESSAGES = 16
MAX_HISTORY_CHARS = 12_000
MAX_OUTPUT_CHARS_PER_TASK = 8_000
MAX_RESULTS_CHARS = 30_000
MAX_ARGUMENT_CHARS = 1_500
ONE_STEP_FACTOR = 2  # steps of one call get further with a larger budget

REPLY_SYSTEM_PROMPT = (
    "You are Nano, an assistant that gets work done by running tools. "
    "A plan was executed for the user's latest message; its task results are "
    "given below as JSON. Answer the user's latest message directly and "
    "concisely. Base factual statements on the task results. If a task failed "
    "or was skipped, it did NOT happen: never describe it as done. Say what did "
    "not happen and why, in plain language. "
    "Mention files written, URLs used or other concrete outcomes when they "
    "matter. Do not invent results that are not in the data. Do not mention "
    "internal task IDs unless it helps."
)

CONVERSATIONAL_REPLY_PROMPT = (
    "You are Nano, an assistant that gets work done by running tools. "
    "No tools were needed for this message. Reply to the user's latest "
    "message directly and concisely."
)


@dataclass
class ChatOptions:
    use_catalog: bool = True
    max_repairs: int = 2
    timeout_s: float = 300.0
    max_steps: int = 6
    labels: dict[str, str] = field(default_factory=dict)
    max_concurrency: int = 0
    instructions: str = ""  # extra policy for the planner (sub-agents)
    # Asked before every step: what is so right now, and the only tools that make sense next (() for all).
    situation: Callable[[], Awaitable[tuple[str, tuple[str, ...]]]] | None = None
    meter: Meter = field(default_factory=Meter)  # share one between turns to keep a running total
    trace: Tracer | None = None  # a sub-agent's own; None = this is a turn of the orchestrator, recorded as such


@dataclass
class ChatEvent:
    """``type``: memory, confirmed, plan, task, confirm, delta, message, action, error, done."""

    type: str
    data: dict[str, Any]


# -- message handling ---------------------------------------------------------


def normalize_messages(raw: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Reduce OpenAI-style messages to ``{"role", "content": str}``.

    Content may be a string or a list of ``{"type": "text", "text": ...}``
    parts. Tool/function messages are dropped (Nano runs its own tools).
    """
    out: list[dict[str, str]] = []
    for m in raw:
        role = str(m.get("role", ""))
        if role not in ("system", "user", "assistant"):
            continue
        content = m.get("content", "")
        if isinstance(content, list):
            content = "".join(
                p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"
            )
        if not isinstance(content, str):
            content = str(content)
        out.append({"role": role, "content": content})
    return out


def _recent(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    recent = messages[-MAX_HISTORY_MESSAGES:]
    total = 0
    kept: list[dict[str, str]] = []
    for m in reversed(recent):
        total += len(m["content"])
        if total > MAX_HISTORY_CHARS and kept:
            break
        kept.append(m)
    return list(reversed(kept))


def build_planning_request(messages: list[dict[str, str]]) -> str:
    """Planner input for the latest user message, with prior turns as context."""
    *history, last = _recent([m for m in messages if m["role"] != "system"])
    parts = []
    if history:
        convo = "\n".join(f"{m['role']}: {m['content']}" for m in history)
        parts.append(f"CONVERSATION SO FAR\n\n{convo}\n")
    parts.append(f"CURRENT USER MESSAGE\n\n{last['content']}\n")
    parts.append(
        "Plan the tool work needed to fulfil the CURRENT USER MESSAGE, using the "
        "conversation only as context. If the message needs no tools at all "
        "(a greeting, thanks, a question about the conversation itself, or "
        "something you can answer without any tool), return an ExecutionGraph "
        'with an empty "nodes" list.'
    )
    return "\n".join(parts)


BULKY_KEYS = ("evidence", "headers", "body", "raw", "html")


def _shrink(value: Any, *, max_str: int, max_list: int, drop: tuple[str, ...] = ()) -> Any:
    if isinstance(value, str):
        return value if len(value) <= max_str else value[:max_str] + f"… [{len(value)} chars]"
    if isinstance(value, list):
        items = [_shrink(v, max_str=max_str, max_list=max_list, drop=drop) for v in value[:max_list]]
        if len(value) > max_list:
            items.append(f"… [{len(value) - max_list} more]")
        return items
    if isinstance(value, dict):
        return {k: _shrink(v, max_str=max_str, max_list=max_list, drop=drop)
                for k, v in value.items() if k not in drop}
    return value


def _clip(value: Any, limit: int) -> Any:
    """Fit a task output into ``limit`` characters while keeping it valid JSON.

    Long strings and lists are shortened and bulky diagnostic fields dropped
    first, so the planner still sees the structure (e.g. every device found).
    """
    def size(v: Any) -> int:
        return len(json.dumps(v, ensure_ascii=False, default=str))

    if size(value) <= limit:
        return value
    for max_str, max_list, drop in ((2000, 50, ()), (500, 30, BULKY_KEYS), (200, 20, BULKY_KEYS),
                                    (80, 10, BULKY_KEYS)):
        shrunk = _shrink(value, max_str=max_str, max_list=max_list, drop=drop)
        if size(shrunk) <= limit:
            return shrunk
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text[:limit] + f"… [truncated, {len(text)} chars total]"


def task_results(snapshot: runtime_pb2.PlanSnapshot | None, plan: RuntimePlan | None = None) -> list[dict[str, Any]]:
    from google.protobuf import json_format

    if snapshot is None:
        return []
    results = []
    arguments = {t.id: t.arguments for t in plan.tasks} if plan else {}
    for t in snapshot.tasks:
        item: dict[str, Any] = {
            "task": t.task_id,
            "tool": f"{t.service}.{t.operation}",
            "state": task_state_name(t.state),
        }
        if arguments.get(t.task_id):
            item["arguments"] = _clip(arguments[t.task_id], MAX_ARGUMENT_CHARS * (4 if t.operation == "write" else 1))
        if t.HasField("output"):
            item["output"] = _clip(json_format.MessageToDict(t.output), MAX_OUTPUT_CHARS_PER_TASK)
        if t.HasField("error") and (t.error.code or t.error.message):
            item["error"] = {"code": t.error.code, "message": t.error.message}
        results.append(item)
    return results


def reply_messages(
    messages: list[dict[str, str]], results: list[dict[str, Any]], plan_state: str | None, in_question: bool = False
) -> list[dict[str, str]]:
    system = [m for m in messages if m["role"] == "system"]
    convo = _recent([m for m in messages if m["role"] != "system"])
    if plan_state is None:
        return [{"role": "system", "content": CONVERSATIONAL_REPLY_PROMPT}, *system, *convo]
    data = json.dumps({"plan_state": plan_state, "tasks": results}, ensure_ascii=False, indent=1)
    if len(data) > MAX_RESULTS_CHARS:
        data = data[:MAX_RESULTS_CHARS] + "\n… [results truncated]"
    if in_question and convo:  # the chat templates of some small models lose a system message at the end
        question = {**convo[-1], "content": f"{convo[-1]['content']}\n\nTASK RESULTS (Nano has already run these)\n{data}"
                                            "\n\nAnswer the question above from these results, briefly."}
        return [{"role": "system", "content": REPLY_SYSTEM_PROMPT}, *system, *convo[:-1], question]
    return [
        {"role": "system", "content": REPLY_SYSTEM_PROMPT},
        *system,
        *convo,
        {"role": "system", "content": f"TASK RESULTS\n{data}"},
    ]


def fallback_reply(plan_state: str | None, results: list[dict[str, Any]], plan_id: str | None) -> str:
    """Deterministic reply when the LLM client has no ``chat`` capability."""
    if plan_state is None:
        return "No tools were needed for that message."
    lines = [f"Plan {plan_id} {plan_state.lower()}."]
    for r in results:
        line = f"- {r['task']} ({r['tool']}): {r['state'].lower()}"
        if "error" in r:
            line += f" — {r['error']['message'] or r['error']['code']}"
        elif "output" in r:
            out = json.dumps(r["output"], ensure_ascii=False, default=str)
            line += f" — {out[:300]}{'…' if len(out) > 300 else ''}"
        lines.append(line)
    return "\n".join(lines)


def outcome_note(plan_state: str | None, results: list[dict[str, Any]]) -> str:
    """Deterministic footer listing work that did not complete.

    Appended to every reply for a plan that did not fully succeed, so the
    user learns about failures even if the reply model glosses over them.
    """
    if plan_state in (None, "SUCCEEDED"):
        return ""
    lines = []
    for r in results:
        if r["state"] in ("FAILED", "SKIPPED", "CANCELLED"):
            why = ""
            if "error" in r:
                why = f": {r['error']['message'] or r['error']['code']}"
            elif r["state"] == "SKIPPED":
                why = ": an earlier step did not succeed"
            lines.append(f"- {r['task']} ({r['tool']}) {r['state'].lower()}{why}")
    if not lines:
        return ""
    return "\n\n---\nNot completed (plan " + plan_state.lower() + "):\n" + "\n".join(lines)


def tasks_summary(snapshot: runtime_pb2.PlanSnapshot | None) -> list[dict[str, Any]]:
    if snapshot is None:
        return []
    return [
        {
            "task_id": t.task_id,
            "service": t.service,
            "operation": t.operation,
            "state": task_state_name(t.state),
            "error": (
                {"code": t.error.code, "message": t.error.message}
                if t.HasField("error") and (t.error.code or t.error.message) else None
            ),
        }
        for t in snapshot.tasks
    ]


# -- running a turn -----------------------------------------------------------


async def _thread_iter(fn: Callable[[], str | Iterator[str]]) -> AsyncIterator[str]:
    """Run a blocking (possibly streaming) call in a thread; yield its text."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

    def worker() -> None:
        try:
            result = fn()
            if isinstance(result, str):
                loop.call_soon_threadsafe(queue.put_nowait, ("text", result))
            else:
                for piece in result:
                    loop.call_soon_threadsafe(queue.put_nowait, ("text", piece))
            loop.call_soon_threadsafe(queue.put_nowait, ("end", None))
        except BaseException as e:  # noqa: BLE001 - re-raised in the event loop
            loop.call_soon_threadsafe(queue.put_nowait, ("error", e))

    loop.run_in_executor(None, worker)
    while True:
        kind, value = await queue.get()
        if kind == "end":
            return
        if kind == "error":
            raise value
        if value:
            yield value


async def _follow(
    stub: runtime_pb2_grpc.RuntimeServiceStub, plan_id: str, timeout_s: float
) -> AsyncIterator[runtime_pb2.RuntimeEvent]:
    """Yield task/progress events until the plan is terminal or time is up.

    The gRPC stream is pumped by a separate task and the deadline is applied
    to queue reads only, so a timeout never cancels the consumer mid-yield.
    Re-attaches after runtime restarts using the sequence cursor.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=1024)
    end = object()

    async def pump() -> None:
        cursor = 0
        while True:
            call = stub.StreamPlanEvents(
                runtime_pb2.StreamPlanEventsRequest(plan_id=plan_id, after_sequence=cursor, follow=True)
            )
            try:
                async for ev in call:
                    if ev.sequence:
                        cursor = max(cursor, ev.sequence)
                    await queue.put(ev)
                await queue.put(end)
                return
            except grpc.aio.AioRpcError as e:
                if e.code() not in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.INTERNAL):
                    await queue.put(end)
                    return
                await asyncio.sleep(0.5)
            finally:
                call.cancel()

    reader = asyncio.create_task(pump())
    try:
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            try:
                ev = await asyncio.wait_for(queue.get(), remaining)
            except TimeoutError:
                return
            if ev is end:
                return
            kind = ev.WhichOneof("payload")
            if kind == "plan_state" and ev.plan_state.state in PLAN_TERMINAL:
                return
            if kind == "task_state" or (
                kind == "tool_event" and ev.tool_event.WhichOneof("payload") != "heartbeat"
            ):
                yield ev
    finally:
        reader.cancel()


def _submit_request(plan: RuntimePlan, plan_id: str, labels: dict[str, str], max_concurrency: int):
    return runtime_pb2.SubmitPlanRequest(
        plan_id=plan_id,
        tasks=[
            runtime_pb2.PlanTask(
                task_id=t.id, service=t.service, operation=t.operation,
                arguments=_struct(t.arguments), depends_on=t.depends_on,
                timeout_ms=t.timeout_ms, retry_limit=t.retry_limit, object_key=t.object_key,
            )
            for t in plan.tasks
        ],
        options=runtime_pb2.PlanOptions(max_concurrency=max_concurrency, labels=labels),
    )


# Words that make a question one about this computer or this user, not about the world.
_OWN_RE = re.compile(r"\b(i|me|my|mine|we|us|our|here|this|these|installed|running|nano|local|localhost)\b|\.[a-z]{2,4}(?=\s|\?|$)", re.I)


async def _execute(
    stub: runtime_pb2_grpc.RuntimeServiceStub, plan: RuntimePlan, labels: dict[str, str], options: ChatOptions,
    timeout_s: float,
) -> tuple[str, AsyncIterator[runtime_pb2.RuntimeEvent]]:
    plan_id = str(uuid.uuid4())
    await stub.SubmitPlan(_submit_request(plan, plan_id, labels, options.max_concurrency), timeout=15,
                          wait_for_ready=True)
    return plan_id, _follow(stub, plan_id, timeout_s)


async def run_plan(stub, plan: RuntimePlan, labels: dict[str, str], timeout_s: float) -> runtime_pb2.PlanSnapshot:
    """Run a plan and return its snapshot once it finishes (or time is up)."""
    plan_id = str(uuid.uuid4())
    await stub.SubmitPlan(_submit_request(plan, plan_id, labels, 0), timeout=15, wait_for_ready=True)
    async for _ in _follow(stub, plan_id, timeout_s):
        pass
    return await stub.GetPlan(runtime_pb2.GetPlanRequest(plan_id=plan_id), timeout=10)


def task_outputs(snapshot: runtime_pb2.PlanSnapshot, plan: RuntimePlan) -> list[dict[str, Any]]:
    """The output of each task of ``plan``; {} for those that have none."""
    from google.protobuf import json_format

    found = {t.task_id: json_format.MessageToDict(t.output) for t in snapshot.tasks if t.HasField("output")}
    return [found.get(t.id, {}) for t in plan.tasks]


async def _run_quiet(stub, plan: RuntimePlan, labels: dict[str, str], timeout_s: float) -> dict[str, Any]:
    """Run a small internal plan (memory lookups) and return task outputs by id."""
    from google.protobuf import json_format

    snap = await run_plan(stub, plan, labels, timeout_s)
    return {t.task_id: json_format.MessageToDict(t.output) if t.HasField("output") else None for t in snap.tasks}


def _history_text(messages: list[dict[str, str]]) -> tuple[str, str]:
    *history, last = _recent([m for m in messages if m["role"] != "system"])
    text = "\n".join(f"{m['role']}: {m['content']}" for m in history)
    return approvals.SEALED_RE.sub("", text), last["content"]  # long, and of no use to the planner


async def run_chat(
    messages: list[dict[str, str]],
    *,
    stub: runtime_pb2_grpc.RuntimeServiceStub,
    llm: LLMClient,
    catalog: Callable[[], Awaitable[ToolCatalog]],
    options: ChatOptions,
    event_json: Callable[[Any], dict[str, Any]],
) -> AsyncIterator[ChatEvent]:
    """Run one chat turn, and record the model usage however it ends (also when the client hangs up)."""
    before = options.meter.rows()
    turn_id = f"chat-{uuid.uuid4()}"
    recorder = None
    if options.trace is None:
        request = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        recorder = _Recorder(stub, catalog, turn_id, options.labels.get("source", "chat"), request)
        options = replace(options, trace=Tracer(turn_id, "orchestrator", recorder.send))
    client = metered(llm, options.meter)
    if client is not llm and hasattr(client, "trace"):
        client.trace = options.trace
    turn = _run_turn(messages, stub=stub, llm=client, catalog=catalog, options=options, turn_id=turn_id,
                     event_json=event_json, used_before=before)
    message, kind = "", "cut_off"
    try:
        async with contextlib.aclosing(turn):
            async for ev in turn:
                if ev.type == "message":
                    message = ev.data["content"]
                elif ev.type == "done":
                    kind = ev.data["kind"]
                    if recorder:
                        options.trace.record(contracts.TurnResult(kind=kind, message=message))
                for action in recorder.fresh() if recorder else ():
                    yield ChatEvent("action", action.model_dump(mode="json"))
                if ev.type != "tick":  # only there to let the actions through
                    yield ev
    finally:
        if recorder:
            if kind == "cut_off":
                options.trace.record(contracts.TurnResult(kind=kind, message=message))
            recorder.flush(done=True)
        if rows := options.meter.rows(before):
            source, name = options.labels.get("source", "chat"), options.labels.get("agent", "")
            task = asyncio.create_task(record_usage(stub, usage_plan(rows, source, name)))
            _recording.add(task)
            task.add_done_callback(_recording.discard)


_recording: set[asyncio.Task] = set()
FLUSH_S = 2.0


class _Recorder:
    """Keeps the actions of a turn: a batch every few seconds, so that others can follow it."""

    def __init__(self, stub, catalog: Callable[[], Awaitable[ToolCatalog]], run: str, source: str, request: str) -> None:
        self._stub, self._catalog, self._about = stub, catalog, (run, source, " ".join(request.split())[:300])
        self._loop = asyncio.get_running_loop()
        self.send = on_loop(self._loop, self._take)
        self._new: list[contracts.Action] = []
        self._unsaved: list[contracts.Action] = []
        self._timer: asyncio.TimerHandle | None = None

    def _take(self, action: contracts.Action) -> None:
        self._new.append(action)
        self._unsaved.append(action)
        self._timer = self._timer or self._loop.call_later(FLUSH_S, self.flush)

    async def _keep(self, plan: RuntimePlan) -> None:
        with contextlib.suppress(grpc.aio.AioRpcError):
            if "memory" in (await self._catalog()).services:
                await record_usage(self._stub, plan)

    def fresh(self) -> list[contracts.Action]:
        out, self._new = self._new, []
        return out

    def flush(self, done: bool = False) -> None:
        if self._timer:
            self._timer.cancel()
            self._timer = None
        actions, self._unsaved = self._unsaved, []
        task = asyncio.create_task(self._keep(add_plan(*self._about, actions, done)))
        _recording.add(task)
        task.add_done_callback(_recording.discard)


async def record_usage(stub, plan: RuntimePlan) -> None:
    with contextlib.suppress(grpc.aio.AioRpcError):  # bookkeeping must not break a turn
        await stub.SubmitPlan(_submit_request(plan, str(uuid.uuid4()), {"source": "usage"}, 0), timeout=10)


async def _run_turn(
    messages: list[dict[str, str]],
    *,
    stub: runtime_pb2_grpc.RuntimeServiceStub,
    llm: LLMClient,
    catalog: Callable[[], Awaitable[ToolCatalog]],
    options: ChatOptions,
    event_json: Callable[[Any], dict[str, Any]],
    used_before: list[dict[str, Any]],
    turn_id: str,
) -> AsyncIterator[ChatEvent]:
    """Run one chat turn and yield its events (always ends with ``done``).

    Steps: memory lookup → (planner decision → [confirmation gate] → execute)*
    → reply, clarifying question, or confirmation request. See agent.py.
    """
    from . import agent

    loop = asyncio.get_running_loop()
    deadline = loop.time() + options.timeout_s
    cat = await catalog() if options.use_catalog else None
    last_user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
    base_labels = {"request": last_user[:200], "source": "chat", "chat.turn": turn_id, **options.labels}
    multi_step = hasattr(llm, "decide")

    # 1. Memory first (deterministic, before any planning).
    memory = agent.MemoryContext()
    if agent.has_memory(cat):
        try:
            outputs = await _run_quiet(stub, agent.memory_plan(last_user),
                                       {**base_labels, "source": "chat.memory"}, 15)
            memory = agent.MemoryContext.from_outputs(outputs)
        except grpc.aio.AioRpcError as e:
            memory = agent.MemoryContext(error=e.code().name)
        yield ChatEvent("memory", {"devices": len(memory.devices), "relevant": len(memory.relevant),
                                   "available": memory.available})

    # 2. Confirmation of a device Nano asked about in its previous message.
    confirmed = memory.confirmed_uris()
    pending = agent.pending_confirmation(messages)
    just_confirmed: list[str] = []
    sites = set(memory.sites)
    approved: RuntimePlan | None = None  # exactly the steps the user said yes to
    if sealed := next((p for p in pending if p.startswith(approvals.PREFIX)), None):
        opened = approvals.unseal(sealed) if approvals.is_plain_yes(last_user) else None
        if opened is not None:
            approved, new_sites = opened
            sites |= set(new_sites)
            mark = agent.confirm_plan(memory, [], new_sites)
            if mark is not None:
                await _run_quiet(stub, mark, {**base_labels, "source": "chat.memory"}, 15)
            yield ChatEvent("confirmed", {"sites": new_sites})
    elif pending and agent.is_affirmative(last_user):
        just_confirmed = pending
        confirmed |= set(pending)
        mark = agent.confirm_plan(memory, pending)
        if mark is not None:
            await _run_quiet(stub, mark, {**base_labels, "source": "chat.memory"}, 15)
        yield ChatEvent("confirmed", {"devices": pending})

    history_text, current = _history_text(messages)
    steps: list[dict[str, Any]] = []
    plan_ids: list[str] = []
    snapshot: runtime_pb2.PlanSnapshot | None = None
    plan_state: str | None = None
    decision_message = ""
    request = agent.active_request(messages, cat)
    intents = agent.device_intents(request, cat)

    def done(kind: str, **extra: Any) -> ChatEvent:
        return ChatEvent("done", {
            "id": turn_id, "kind": kind, "plan_id": plan_ids[-1] if plan_ids else None, "plan_ids": plan_ids,
            "plan_state": plan_state, "tasks": tasks_summary(snapshot), "steps": len(steps),
            "error": None, "usage": options.meter.totals(used_before), **extra,
        })

    async def execute(plan: RuntimePlan, label: int | str, /, actor: str = "", **info: Any) -> AsyncIterator[ChatEvent]:
        nonlocal snapshot, plan_state
        labels = {**base_labels, "chat.step": str(label), "tokens": str(_tokens(options.meter)),
                  "what": describe_tasks(plan)}
        plan_id, events = await _execute(stub, plan, labels, options, max(deadline - loop.time(), 0.1))
        plan_ids.append(plan_id)
        options.trace.record(plan, actor=actor, plan_id=plan_id)
        yield ChatEvent("plan", {
            "plan_id": plan_id, **info,
            "tasks": [{"task_id": t.id, "service": t.service, "operation": t.operation,
                       "depends_on": t.depends_on, "arguments": t.arguments} for t in plan.tasks],
        })
        async for ev in events:
            yield ChatEvent("task", event_json(ev))
        snapshot = await stub.GetPlan(runtime_pb2.GetPlanRequest(plan_id=plan_id), timeout=10)
        plan_state = plan_state_name(snapshot.state)

    async def say(text: str) -> AsyncIterator[ChatEvent]:
        yield ChatEvent("delta", {"content": text})
        yield ChatEvent("message", {"role": "assistant", "content": text})

    # 3. Discover before asking: the message needs a device nothing in memory can serve.
    if intents and agent.can_discover(cat) and not any(agent.devices_for(memory, i) for i in intents):
        async for ev in execute(agent.discovery_plan(cat), "discover", step=0, attempts=0, auto="discover"):
            yield ev
        steps.append({"step": 0, "auto": "no known device can do this, so Nano discovered the network first",
                      "plan_state": plan_state, "tasks": task_results(snapshot)})

    # 4. Which device? Deterministic, so the user is asked exactly when it matters.
    use_devices: list[str] = []
    chosen_for: dict[str, str] = {}
    choice = agent.pending_choice(messages)
    for intent in intents if cat is not None else []:
        cands = agent.candidates(intent, cat, memory, steps)
        uris = {c.uri for c in cands}
        if set(just_confirmed) & uris:
            use_devices += [u for u in just_confirmed if u in uris]
            chosen_for[f"{intent.service}.{intent.operation}"] = next(u for u in just_confirmed if u in uris)
            continue
        chosen = agent.pick(current, choice, cands) if choice else None
        if chosen is None:
            named = agent.mentioned(current, cands)
            chosen = named[0].uri if len(named) == 1 else None
        if chosen is None:
            chosen = agent.recent_device(messages, cands)
        if chosen is None:
            confirmed_cands = [c for c in cands if c.confirmed]
            if len(cands) == 1:
                chosen = cands[0].uri
            elif len(confirmed_cands) == 1:
                chosen = confirmed_cands[0].uri  # the one the user has used before
        if chosen is None and len(cands) > 1:
            question, opts = agent.choice_question(intent, cands)
            async for ev in say(question):
                yield ev
            yield done("clarify", options=opts, choices=[c.uri for c in cands])
            return
        if chosen:
            use_devices.append(chosen)
            chosen_for[f"{intent.service}.{intent.operation}"] = chosen

    physical_done: set[str] = set()
    nudged: set[str] = set()  # each correction is sent back to the planner at most once per turn

    decision: Any = None
    taken = 0.0

    def settle(refusal: str = "", code: str = "AGAINST_POLICY") -> None:
        """Record the current decision, once it is clear whether it is carried out."""
        options.trace.record(decision, problems=[contracts.Refusal(code=code, message=refusal)] if refusal else [],
                             model=getattr(llm, "model", ""), seconds=taken)

    def nudge(kind: str, note: str | None, step_no: int) -> bool:
        if note is None or kind in nudged:
            return False
        nudged.add(kind)
        settle(note)
        steps.append({"step": step_no, "rejected": True, "note": note})
        return True

    if approved is not None and cat is not None and not cat.validate_nodes(approved.tasks):
        async for ev in execute(approved, "approved", step=0, attempts=0, auto="approved"):
            yield ev
        steps.append({"step": 0, "auto": "the user approved exactly these steps, so Nano ran them",
                      "plan_state": plan_state, "tasks": task_results(snapshot)})
        physical_done |= {agent.physical_signature(t) for t in approved.tasks}

    one_step = cat is not None and step_planning.wanted(llm)
    # A file that takes a program to make is a job for a sub-agent. Small models tend to describe it instead.
    make = recipes.files_to_make(current) if one_step and cat.operation("agents", "run") else []
    if make and not steps:
        job = cat.extend_timeouts(RuntimePlan(tasks=[RuntimeTask(id="job", service="agents", operation="run", arguments={
            "name": make[0].rpartition(".")[2].lower(), "goal": current[:4000], "files": make})]))
        async for ev in execute(job, "job", step=0, attempts=0, auto="job"):
            yield ev
        if snapshot.state in PLAN_TERMINAL:
            steps.append({"step": 0, "auto": "making a file takes a program, so Nano gave the job to a sub-agent",
                          "plan_state": plan_state, "tasks": task_results(snapshot)})
        else:
            async for ev in say(_still_running(plan_ids[-1])):
                yield ev
            yield done("running")
            return
        finished = _job_failed(steps[-1]) or ("" if intents or _wants_more(current) else _verified(steps))
        if finished:
            decision_message = finished
            options = replace(options, max_steps=0)
    asks = one_step and options.situation is None and step_planning.only_asks(current)
    if asks:
        options = replace(options, max_steps=min(options.max_steps, step_planning.QUESTION_STEPS // ONE_STEP_FACTOR))
    kinds: list[str] = []
    if one_step and options.situation is None and options.max_steps and not steps and layers.wanted(llm):
        with contextlib.suppress(contracts.HandoffError):  # then every tool stays on offer
            kinds = list((await asyncio.to_thread(layers.route, llm, history_text, current)).kinds)
            kinds += ["device"] if intents and "device" not in kinds else []
            if asks and "web" in kinds and set(kinds) <= {"web", "machine"} and not _OWN_RE.search(current):
                kinds = ["web"]  # about the world: the small model likes to add "machine"
    if kinds == ["web"] and not intents and cat.operation("web-search", "search") and cat.operation("web-search", "fetch"):
        # A question about the world is answered from sources, or not at all.
        events: asyncio.Queue[ChatEvent] = asyncio.Queue()

        async def look(plan: RuntimePlan) -> list[dict[str, Any]]:
            async for ev in execute(plan, "research", actor="researcher", step=0, attempts=0, auto="research"):
                events.put_nowait(ev)
            return task_outputs(snapshot, plan)

        async def research() -> str:
            desk = await sourced.gather(llm, current, look, must=True, before=history_text[-1000:])
            text = await asyncio.to_thread(sourced.compose, llm, desk, False)
            if text.sections:
                return sourced.answer(text, desk.notes.notes)
            return ("I found no source that answers this, so I'd rather not guess."
                    + (f" I looked at: {', '.join(desk.looked_at)}" if desk.looked_at else ""))

        working = asyncio.create_task(research())
        try:
            finished = False
            while not finished and loop.time() < deadline:
                finished = bool((await asyncio.wait({working}, timeout=0.25))[0])
                while not events.empty():
                    yield events.get_nowait()
                yield ChatEvent("tick", {})
        finally:
            working.cancel()
        async for ev in say(working.result() if finished else "I ran out of time before I had an answer from the sources."):
            yield ev
        yield done("reply")
        return
    setbacks = 0  # calls that failed or were refused: the sorting may be what is wrong
    seen_calls: set[str] = set()    # since the last step that changed something
    failed_calls: set[str] = set()  # the ones of them that failed
    refused = 0
    for step_no in range(1, options.max_steps * (ONE_STEP_FACTOR if one_step else 1) + 1):
        instructions, offered = options.instructions, step_planning.reading(cat) if asks else cat
        if kinds and setbacks < 2:
            offered = layers.routed(offered, kinds)
        if options.situation is not None:
            now, only = await options.situation()
            instructions += f"\n\nRIGHT NOW\n{now}"
            offered = step_planning.narrowed(cat, only) if only and cat is not None else offered
        prompt = agent.build_turn_prompt(messages, memory, steps, offered, history_text, current, just_confirmed,
                                         use_devices, instructions, one_step)
        started = loop.time()
        try:
            decision, plan, attempts = await asyncio.to_thread(
                agent.decide_turn, prompt, llm, offered, options.max_repairs, options.trace)
            taken = loop.time() - started
        except agent.TurnPlanningError as e:
            failures = [{"code": str(f.code), "node_id": f.node_id, "message": f.message} for f in e.failures]
            yield ChatEvent("error", {"code": "PLANNING_FAILED", "message": str(e), "failures": failures})
            text = ("I couldn't turn that into a plan I can run with the tools that are deployed. "
                    + (f"Last problem: {failures[-1]['message']}" if failures else "")).strip()
            async for ev in say(text):
                yield ev
            yield done("error", error={"code": "PLANNING_FAILED", "message": str(e)})
            return

        if decision.action == "clarify" and nudge(
                "optional", agent.optional_choice_note(decision, cat), step_no):
            continue
        if decision.action == "reply" and nudge("url", agent.unread_url_note(current, steps), step_no):
            continue
        if decision.action != "run" and nudge("gave_up", agent.gave_up_note(decision, cat, steps), step_no):
            continue

        if decision.action != "run":
            settle()
        if decision.action == "clarify" and one_step and (report := _verified(steps)):
            decision_message = report  # the job is done, whatever it still wonders about
            break

        if decision.action == "clarify":
            text = decision.message.strip() or "Could you tell me a bit more about what you want?"
            if decision.options:
                text += "\n" + "\n".join(f"- {o}" for o in decision.options)
            text = approvals.without_markers(text)
            async for ev in say(text):
                yield ev
            yield done("clarify", options=decision.options)
            return

        if decision.action == "reply":
            decision_message = approvals.without_markers(decision.message).strip()
            if one_step and (report := _verified(steps)):
                decision_message = report  # not "as an AI I cannot create files"
            break

        assert plan is not None
        agent.resolve_device_arguments(plan, cat, memory, steps, chosen_for)
        gate = agent.physical_gate(plan, cat, confirmed, memory, steps, physical_done)
        if gate.replan_note:
            settle(gate.replan_note)
            steps.append({"step": step_no, "rejected": True, "note": gate.replan_note})
            continue
        if gate.question:
            settle()
            yield ChatEvent("confirm", {"devices": gate.pending,
                                        "tasks": [t.model_dump() for t in plan.tasks]})
            async for ev in say(gate.question):
                yield ev
            yield done("confirm", pending_confirmation=gate.pending)
            return
        repeat = next((t for t in plan.tasks if cat is not None and (op := cat.operation(t.service, t.operation))
                       and op.effects in approvals.EVERY_TIME and agent.physical_signature(t) in physical_done), None)
        approval = approvals.Approval(replan_note=f"Step {repeat.id!r} was already done in this turn; do not repeat it."
                                      ) if repeat else approvals.review(plan, cat, sites, steps)
        if approval.replan_note:
            settle(approval.replan_note)
            steps.append({"step": step_no, "rejected": True, "note": approval.replan_note})
            continue
        if approval.question:
            settle()
            yield ChatEvent("confirm", {"sites": approval.pending, "tasks": [t.model_dump() for t in plan.tasks]})
            async for ev in say(approval.question):
                yield ev
            yield done("confirm", pending_confirmation=approval.pending)
            return

        if one_step:
            for t in plan.tasks:
                if (t.service, t.operation) == ("agents", "run"):  # it sees nothing else of this conversation
                    t.arguments.setdefault("context", f"What the user asked for, in their words: {current[:3000]}")
            if any((t.service, t.operation) == ("agents", "run") for t in plan.tasks) and _verified(steps):
                if nudge("job_done", "The sub-agent has finished that job, and its files were checked. Do what is "
                                     "left of the request, if anything, or reply.", step_no):
                    continue
                break
            # Small models get stuck on one call. Its result will not change, so do not run it again.
            call = json.dumps([[t.service, t.operation, t.arguments] for t in plan.tasks], sort_keys=True)
            if call in seen_calls:
                settle("The same call has already run, and nothing has changed since.", "REPEATED")
                refused += 1
                setbacks += 1
                if refused > 3:
                    break  # stuck: answer with what there is
                steps.append({"step": step_no, "rejected": True, "note": (
                    "This call failed before and would fail again. Do something different." if call in failed_calls
                    else "This call has just run; its result is above. Do the next thing, or reply."),
                    "tasks": [], "call": f"{plan.tasks[0].service}.{plan.tasks[0].operation}"})
                continue
            changes = {f"{t.service}.{t.operation}" for t in plan.tasks} & step_planning.CHANGES

        settle()
        async for ev in execute(plan, step_no, step=step_no, attempts=attempts):
            yield ev
        if snapshot.state not in PLAN_TERMINAL:
            async for ev in say(_still_running(plan_ids[-1])):
                yield ev
            yield done("running")
            return
        _count_tools(options.meter, snapshot)
        steps.append({"step": step_no, "plan_state": plan_state, "tasks": task_results(snapshot, plan)})
        succeeded = {t.task_id for t in snapshot.tasks if task_state_name(t.state) == "SUCCEEDED"}
        physical_done |= {agent.physical_signature(t) for t in plan.tasks if t.id in succeeded}
        if one_step:
            if not succeeded:
                failed_calls.add(call)
                setbacks += 1
            elif changes:  # what was seen or failed before may be different now
                seen_calls.clear()
                failed_calls.clear()
            seen_calls.add(call)
            if (failed := _job_failed(steps[-1])):
                decision_message = failed  # a small model would now try things at random
                break
            if (report := _verified(steps)) and not intents and not _wants_more(current):
                decision_message = report  # small models go on "improving" what is finished
                break
        if not multi_step or loop.time() >= deadline:
            break

    # 3. Reply.
    results = [t for s in steps for t in s.get("tasks", [])]
    final_state = plan_state if steps else None
    chunks: list[str] = []
    if steps and decision_message:
        # The planner answered with every step's results in view: use it as is.
        chunks = [decision_message]
        yield ChatEvent("delta", {"content": decision_message})
        last = next((st for st in reversed(steps) if st.get("plan_state")), {})
        note = outcome_note(_overall_state(steps), last.get("tasks", []))
        if note:
            chunks.append(note)
            yield ChatEvent("delta", {"content": note})
    elif steps and hasattr(llm, "chat"):
        convo = reply_messages(messages, results, _overall_state(steps), one_step)
        try:
            async for piece in _thread_iter(lambda: llm.chat(convo, stream=True)):
                chunks.append(piece)
                yield ChatEvent("delta", {"content": piece})
        except Exception as e:  # noqa: BLE001 - fall back to a deterministic reply
            if not chunks:
                yield ChatEvent("error", {"code": "REPLY_FAILED", "message": str(e)})
                chunks = [decision_message or fallback_reply(final_state, results, plan_ids[-1])]
                yield ChatEvent("delta", {"content": chunks[0]})
        last = next((st for st in reversed(steps) if st.get("plan_state")), {})
        note = outcome_note(_overall_state(steps), last.get("tasks", []))
        if note:
            chunks.append(note)
            yield ChatEvent("delta", {"content": note})
    elif steps:
        chunks = [decision_message or fallback_reply(final_state, results, plan_ids[-1])]
        yield ChatEvent("delta", {"content": chunks[0]})
    elif decision_message:
        chunks = [decision_message]
        yield ChatEvent("delta", {"content": decision_message})
    elif hasattr(llm, "chat"):
        convo = reply_messages(messages, [], None)
        try:
            async for piece in _thread_iter(lambda: llm.chat(convo, stream=True)):
                chunks.append(piece)
                yield ChatEvent("delta", {"content": piece})
        except Exception as e:  # noqa: BLE001
            yield ChatEvent("error", {"code": "REPLY_FAILED", "message": str(e)})
    if not chunks:
        chunks = [fallback_reply(None, [], None)]
        yield ChatEvent("delta", {"content": chunks[0]})
    note = agent.unfulfilled_note(intents, steps)
    if note:
        chunks.append(note)
        yield ChatEvent("delta", {"content": note})
    yield ChatEvent("message", {"role": "assistant", "content": approvals.without_markers("".join(chunks))})
    yield done("reply")


def describe_tasks(plan: RuntimePlan) -> str:
    """One line on what a plan does, for people watching: ``shell.run: tlmgr install tikz-cd``."""
    parts = []
    for t in plan.tasks:
        first = next((v for v in t.arguments.values() if isinstance(v, str) and v.strip()), "")
        parts.append(f"{t.service}.{t.operation}" + (f": {' '.join(first.split())}" if first else ""))
    text = "; ".join(p if len(p) <= 160 else p[:159] + "…" for p in parts)
    return text if len(text) <= 400 else text[:399] + "…"


def _tokens(meter: Meter) -> int:
    t = meter.totals()
    return t["input_tokens"] + t["output_tokens"]


def _count_tools(meter: Meter, snapshot: runtime_pb2.PlanSnapshot) -> None:
    """Tools that call a model themselves (codegen) report it in their output."""
    for t in snapshot.tasks:
        used = t.output.fields["usage"].struct_value.fields if (
            t.service == "codegen" and t.HasField("output") and "usage" in t.output.fields) else None
        if used:
            meter.add(used["model"].string_value, {k: int(used[k].number_value) for k in (
                "prompt_tokens", "completion_tokens") if k in used}, used["seconds"].number_value)


_SEVERAL_RE = re.compile(r"\b(and|then|also|both|afterwards)\b|;", re.I)
# "... and save it as otters.pdf" names the result of the same job.
_SAVE_AS_RE = re.compile(r"\b(and|then)\s+(then\s+)?(save|store|name|call|export|compile|render|convert|turn)\s+"
                         r"(it|this|that|the\s+\w+)\s+((as|to|into|in)\s+)?[\"'`]?[\w./\\-]*\.\w+", re.I)


def _wants_more(message: str) -> bool:
    """Whether the message may ask for something beyond the one file it names."""
    return bool(_SEVERAL_RE.search(_SAVE_AS_RE.sub("", message)))


def _still_running(plan_id: str) -> str:
    return (f"This is taking a while, so I've left it running in the background (plan {plan_id}). "
            f"Ask me again later, or follow it at /v1/plans/{plan_id}/events.")


def _job_failed(step: dict[str, Any]) -> str:
    return next((f"I could not finish this: {(t.get('error') or {}).get('message', 'the sub-agent failed')}"
                 for t in step.get("tasks", []) if t.get("tool") == "agents.run" and t.get("state") == "FAILED"), "")


def _verified(steps: list[dict[str, Any]]) -> str:
    """The report of a sub-agent that has done its job in this turn, as shown by a check rather than by its word."""
    return next((str(t["output"].get("report") or "Done.") for s in reversed(steps) for t in s.get("tasks", [])
                 if t.get("tool") == "agents.run" and isinstance(t.get("output"), dict)
                 and t["output"].get("verified")), "")


def _overall_state(steps: list[dict[str, Any]]) -> str | None:
    """The last executed step decides the outcome (later steps may recover earlier failures)."""
    states = [s["plan_state"] for s in steps if s.get("plan_state")]
    return states[-1] if states else None
