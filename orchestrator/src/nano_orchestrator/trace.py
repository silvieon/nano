"""Recording what every layer does, as the typed objects they exchange (``contracts.Action``).

The orchestrator's actions of a chat turn are kept by the memory daemon
(``memory.trace_add``), which all ``nano-api`` replicas share. Those of a
sub-agent are progress events of its own ``agents.run`` task, so the runtime
keeps them. ``GET /v1/activity`` joins the two with the state of the plans.

Recording never gets in the way of the work: whatever fails here is dropped.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable, Iterable
from typing import Any

from pydantic import BaseModel, ValidationError

from .contracts import Action, Refusal
from .models import RuntimePlan, RuntimeTask

log = logging.getLogger("nano.trace")

PHASE = "action"  # of the progress events that carry an Action
MAX_BYTES = 48_000


def clipped(value: Any, limit: int) -> Any:
    """``value`` with long texts cut, and the cut said."""
    if isinstance(value, str):
        return value if len(value) <= limit else f"{value[:limit]}… ({len(value)} characters)"
    if isinstance(value, dict):
        return {k: clipped(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [clipped(v, limit) for v in value]
    return value


def fitted(value: dict[str, Any], limits: Iterable[int] = (6_000, 1_000, 200, 40)) -> dict[str, Any]:
    out = value
    for limit in limits:
        out = clipped(value, limit)
        if len(json.dumps(out, ensure_ascii=False, default=str).encode()) <= MAX_BYTES:
            return out
    return {"omitted": "too large to keep"}


def on_loop(loop: asyncio.AbstractEventLoop, take: Callable[[Action], None]) -> Callable[[Action], None]:
    """``take``, always run on ``loop``: at once when already there, so that nothing arrives after the end."""
    def send(action: Action) -> None:
        try:
            here = asyncio.get_running_loop() is loop
        except RuntimeError:  # a thread that waits for the model
            here = False
        if here:
            take(action)
        else:
            loop.call_soon_threadsafe(take, action)
    return send


class Tracer:
    """Hands each action to ``send``, which must be safe to call from any thread."""

    def __init__(self, run: str, actor: str, send: Callable[[Action], None], agent: str = "") -> None:
        self.run, self.actor, self.agent, self._send = run, actor, agent, send

    def record(self, contract: BaseModel | str, payload: dict[str, Any] | None = None, *, actor: str = "",
               problems: Iterable[Any] = (), refused: bool = False, model: str = "", seconds: float = 0,
               plan_id: str = "") -> None:
        """``contract`` is the object itself, or the name of what should have come with ``payload`` as it did."""
        try:
            found = [Refusal(code=str(p.code), message=clipped(p.message, 600), item=getattr(p, "item", "")
                             or getattr(p, "node_id", "") or "") for p in problems]
            self._send(Action(
                id=uuid.uuid4().hex, at_unix_ms=int(time.time() * 1000), run=self.run, actor=actor or self.actor,
                agent=self.agent, contract=contract if isinstance(contract, str) else type(contract).__name__,
                status="refused" if refused or found else "accepted",
                payload=fitted(payload if isinstance(contract, str) else contract.model_dump(mode="json")),
                problems=found, model=model, seconds=round(seconds, 2), plan_id=plan_id))
        except Exception:  # noqa: BLE001
            log.warning("an action was not recorded", exc_info=True)


def read(texts: Iterable[str]) -> list[Action]:
    """Stored actions; what does not satisfy the contract is left out."""
    out = []
    for text in texts:
        try:
            out.append(Action.model_validate_json(text))
        except ValidationError:
            log.warning("a stored action does not satisfy its contract")
    return out


def add_plan(run: str, source: str, request: str, actions: list[Action], done: bool) -> RuntimePlan:
    # As text: numbers in a protobuf Struct are all floats.
    return RuntimePlan(tasks=[RuntimeTask(id="trace", service="memory", operation="trace_add", timeout_ms=10_000, arguments={
        "run": run, "source": source, "request": request, "done": done,
        "actions": [{"id": a.id, "at": a.at_unix_ms, "json": a.model_dump_json()}
                    for a in actions]})])


def get_plan(run: str) -> RuntimePlan:
    return RuntimePlan(tasks=[RuntimeTask(id="trace", service="memory", operation="trace_get", timeout_ms=10_000,
                                          arguments={"run": run})])


def list_plan(limit: int) -> RuntimePlan:
    return RuntimePlan(tasks=[RuntimeTask(id="trace", service="memory", operation="trace_list", timeout_ms=10_000,
                                          arguments={"limit": limit})])
