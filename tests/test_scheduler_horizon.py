import json

import pytest

from nano_orchestrator.compiler import compile_execution_graph
from nano_orchestrator.llm import JsonLLMClient
from support import ROOT

FIXTURES = ROOT / "tests" / "fixtures" / "scheduling"


SUPPORTED_NOW = {
    "01_basic/sequential_chain",
    "01_basic/wide_parallel",
    "03_failures/failure_propagation",
    "04_retries/retry_once",
    "04_retries/retry_exhaustion",
    "06_time/deadline_chain",
    "08_resources/concurrency_limit",
    "08_resources/deduplicate_shared_work",
    "09_artifacts/multi_artifact",
}


FUTURE_BEHAVIOR = {
    # Dependency policies beyond "all upstream succeeded".
    "02_dependencies/required_optional",
    "02_dependencies/any_of",
    "03_failures/branch_failure",
    # Fallback edges ("run X only if Y failed") need conditional edges.
    "05_recovery/fallback_after_retry",
    "05_recovery/fallback_failure",
    "06_time/timeout_fallback",
    # Control-plane behaviour is exercised through nano-runtime and the
    # daemon SDK (see tests/distributed and tests/daemons); these fixtures
    # need a plan-level control script to be expressed via the CLI.
    "07_control/cancellation_propagation",
    "07_control/pause_resume",
    "09_artifacts/artifact_validation",
    "10_agentic/discovered_fact_replan",
    "10_agentic/mid_execution_replan",
}


def all_cases():
    for md in sorted(FIXTURES.glob("[0-9][0-9]_*/**/*.md")):
        if md.name == "README.md":
            continue
        yield md.relative_to(FIXTURES).with_suffix("").as_posix()


def load_plan(case: str):
    response = (FIXTURES / f"{case}.json").read_text()
    graph = JsonLLMClient().generate_execution_graph(response)
    return compile_execution_graph(graph)


@pytest.mark.parametrize("case", list(all_cases()))
def test_horizon_fixture_is_valid_execution_graph(case):
    assert (FIXTURES / f"{case}.json").is_file(), f"missing JSON sidecar for {case}"
    plan = load_plan(case)
    assert plan.version == 1
    assert plan.tasks


def test_every_fixture_is_classified_exactly_once():
    cases = set(all_cases())
    assert SUPPORTED_NOW.isdisjoint(FUTURE_BEHAVIOR)
    assert cases == SUPPORTED_NOW | FUTURE_BEHAVIOR


@pytest.mark.parametrize("case", sorted(SUPPORTED_NOW))
def test_supported_fixture_reaches_a_terminal_plan_state(case, run_scheduler):
    result = run_scheduler(load_plan(case).model_dump_json(), "--sim-delay-ms", "5")
    trace = result.stdout
    assert "=== nano scheduler ===" in trace
    assert (
        "scheduler: plan complete" in trace
        or "scheduler: plan failed" in trace
    ), trace + result.stderr


def test_retry_once_transitions_ready_running_retry_and_success(run_scheduler):
    result = run_scheduler(load_plan("04_retries/retry_once").model_dump_json())
    assert result.returncode == 0, result.stderr
    trace = result.stdout

    assert "READY    status" in trace
    assert "START    status" in trace
    assert "ATTEMPT  status  #1" in trace
    assert "FAIL     status  attempt=1 class=transient" in trace
    assert "RETRY    status  next_attempt=2" in trace
    assert "ATTEMPT  status  #2" in trace
    assert "DONE     status" in trace
    assert "READY    save" in trace
    assert "DONE     save" in trace
    assert "scheduler: plan complete" in trace


def test_retry_exhaustion_fails_plan_after_retry_budget(run_scheduler):
    result = run_scheduler(load_plan("04_retries/retry_exhaustion").model_dump_json())
    assert result.returncode != 0
    trace = result.stdout

    assert "ATTEMPT  status  #1" in trace
    assert "ATTEMPT  status  #2" in trace
    assert "ATTEMPT  status  #3" in trace
    assert trace.count("RETRY    status") == 2
    assert "FAILED   status" in trace
    assert "SKIPPED  save" in trace
    assert "scheduler: plan failed" in trace
    assert "READY    save" not in trace


def test_failure_propagates_only_to_downstream_tasks(run_scheduler):
    result = run_scheduler(
        load_plan("03_failures/failure_propagation").model_dump_json(),
        "--json",
    )
    assert result.returncode == 1
    events = [json.loads(line) for line in result.stdout.splitlines()]
    by_task = {}
    for e in events:
        if "task_id" in e:
            by_task.setdefault(e["task_id"], []).append(e["event"])

    assert "succeeded" in by_task["find-stl"]
    assert "failed" in by_task["verify-stl"]
    # Permanent failure: exactly one attempt, no retries.
    assert by_task["verify-stl"].count("started") == 1
    assert by_task["upload"] == ["skipped"]
    assert by_task["start-print"] == ["skipped"]
    assert events[-1] == {"event": "plan_finished", "state": "failed"}


def test_concurrency_limit_is_enforced_per_service(run_scheduler):
    plan = load_plan("08_resources/concurrency_limit").model_dump_json()
    result = run_scheduler(
        plan, "--json", "--service-limit", "web-search=2", "--sim-delay-ms", "30"
    )
    events = [json.loads(line) for line in result.stdout.splitlines()]

    running = peak = 0
    for e in events:
        if e.get("event") == "started":
            running += 1
            peak = max(peak, running)
        elif e.get("event") in {"succeeded", "attempt_failed"}:
            running -= 1
    assert peak <= 2
    # search-4 fails permanently, so reconcile must be skipped.
    assert {"event": "skipped", "task_id": "reconcile"} in [
        {k: e[k] for k in ("event", "task_id")} for e in events if e.get("event") == "skipped"
    ]


def test_shared_inputs_run_once_and_feed_both_reports(run_scheduler):
    result = run_scheduler(
        load_plan("08_resources/deduplicate_shared_work").model_dump_json(), "--json"
    )
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    starts = [e["task_id"] for e in events if e.get("event") == "started"]
    for shared in ("status", "version", "config"):
        assert starts.count(shared) == 1
    assert {"health-report", "readiness-report"} <= set(starts)


@pytest.mark.parametrize("case", sorted(FUTURE_BEHAVIOR))
def test_future_scheduler_behavior_is_explicitly_tracked(case):
    """Valid plan fixtures whose advanced semantics are not implemented yet."""
    pytest.xfail(f"future scheduler semantics: {case}")
