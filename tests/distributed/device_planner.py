"""Scripted planner for the device workflow tests (``NANO_LLM_ADAPTER``).

Implements ``decide`` (multi-step turns) by following Nano's turn policy
mechanically, reading only what the orchestrator puts in the prompt:
KNOWN FROM MEMORY, the conversation, the current message and the results of
steps already run. It stands in for an LLM so the orchestration, memory,
discovery, confirmation gate and real daemons are tested deterministically.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

from nano_orchestrator.models import TurnDecision


def _section(prompt: str, title: str) -> str:
    start = prompt.find(title + "\n")
    if start < 0:
        return ""
    body = prompt[start + len(title) + 1:]
    end = re.search(r"\n\n[A-Z][A-Z ]{4,}\n", body)
    return (body[:end.start()] if end else body).strip()


def _json(text: str, default: Any) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return default


def _printers_from_memory(mem: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for d in mem.get("devices", []):
        data = d.get("data", {})
        if data.get("kind") == "printer":
            out.append({"name": d.get("title"), "model": data.get("model", ""),
                        "uri": data["protocols"][0]["uri"], "protocol": data["protocols"][0]["protocol"]})
    return out


def _printers_from_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """Printers identified in this turn, or None if no discovery ran yet."""
    for step in steps:
        for t in step.get("tasks", []):
            if t.get("tool") == "network.identify" and isinstance(t.get("output"), dict):
                return [{"name": d["name"], "model": d.get("model", ""), "uri": d["protocols"][0]["uri"],
                         "protocol": d["protocols"][0]["protocol"]}
                        for d in t["output"].get("devices", []) if d.get("kind") == "printer"]
    return None


def _printed(steps: list[dict[str, Any]]) -> dict[str, Any] | None:
    for step in steps:
        for t in step.get("tasks", []):
            if t.get("tool") == "printing.print":
                return t
    return None


DISCOVERY = {"version": 1, "nodes": [
    {"id": "discover", "service": "network", "operation": "discover", "arguments": {"ssdp": False}},
    {"id": "identify", "service": "network", "operation": "identify",
     "arguments": {"hosts": {"ref": "discover", "field": "hosts"}}, "depends_on": ["discover"]},
    {"id": "save", "service": "memory", "operation": "remember_many",
     "arguments": {"category": "devices", "entries": {"ref": "identify", "field": "devices"}},
     "depends_on": ["identify"]},
]}


class DevicePlanner:
    def decide(self, prompt: str) -> TurnDecision:
        mem = _json(_section(prompt, "KNOWN FROM MEMORY"), {})
        history = _section(prompt, "CONVERSATION SO FAR")
        current = _section(prompt, "CURRENT USER MESSAGE")
        steps = _json(_section(prompt, "STEPS ALREADY RUN THIS TURN"), [])
        if not isinstance(steps, list):
            steps = []

        request = current if "print" in current.lower() else next(
            (ln.split(": ", 1)[1] for ln in reversed(history.splitlines())
             if ln.startswith("user: ") and "print" in ln.lower()), "")
        if not request:
            return TurnDecision(action="reply", message="Hello! Ask me to print something.")

        done = _printed(steps)
        if done:
            ok = done["state"] == "SUCCEEDED"
            # Empty message: let the reply step write the answer from the results.
            return TurnDecision(action="reply", message="" if ok else "Printing failed.")

        found = _printers_from_steps(steps)
        printers = _printers_from_memory(mem) if found is None else found
        if not printers:
            if found is None:
                return TurnDecision(action="run", graph=DISCOVERY)
            return TurnDecision(action="reply", message="I looked on the network but found no printers.")

        confirmed = (_section(prompt, "JUST CONFIRMED BY THE USER").splitlines()[1:]
                     + _section(prompt, "DEVICE TO USE").splitlines()[1:])
        chosen = [p for p in printers if p["uri"] in confirmed]
        if not chosen:
            words = set(re.findall(r"[a-z0-9]+", current.lower())) - {"the", "one", "printer", "on", "print"}
            chosen = [p for p in printers
                      if words & set(re.findall(r"[a-z0-9]+", f"{p['name']} {p['model']} {p['protocol']}".lower()))]
        if len(printers) > 1 and len(chosen) != 1:
            return TurnDecision(action="clarify", message="I found more than one printer. Which one should I use?",
                                options=[f"{p['name']} ({p['uri']})" for p in printers])
        target = chosen[0] if len(chosen) == 1 else printers[0]
        m = re.search(r"['\"]([^'\"]+)['\"]", request)
        content = m.group(1) if m else "Test page from Nano"
        return TurnDecision(action="run", graph={"version": 1, "nodes": [
            {"id": "print", "service": "printing", "operation": "print",
             "arguments": {"printer": target["uri"], "content": content, "job_name": "nano-test"}},
        ]})

    def generate_execution_graph(self, prompt: str):  # pragma: no cover - not used with decide
        raise NotImplementedError

    def chat(self, messages: list[dict[str, str]], *, stream: bool = False) -> str | Iterator[str]:
        results = next((m["content"] for m in messages if m["content"].startswith("TASK RESULTS")), "")
        data = _json(results.removeprefix("TASK RESULTS\n"), {"tasks": []})
        printed = [t for t in data["tasks"] if t["tool"] == "printing.print"]
        if printed and printed[-1]["state"] == "SUCCEEDED":
            text = f"Printed on {printed[-1]['output']['printer']}."
        else:
            text = "Done: " + ", ".join(f"{t['tool']}={t['state']}" for t in data["tasks"])
        return iter([text]) if stream else text
