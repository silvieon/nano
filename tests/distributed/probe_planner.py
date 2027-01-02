"""Deterministic LLM adapters for API tests (``NANO_LLM_ADAPTER``).

``ProbePlanner`` plans for the probe daemon without a model:

* ``"hello"``         → no tools (empty graph): a conversational turn
* ``"bogus"``         → an operation that does not exist (planning fails)
* ``"slow"``          → a 5 s sleep (used to test chat timeouts)
* anything else       → ``probe.sleep`` then ``probe.whoami``

It also implements ``chat`` (streaming), replying with a fixed text built
from the task results so tests can check what the reply step was given.
``ProbePlannerNoChat`` has no ``chat`` method: the API must fall back to a
deterministic summary.
"""

from __future__ import annotations

import json
from collections.abc import Iterator

from nano_orchestrator.models import ExecutionGraph

MARKER = "CURRENT USER MESSAGE\n\n"


def _current_message(prompt: str) -> str:
    if MARKER in prompt:
        return prompt.split(MARKER, 1)[1].split("\n", 1)[0]
    return prompt


class ProbePlannerNoChat:
    def generate_execution_graph(self, prompt: str) -> ExecutionGraph:
        message = _current_message(prompt)
        if "hello" in message:
            nodes = []
        elif "bogus" in message:
            nodes = [{"id": "x", "service": "probe", "operation": "does_not_exist", "arguments": {}}]
        elif "slow" in message:
            nodes = [{"id": "nap", "service": "probe", "operation": "sleep", "arguments": {"seconds": 5}}]
        else:
            nodes = [
                {"id": "first", "service": "probe", "operation": "sleep",
                 "arguments": {"seconds": 0.3, "key": "k1", "echo": "hello"}},
                {"id": "second", "service": "probe", "operation": "whoami",
                 "arguments": {"key": "k1"}, "depends_on": ["first"]},
            ]
        return ExecutionGraph.model_validate({"version": 1, "nodes": nodes})


class ProbePlanner(ProbePlannerNoChat):
    def chat(self, messages: list[dict[str, str]], *, stream: bool = False) -> str | Iterator[str]:
        results = next((m["content"] for m in messages if m["content"].startswith("TASK RESULTS")), None)
        last_user = next(m["content"] for m in reversed(messages) if m["role"] == "user")
        if results is None:
            text = f"Hi! You said: {last_user}"
        else:
            data = json.loads(results.removeprefix("TASK RESULTS\n"))
            done = ", ".join(f"{t['task']}={t['state']}" for t in data["tasks"])
            text = f"Plan {data['plan_state']}: {done}."
        if not stream:
            return text
        return iter(text.split(" ")[i] + (" " if i < len(text.split(" ")) - 1 else "")
                    for i in range(len(text.split(" "))))
