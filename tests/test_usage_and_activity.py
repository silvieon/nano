"""Counting model calls, and reading the sub-agent tree off the plan list."""

from __future__ import annotations

from nano_orchestrator import activity, contracts, trace
from nano_orchestrator.models import TurnDecision
from nano_orchestrator.usage import Meter, metered


def test_meter_counts_per_model_and_since():
    m = Meter()
    m.add("a", {"prompt_tokens": 10, "completion_tokens": 2}, 1.5)
    before = m.rows()
    m.add("a", {"prompt_tokens": 5, "completion_tokens": None}, 0.5)
    m.add("b", None)
    assert m.totals() == {"calls": 3, "input_tokens": 15, "output_tokens": 2, "seconds": 2.0}
    assert m.rows(before) == [
        {"model": "a", "calls": 1, "input_tokens": 5, "output_tokens": 0, "seconds": 0.5},
        {"model": "b", "calls": 1, "input_tokens": 0, "output_tokens": 0, "seconds": 0}]


def test_metered_copies_the_shared_client():
    class Client:
        meter = None

    shared, meter = Client(), Meter()
    assert metered(shared, meter).meter is meter and shared.meter is None
    bare = object()
    assert metered(bare, meter) is bare


def _plan(plan_id, labels, tasks, state="RUNNING", at=1):
    return {"plan_id": plan_id, "labels": labels, "state": state, "created_unix_ms": at, "updated_unix_ms": at + 5,
            "tasks": [{"error": None, "output": None, "object_key": "", "state": state, **t} for t in tasks]}


def test_agents_are_grouped_with_their_steps():
    run = {"task_id": "a", "service": "agents", "operation": "run", "object_key": "tex"}
    shell = {"task_id": "s", "service": "shell", "operation": "run"}
    plans = [
        _plan("p1", {"source": "chat", "request": "make a pdf"}, [run, {**run, "task_id": "b", "object_key": "two"}]),
        _plan("c2", {"source": "agent", "parent_task": "p1/a", "what": "second", "tokens": "90"}, [shell], at=9),
        _plan("c1", {"source": "agent", "parent_task": "p1/a", "goal": "install TeX", "tokens": "40"},
              [{**shell, "error": {"code": "X", "message": ""}}], "FAILED", at=5),
        _plan("s1", {"source": "schedule", "schedule": "news", "request": "news"}, [
            {**run, "output": {"name": "news", "status": "needs_input", "report": "r",
                               "usage": {"input_tokens": 7, "output_tokens": 1}}}], "SUCCEEDED", at=20),
        _plan("x", {"source": "usage"}, [shell]),
    ]
    news, *others = activity.agents(plans)
    assert (news["source"], news["status"], news["tokens"], news["report"]) == ("schedule", "needs_input", 8, "r")
    tex = next(a for a in others if a["name"] == "tex")
    assert tex["goal"] == "install TeX" and tex["tokens"] == 90 and tex["updated_unix_ms"] == 14
    assert [s["what"] for s in tex["steps"]] == ["shell.run", "second"] and tex["steps"][0]["errors"] == ["X"]
    assert next(a for a in others if a["name"] == "two")["steps"] == []


def test_every_handoff_has_a_place_in_the_record():
    for name in contracts.ContractName.__args__:
        assert name in ("TurnDecision", "RuntimePlan") or issubclass(getattr(contracts, name), contracts.Contract), name


def test_actions_are_typed_and_bounded():
    taken: list[contracts.Action] = []
    t = trace.Tracer("p/a", "agent", taken.append, "tex")
    t.record(TurnDecision(action="reply", message="done"), model="m", seconds=1.234)
    t.record("Review", {"raw": "x" * 500_000}, actor="reviewer",
             problems=[contracts.Problem(code=contracts.HandoffCode.OUTPUT_INVALID, message="not JSON")])
    t.record("Poem", {})  # no such contract: dropped, and nothing breaks
    first, second = taken
    assert (first.actor, first.agent, first.contract, first.status, first.seconds) == ("agent", "tex", "TurnDecision", "accepted", 1.23)
    assert second.status == "refused" and second.problems[0].code == "OUTPUT_INVALID"
    assert len(second.model_dump_json()) < trace.MAX_BYTES and "(500000 characters)" in second.payload["raw"]
    assert trace.read([first.model_dump_json(), '{"id": "x"}', "nonsense"]) == [first]
    assert [a["id"] for a in activity.ordered([first, second, first])] == [first.id, second.id]


def test_runs_are_turns_and_agents_nobody_asked_for_in_a_chat():
    run = {"task_id": "a", "service": "agents", "operation": "run"}
    turns = [{"run": r, "source": "chat", "request": r, "created": 1, "updated": u, "done": d}
             for r, u, d in (("chat-1", 1, 1), ("chat-2", 1, 0), ("chat-3", 1, 0), ("chat-4", 990, 0))]
    plans = [_plan("p1", {"source": "chat", "chat.turn": "chat-2"}, [run]),
             _plan("s1", {"source": "schedule", "schedule": "news"}, [run], "SUCCEEDED", at=9000),
             _plan("x", {"source": "api"}, [{**run, "service": "shell"}])]
    found = activity.runs(turns, plans, now=1000)
    assert [(r["id"], r["state"]) for r in found] == [
        ("s1", "SUCCEEDED"), ("chat-1", "SUCCEEDED"), ("chat-2", "RUNNING"), ("chat-3", "CUT_OFF"), ("chat-4", "RUNNING")]
