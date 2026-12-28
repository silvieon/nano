"""Scripted small model (``NANO_LLM_ADAPTER``): one tool call at a time, with typical mistakes.

As the sub-agent it first passes off a file of another job as its result, then
does the job, and would go on for ever if nobody stopped it.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

from nano_orchestrator.models import TurnDecision
from nano_orchestrator.usage import Meter

COPY = "Copy-Item {} {}" if os.name == "nt" else "cp {} {}"


def _call(service: str, operation: str, **arguments) -> TurnDecision:
    return TurnDecision(action="run", graph={"version": 1, "nodes": [
        {"id": "step", "service": service, "operation": operation, "arguments": arguments}]})


class StepPlanner:
    one_step = True
    meter: Meter | None = None

    def next_step(self, prompt: str, catalog) -> TurnDecision:
        if "YOU ARE A SUB-AGENT" not in prompt:
            return _call("agents", "run", name="notes", goal="Make the note", files=["note.txt"])
        assert catalog.operation("agents", "run") is None and "RIGHT NOW" in prompt
        if "belongs to another job" not in prompt:
            return _call("shell", "run", command=COPY.format("old.txt", "note.txt"))
        if "source.txt" not in prompt.partition("RIGHT NOW")[2].partition("Not done yet")[0]:
            return _call("filesystem", "write", path="source.txt", content="about otters")
        return _call("shell", "run", command=COPY.format("source.txt", "note.txt"))

    def generate_execution_graph(self, prompt: str):  # pragma: no cover - not used with next_step
        raise NotImplementedError

    def chat(self, messages: list[dict[str, str]], *, stream: bool = False) -> str | Iterator[str]:
        return iter(["as an AI I cannot create files"]) if stream else "as an AI I cannot create files"
