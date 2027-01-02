"""Natural-language requests, each with a fixed model answer, run on the real runtime and tools.

The cases are in ``tests/fixtures/call_plane_e2e``; see the README there.
"""

from __future__ import annotations

import json

import pytest
from google.protobuf import json_format

import support
from harness import Cluster
from nano_orchestrator.llm import JsonLLMClient
from nano_orchestrator.planning import plan_request
from nano_orchestrator.runtime_client import plan_state_name, task_state_name

CORPUS = support.ROOT / "tests" / "fixtures" / "call_plane_e2e"
CASES = sorted(p.stem for p in CORPUS.glob("*.md") if p.stem != "README")


class FixtureLLM:
    def __init__(self, answer: str) -> None:
        self.answer, self.prompts = answer, []

    def generate_execution_graph(self, prompt: str):
        self.prompts.append(prompt)
        return JsonLLMClient().generate_execution_graph(self.answer)


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    if support.cargo() is None:
        pytest.skip("cargo is required to build nano-runtime")
    c = Cluster(tmp_path_factory.mktemp("corpus"))
    files = c.tmp / "files"
    files.mkdir()
    for name, text in {"inside.txt": "hello from corpus\n", "a.txt": "A\n", "b.txt": "B\n"}.items():
        (files / name).write_bytes(text.encode())
    try:
        c.add_daemon("filesystem", ["-m", "nano_fs"], env={"NANO_FS_ROOTS": f"workspace={files}"})
        c.add_daemon("web-search", ["-m", "nano_websearch"], env={"NANO_WEB_ALLOW_PRIVATE": "1"})
        c.start_runtime()
        yield c
    finally:
        c.stop()


@pytest.mark.parametrize("case", CASES)
def test_request_to_outcome(case, cluster):
    prompt = (CORPUS / f"{case}.md").read_text(encoding="utf-8").strip()
    expected = json.loads((CORPUS / f"{case}.expect.json").read_text(encoding="utf-8"))
    llm = FixtureLLM((CORPUS / f"{case}.json").read_text(encoding="utf-8"))
    plan = plan_request(prompt, llm).plan
    assert prompt and llm.prompts == [prompt], "the first answer is accepted as it is"

    with cluster.client() as client:
        snap = client.wait(client.submit(plan), timeout=30)
    got = {"plan": plan_state_name(snap.state), "tasks": {}}
    for task in snap.tasks:
        want = expected["tasks"].get(task.task_id, {})
        out = json_format.MessageToDict(task.output)
        got["tasks"][task.task_id] = {
            "state": task_state_name(task.state), "attempts": task.attempt,
            **({"error": task.error.code, "retryable": task.error.retryable} if task.error.code else {}),
            **({"output": {k: out.get(k) for k in want["output"]}} if "output" in want else {}),
        }
    assert got == expected, cluster.logs()
