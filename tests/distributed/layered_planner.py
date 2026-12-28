"""Scripted small model with roles (``NANO_LLM_ADAPTER``): researches, writes something wrong, is corrected.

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
            return json.dumps({"kinds": ["make"]})
        if role == "researcher" and "queries" in schema["properties"]:
            return json.dumps({"needed": True, "queries": ["otters"]})
        if role == "researcher":
            line = next(ln for ln in asked.splitlines() if "five minutes" in ln)
            return json.dumps({"keep": [line.partition(":")[0]]})
        if role == "writer":
            assert "n1: Sea otters" in asked or "NUMBER_NOT_IN_NOTES" in asked
            return f"Sea otters dive for {'five' if 'NUMBER_NOT_IN_NOTES' in asked else 'eight'} minutes."
        # The reviewer is wrong about the number. The code is not.
        return json.dumps({"judgements": {s: {"note": "n1", "verdict": "supported"}
                                          for s in schema["properties"]["judgements"]["properties"]}})
