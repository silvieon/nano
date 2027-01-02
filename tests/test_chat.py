"""Chat helpers: message normalization, planner context, reply inputs."""

from __future__ import annotations

import json

from nano_orchestrator.chat import (
    build_planning_request,
    fallback_reply,
    normalize_messages,
    reply_messages,
)
from nano_orchestrator.models import ExecutionGraph
from nano_orchestrator.validation import validate_execution_graph


def test_normalize_openai_style_messages():
    msgs = normalize_messages([
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": [{"type": "text", "text": "hi "}, {"type": "image_url"},
                                     {"type": "text", "text": "there"}]},
        {"role": "tool", "content": "ignored"},
        {"role": "assistant", "content": None},
    ])
    assert msgs == [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hi there"},
        {"role": "assistant", "content": "None"},
    ]


def test_planning_request_puts_history_before_current_message():
    req = build_planning_request([
        {"role": "system", "content": "secret system prompt"},
        {"role": "user", "content": "save notes to a.txt"},
        {"role": "assistant", "content": "Saved."},
        {"role": "user", "content": "now read it back"},
    ])
    assert req.index("CONVERSATION SO FAR") < req.index("CURRENT USER MESSAGE\n\nnow read it back")
    assert "user: save notes to a.txt" in req and "assistant: Saved." in req
    assert "secret system prompt" not in req
    assert 'empty "nodes" list' in req


def test_planning_request_without_history():
    req = build_planning_request([{"role": "user", "content": "hello"}])
    assert "CONVERSATION SO FAR" not in req
    assert req.startswith("CURRENT USER MESSAGE\n\nhello")


def test_history_is_bounded():
    many = [{"role": "user" if i % 2 == 0 else "assistant", "content": "x" * 2000} for i in range(40)]
    many.append({"role": "user", "content": "final"})
    req = build_planning_request(many)
    assert len(req) < 20_000 and "final" in req


def test_reply_messages_carry_results_after_conversation():
    results = [{"task": "a", "tool": "fs.read", "state": "SUCCEEDED", "output": {"content": "x" * 10_000}}]
    msgs = reply_messages([{"role": "user", "content": "read a"}], results, "SUCCEEDED")
    assert msgs[0]["role"] == "system" and msgs[1] == {"role": "user", "content": "read a"}
    assert msgs[-1]["content"].startswith("TASK RESULTS")
    payload = json.loads(msgs[-1]["content"].removeprefix("TASK RESULTS\n"))
    assert payload["plan_state"] == "SUCCEEDED"

    conversational = reply_messages([{"role": "user", "content": "hi"}], [], None)
    assert all(not m["content"].startswith("TASK RESULTS") for m in conversational)


def test_fallback_reply_lists_outcomes():
    text = fallback_reply("FAILED", [
        {"task": "a", "tool": "fs.read", "state": "SUCCEEDED", "output": {"n": 1}},
        {"task": "b", "tool": "fs.write", "state": "FAILED", "error": {"code": "DENIED", "message": "read-only"}},
    ], "p1")
    assert text.splitlines()[0] == "Plan p1 failed."
    assert "a (fs.read): succeeded" in text and "read-only" in text
    assert fallback_reply(None, [], None) == "No tools were needed for that message."


def test_empty_graph_is_valid_only_when_allowed():
    graph = ExecutionGraph(version=1, nodes=[])
    assert validate_execution_graph(graph).status == "fail"
    assert validate_execution_graph(graph, allow_empty=True).status == "pass"
    assert validate_execution_graph(ExecutionGraph(version=2, nodes=[]), allow_empty=True).status == "fail"


def test_outcome_note_reports_unfinished_work():
    from nano_orchestrator.chat import outcome_note

    results = [
        {"task": "w", "tool": "filesystem.write", "state": "FAILED",
         "error": {"code": "INVALID_INPUT", "message": "bad mode"}},
        {"task": "r", "tool": "filesystem.read", "state": "SKIPPED"},
        {"task": "ok", "tool": "document.compose", "state": "SUCCEEDED"},
    ]
    note = outcome_note("FAILED", results)
    assert "Not completed (plan failed)" in note
    assert "- w (filesystem.write) failed: bad mode" in note
    assert "- r (filesystem.read) skipped: an earlier step did not succeed" in note
    assert "ok" not in note.split("Not completed")[1].replace("(plan", "")
    assert outcome_note("SUCCEEDED", results) == ""
    assert outcome_note(None, []) == ""
