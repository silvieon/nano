"""Scripted small model (``NANO_LLM_ADAPTER``) that looks at a server and restarts something on it."""

from __future__ import annotations

from step_planner import StepPlanner, _call

from nano_orchestrator.models import TurnDecision


class ServerPlanner(StepPlanner):
    decide = None  # it can take several steps

    def next_step(self, prompt: str, catalog) -> TurnDecision:
        message = prompt.rpartition("CURRENT USER MESSAGE")[2]
        if "YOU ARE A SUB-AGENT" in prompt:
            assert catalog.operation("servers", "status") and catalog.operation("servers", "run") is None
            return TurnDecision(action="reply", message="looked")
        if "have an agent" in message:
            return TurnDecision(action="reply", message="done") if '"agents.run"' in message else _call(
                "agents", "run", name="ops", goal="restart it on box")
        if "through the shell" in message and '"shell.run"' not in message:
            return _call("shell", "run", command="ssh me@box reboot")
        if '"servers.run"' in message:
            return TurnDecision(action="reply", message="It ran.")
        return _call("servers", "run", server="box", command="echo restarted")

    def generate_execution_graph(self, prompt: str):
        return _call("servers", "run", server="box", command="echo unseen").graph
