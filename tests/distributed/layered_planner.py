"""Scripted small model with roles (``NANO_LLM_ADAPTER``): researches, and writes sentences its source does not have.

Every role answers through the same contracts as a real model (layers.py).
"""

from __future__ import annotations

import json
from typing import Any

from step_planner import StepPlanner, _call

from nano_orchestrator import layers, steps
from nano_orchestrator.models import TurnDecision


class LayeredPlanner(StepPlanner):
    layered = True
    decide = None  # it can take several steps
    desk: layers.Desk | None = None
    trace = None

    def next_step(self, prompt: str, catalog) -> TurnDecision:
        if "YOU ARE A SUB-AGENT" not in prompt:
            assert catalog.operation("web-search", "search") is None, "the router chose the tools for making files"
            return _call("agents", "run", name="page", goal="Write about otters in otters.md", files=["otters.md"])
        if "All files to produce are there" in prompt:
            return TurnDecision(action="reply", message="Written.")
        messages = [{"role": "system", "content": steps.WRITER}, {"role": "user", "content": "Write otters.md"}]
        text = layers.write(self, messages, "otters.md", str.strip, lambda t: "", self.desk, 500)
        return _call("filesystem", "write", path="otters.md", content=text)

    def complete(self, role: str, messages: list[dict[str, str]], *, max_tokens: int, temperature: float = 0.1,
                 schema: dict[str, Any] | None = None) -> str:
        asked = messages[-1]["content"]
        if role == "router":
            return json.dumps({"kinds": ["web" if "how long" in asked.lower() else "make"]})
        if role == "researcher" and "queries" in schema["properties"]:
            return json.dumps({"needed": True, "queries": ["otters"]})
        if role == "researcher":
            line = next(ln for ln in asked.splitlines() if "five minutes" in ln)
            return json.dumps({"keep": [line.partition(":")[0]]})
        assert role == "writer" and "n1: Sea otters" in asked
        true, wrong, made_up = ({"text": t, "notes": ["n1"]} for t in (
            "Sea otters can dive for five minutes.", "Sea otters can dive for eight minutes.",
            "Otters are related to a fishing cat."))
        if "sections" not in schema["properties"]:
            return json.dumps({"sentences": [true, wrong]})
        return json.dumps({"title": "Otters", "sections": [{"heading": "Diving", "sentences": [true, wrong, made_up]}]})
