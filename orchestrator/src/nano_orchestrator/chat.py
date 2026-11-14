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
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import grpc

from nano.runtime.v1 import runtime_pb2, runtime_pb2_grpc

from .catalog import ToolCatalog
from .llm import LLMClient
from .models import RuntimePlan
from .runtime_client import PLAN_TERMINAL, _struct, plan_state_name, task_state_name

MAX_HISTORY_MESSAGES = 16
MAX_HISTORY_CHARS = 12_000
MAX_OUTPUT_CHARS_PER_TASK = 8_000
MAX_RESULTS_CHARS = 30_000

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


@dataclass
class ChatEvent:
    """``type``: memory, confirmed, plan, task, confirm, delta, message, error, done."""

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


def task_results(snapshot: runtime_pb2.PlanSnapshot | None) -> list[dict[str, Any]]:
    from google.protobuf import json_format

    if snapshot is None:
        return []
    results = []
    for t in snapshot.tasks:
        item: dict[str, Any] = {
            "task": t.task_id,
            "tool": f"{t.service}.{t.operation}",
            "state": task_state_name(t.state),
        }
        if t.HasField("output"):
            item["output"] = _clip(json_format.MessageToDict(t.output), MAX_OUTPUT_CHARS_PER_TASK)
        if t.HasField("error") and (t.error.code or t.error.message):
            item["error"] = {"code": t.error.code, "message": t.error.message}
        results.append(item)
    return results


def reply_messages(
    messages: list[dict[str, str]], results: list[dict[str, Any]], plan_state: str | None
) -> list[dict[str, str]]:
    system = [m for m in messages if m["role"] == "system"]
    convo = _recent([m for m in messages if m["role"] != "system"])
    if plan_state is None:
        return [{"role": "system", "content": CONVERSATIONAL_REPLY_PROMPT}, *system, *convo]
    data = json.dumps({"plan_state": plan_state, "tasks": results}, ensure_ascii=False, indent=1)
    if len(data) > MAX_RESULTS_CHARS:
        data = data[:MAX_RESULTS_CHARS] + "\n… [results truncated]"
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


async def _execute(
    stub: runtime_pb2_grpc.RuntimeServiceStub, plan: RuntimePlan, labels: dict[str, str], options: ChatOptions,
    timeout_s: float,
) -> tuple[str, AsyncIterator[runtime_pb2.RuntimeEvent]]:
    plan_id = str(uuid.uuid4())
    await stub.SubmitPlan(_submit_request(plan, plan_id, labels, options.max_concurrency), timeout=15,
                          wait_for_ready=True)
    return plan_id, _follow(stub, plan_id, timeout_s)


async def _run_quiet(stub, plan: RuntimePlan, labels: dict[str, str], timeout_s: float) -> dict[str, Any]:
    """Run a small internal plan (memory lookups) and return task outputs by id."""
    from google.protobuf import json_format

    plan_id = str(uuid.uuid4())
    await stub.SubmitPlan(_submit_request(plan, plan_id, labels, 0), timeout=15, wait_for_ready=True)
    async for _ in _follow(stub, plan_id, timeout_s):
        pass
    snap = await stub.GetPlan(runtime_pb2.GetPlanRequest(plan_id=plan_id), timeout=10)
    return {t.task_id: json_format.MessageToDict(t.output) if t.HasField("output") else None for t in snap.tasks}


def _history_text(messages: list[dict[str, str]]) -> tuple[str, str]:
    *history, last = _recent([m for m in messages if m["role"] != "system"])
    return "\n".join(f"{m['role']}: {m['content']}" for m in history), last["content"]


async def run_chat(
    messages: list[dict[str, str]],
    *,
    stub: runtime_pb2_grpc.RuntimeServiceStub,
    llm: LLMClient,
    catalog: Callable[[], Awaitable[ToolCatalog]],
    options: ChatOptions,
    event_json: Callable[[Any], dict[str, Any]],
) -> AsyncIterator[ChatEvent]:
    """Run one chat turn and yield its events (always ends with ``done``).

    Steps: memory lookup → (planner decision → [confirmation gate] → execute)*
    → reply, clarifying question, or confirmation request. See agent.py.
    """
    from . import agent

    loop = asyncio.get_running_loop()
    deadline = loop.time() + options.timeout_s
    turn_id = f"chat-{uuid.uuid4()}"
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
    if pending and agent.is_affirmative(last_user):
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
            "error": None, **extra,
        })

    async def say(text: str) -> AsyncIterator[ChatEvent]:
        yield ChatEvent("delta", {"content": text})
        yield ChatEvent("message", {"role": "assistant", "content": text})

    # 3. Discover before asking: the message needs a device nothing in memory can serve.
    if intents and agent.can_discover(cat) and not any(agent.devices_for(memory, i) for i in intents):
        plan = agent.discovery_plan(cat)
        plan_id, events = await _execute(stub, plan, {**base_labels, "chat.step": "discover"}, options,
                                         max(deadline - loop.time(), 0.1))
        plan_ids.append(plan_id)
        yield ChatEvent("plan", {
            "plan_id": plan_id, "step": 0, "attempts": 0, "auto": "discover",
            "tasks": [{"task_id": t.id, "service": t.service, "operation": t.operation,
                       "depends_on": t.depends_on} for t in plan.tasks],
        })
        async for ev in events:
            yield ChatEvent("task", event_json(ev))
        snapshot = await stub.GetPlan(runtime_pb2.GetPlanRequest(plan_id=plan_id), timeout=10)
        plan_state = plan_state_name(snapshot.state)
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

    def nudge(kind: str, note: str | None, step_no: int) -> bool:
        if note is None or kind in nudged:
            return False
        nudged.add(kind)
        steps.append({"step": step_no, "rejected": True, "note": note})
        return True

    for step_no in range(1, options.max_steps + 1):
        prompt = agent.build_turn_prompt(messages, memory, steps, cat, history_text, current, just_confirmed,
                                         use_devices)
        try:
            decision, plan, attempts = await asyncio.to_thread(
                agent.decide_turn, prompt, llm, cat, options.max_repairs)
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

        if decision.action == "clarify":
            text = decision.message.strip() or "Could you tell me a bit more about what you want?"
            if decision.options:
                text += "\n" + "\n".join(f"- {o}" for o in decision.options)
            async for ev in say(text):
                yield ev
            yield done("clarify", options=decision.options)
            return

        if decision.action == "reply":
            decision_message = decision.message.strip()
            break

        assert plan is not None
        agent.resolve_device_arguments(plan, cat, memory, steps, chosen_for)
        gate = agent.physical_gate(plan, cat, confirmed, memory, steps, physical_done)
        if gate.replan_note:
            steps.append({"step": step_no, "rejected": True, "note": gate.replan_note})
            continue
        if gate.question:
            yield ChatEvent("confirm", {"devices": gate.pending,
                                        "tasks": [t.model_dump() for t in plan.tasks]})
            async for ev in say(gate.question):
                yield ev
            yield done("confirm", pending_confirmation=gate.pending)
            return

        remaining = deadline - loop.time()
        plan_id, events = await _execute(stub, plan, {**base_labels, "chat.step": str(step_no)}, options,
                                         max(remaining, 0.1))
        plan_ids.append(plan_id)
        yield ChatEvent("plan", {
            "plan_id": plan_id, "step": step_no, "attempts": attempts,
            "tasks": [{"task_id": t.id, "service": t.service, "operation": t.operation,
                       "depends_on": t.depends_on} for t in plan.tasks],
        })
        async for ev in events:
            yield ChatEvent("task", event_json(ev))
        snapshot = await stub.GetPlan(runtime_pb2.GetPlanRequest(plan_id=plan_id), timeout=10)
        plan_state = plan_state_name(snapshot.state)
        if snapshot.state not in PLAN_TERMINAL:
            text = (f"This is taking a while, so I've left it running in the background (plan {plan_id}). "
                    f"Ask me again later, or follow it at /v1/plans/{plan_id}/events.")
            async for ev in say(text):
                yield ev
            yield done("running")
            return
        steps.append({"step": step_no, "plan_state": plan_state, "tasks": task_results(snapshot)})
        succeeded = {t.task_id for t in snapshot.tasks if task_state_name(t.state) == "SUCCEEDED"}
        physical_done |= {agent.physical_signature(t) for t in plan.tasks if t.id in succeeded}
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
        convo = reply_messages(messages, results, _overall_state(steps))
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
    yield ChatEvent("message", {"role": "assistant", "content": "".join(chunks)})
    yield done("reply")


def _overall_state(steps: list[dict[str, Any]]) -> str | None:
    """The last executed step decides the outcome (later steps may recover earlier failures)."""
    states = [s["plan_state"] for s in steps if s.get("plan_state")]
    return states[-1] if states else None
