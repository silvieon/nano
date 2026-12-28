"""Counting model calls, and reading the sub-agent tree off the plan list."""

from __future__ import annotations

from nano_orchestrator import activity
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
