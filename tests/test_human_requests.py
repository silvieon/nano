from __future__ import annotations

import pytest

from nano_orchestrator.llm import JsonLLMClient
from nano_orchestrator.planning import plan_request
from support import ROOT

FIXTURES = ROOT / "tests" / "fixtures" / "scheduling"

CASES = [
    "01_parallel_research",
    "02_print_pipeline",
    "03_fanout_fanin",
]


@pytest.mark.parametrize("case", CASES)
def test_human_request_compiles_and_produces_scheduler_trace(
    case,
    capsys,
    run_scheduler,
):
    """Exercise the intended vertical slice using a deterministic LLM fixture.

    The .md file is the human-readable request. Its .json sidecar stands in for
    the schema-constrained LLM response until a real model adapter is connected.
    """
    prompt = (
        FIXTURES / f"{case}.md"
    ).read_text().strip()

    expected_llm_response = (
        FIXTURES / f"{case}.json"
    ).read_text()

    class FixtureLLM:
        def generate_execution_graph(self, _prompt):
            return JsonLLMClient().generate_execution_graph(
                expected_llm_response
            )

    result = plan_request(prompt, FixtureLLM())

    plan = result.plan

    result = run_scheduler(plan.model_dump_json())
    assert result.returncode == 0, result.stdout + result.stderr
    trace = result.stdout

    print(f"\n=== HUMAN REQUEST: {case} ===")
    print(prompt)

    print("\n=== RUST SCHEDULER TRACE ===")
    print(trace, end="")

    assert "=== nano scheduler ===" in trace
    assert "scheduler: plan complete" in trace
    assert "START" in trace
    assert "DONE" in trace

    captured = capsys.readouterr().out

    assert prompt in captured
    assert "RUST SCHEDULER TRACE" in captured
