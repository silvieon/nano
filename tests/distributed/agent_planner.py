"""Scripted planner for the sub-agent tests (``NANO_LLM_ADAPTER``).

Plays both roles from what the prompt says, like :mod:`device_planner`: the
main planner, which hands a job it has no tool for to a sub-agent (or repeats
a remembered procedure), and the sub-agent, which installs a program into the
space. Its first attempt "forgets" half of the job, so only the verify
command can notice.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator

from device_planner import _section

from nano_orchestrator.models import TurnDecision
from nano_orchestrator.usage import Meter

WIN = os.name == "nt"
# The program "missing" on this machine: prints whatever greet.txt says.
INSTALL = (
    r'''New-Item -ItemType Directory -Force "$env:NANO_SPACE\opt\greeter" | Out-Null
Set-Content -Encoding ascii "$env:NANO_SPACE\opt\greeter\greeter.cmd" "@echo hello from %~dp0"
Add-Content -Encoding ascii "$env:NANO_SPACE\paths.txt" "opt\greeter"''' if WIN else
    '''mkdir -p "$NANO_SPACE/opt/greeter"
printf '#!/bin/sh\\necho hello from $0\\n' > "$NANO_SPACE/opt/greeter/greeter"
chmod +x "$NANO_SPACE/opt/greeter/greeter"; echo opt/greeter >> "$NANO_SPACE/paths.txt"''')
USE = "greeter | Out-File -Encoding ascii greeting.txt" if WIN else "greeter > greeting.txt"
VERIFY = ("Test-Path greeting.txt" if WIN else "grep -q hello greeting.txt")
SLEEP = "Start-Sleep 60" if WIN else "sleep 60"


def _run(command: str) -> TurnDecision:
    return TurnDecision(action="run", graph={"version": 1, "nodes": [
        {"id": "cmd", "service": "shell", "operation": "run", "arguments": {"command": command}}]})


class AgentPlanner:
    meter: Meter | None = None

    def decide(self, prompt: str) -> TurnDecision:
        if self.meter:
            self.meter.add("scripted", {"prompt_tokens": 1200, "completion_tokens": 300}, 0.5)
        ran = _section(prompt, "STEPS ALREADY RUN THIS TURN").startswith("[{")
        if "YOU ARE A SUB-AGENT" in prompt:
            if "sleep forever" in prompt:
                return _run(SLEEP)
            if ran:
                return TurnDecision(action="reply", message="Installed greeter in $NANO_SPACE/opt/greeter.")
            return _run(USE if "The job is not done yet" in prompt else INSTALL)
        if ran:
            return TurnDecision(action="reply", message="Done, see greeting.txt.")
        if "How to: greeter" in _section(prompt, "KNOWN FROM MEMORY"):
            return _run(USE)
        return TurnDecision(action="run", graph={"version": 1, "nodes": [
            {"id": "learn", "service": "agents", "operation": "run", "arguments": {
                "name": "greeter", "goal": "Write a greeting to greeting.txt with greeter", "verify": VERIFY}}]})

    def generate_execution_graph(self, prompt: str):  # pragma: no cover - not used with decide
        raise NotImplementedError

    def chat(self, messages: list[dict[str, str]], *, stream: bool = False) -> str | Iterator[str]:
        text = json.dumps("done")
        return iter([text]) if stream else text
