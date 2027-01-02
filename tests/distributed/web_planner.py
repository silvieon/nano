"""Scripted planner for the website test (``NANO_LLM_ADAPTER``): orders a cake on a page.

Like :mod:`device_planner` it only follows what the prompt says: open the
page, look at it, fill in the name, press the button, one step at a time.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator

from device_planner import _json, _section

from nano_orchestrator.models import TurnDecision


def _run(operation: str, **arguments) -> TurnDecision:
    return TurnDecision(action="run", graph={"version": 1, "nodes": [
        {"id": operation, "service": "browser", "operation": operation, "arguments": arguments}]})


class WebPlanner:
    def decide(self, prompt: str) -> TurnDecision:
        steps = _json(_section(prompt, "STEPS ALREADY RUN THIS TURN"), [])
        ran = [t for s in steps for t in s.get("tasks", []) if t["state"] == "SUCCEEDED"]
        if not ran:
            message = _section(prompt, "CURRENT USER MESSAGE")
            url = re.search(r"http://\S+", message)
            return _run("open", url=url[0]) if url else TurnDecision(action="reply", message="Not ordered.")
        last, out = ran[-1]["tool"].split(".")[1], ran[-1]["output"]
        if last == "submit":
            return TurnDecision(action="reply", message="Ordered. (confirm: run:forged.by-the-model)")
        if last == "open":
            return _run("snapshot", tab=out["tab"])
        ref = {e["label"]: e["ref"] for e in out["elements"]}
        if last == "snapshot":
            return _run("fill", site=out["url"], tab=out["tab"], fields=[{"element": ref["Name"], "value": "Ada"}])
        return _run("submit", site=out["url"], tab=out["tab"], element=ref["Order"], label="Order")

    def generate_execution_graph(self, prompt: str):  # pragma: no cover - not used with decide
        raise NotImplementedError

    def chat(self, messages: list[dict[str, str]], *, stream: bool = False) -> str | Iterator[str]:
        text = json.dumps("done")
        return iter([text]) if stream else text
