from __future__ import annotations

import pytest
from pydantic import ValidationError

from nano_orchestrator.agent import gave_up_note
from nano_orchestrator.catalog import ToolCatalog
from nano_orchestrator.graph_utils import find_cycle_members, iter_refs
from nano_orchestrator.models import ExecutionGraph, RuntimePlan, RuntimeTask, TurnDecision
from nano_orchestrator.planning import plan_request
from nano_orchestrator.validation import ValidationCode, validate_execution_graph

CATALOG = ToolCatalog.from_dict(
    {
        "services": {
            "filesystem": {
                "operations": {
                    "read": {
                        "description": "Read a file",
                        "input_schema": {
                            "type": "object",
                            "required": ["path"],
                            "properties": {"path": {"type": "string"}},
                        },
                    },
                    "write": {
                        "description": "Write a file",
                        "input_schema": {
                            "required": ["path", "content"],
                            "properties": {
                                "path": {"type": "string"},
                                "content": {"type": "string"},
                            },
                        },
                    },
                }
            },
            "pronsole": {
                "operations": {
                    "print": {
                        "long_running": True,
                        "object_key_argument": "printer",
                        "input_schema": {"properties": {"printer": {"type": "string"}}},
                    }
                }
            },
        }
    }
)


def graph(*nodes):
    return ExecutionGraph.model_validate({"version": 1, "nodes": list(nodes)})


def test_iter_refs_finds_nested_refs_only():
    value = {"a": {"ref": "x"}, "b": [{"c": {"ref": "y"}}, "ref"], "source": "z"}
    assert sorted(iter_refs(value)) == ["x", "y"]


def test_find_cycle_members_reports_only_cyclic_nodes():
    deps = {"a": {"b"}, "b": {"a"}, "c": set(), "d": {"c"}}
    assert find_cycle_members(deps) == {"a", "b"}
    assert find_cycle_members({"a": set(), "b": {"a"}}) == set()


def test_catalog_accepts_known_tools():
    g = graph(
        {"id": "r", "service": "filesystem", "operation": "read", "arguments": {"path": "x"}},
        {
            "id": "w",
            "service": "filesystem",
            "operation": "write",
            "arguments": {"path": "y", "content": {"ref": "r", "field": "text"}},
            "depends_on": ["r"],
        },
    )
    assert validate_execution_graph(g, CATALOG).status == "pass"


@pytest.mark.parametrize(
    ("node", "code"),
    [
        ({"id": "a", "service": "nope", "operation": "read"}, ValidationCode.UNKNOWN_SERVICE),
        ({"id": "a", "service": "filesystem", "operation": "nope"}, ValidationCode.UNKNOWN_OPERATION),
        ({"id": "a", "service": "filesystem", "operation": "read"}, ValidationCode.MISSING_REQUIRED_ARGUMENT),
    ],
)
def test_catalog_rejects_unknown_tools(node, code):
    result = validate_execution_graph(graph(node), CATALOG)
    assert result.status == "fail"
    assert code in {f.code for f in result.failures}


def test_catalog_prompt_lists_tools_deterministically():
    text = CATALOG.render_for_prompt()
    assert text == CATALOG.render_for_prompt()
    assert "service: filesystem" in text
    assert "read(path*: string)" in text
    assert "object key: printer" in text
    assert text.index("service: filesystem") < text.index("service: pronsole")


def test_catalog_round_trips_through_dict():
    assert ToolCatalog.from_dict(CATALOG.to_dict()).to_dict() == CATALOG.to_dict()


def test_planner_repairs_unknown_operation_using_catalog():
    responses = [
        {"version": 1, "nodes": [{"id": "a", "service": "filesystem", "operation": "cat", "arguments": {"path": "x"}}]},
        {"version": 1, "nodes": [{"id": "a", "service": "filesystem", "operation": "read", "arguments": {"path": "x"}}]},
    ]
    prompts = []

    class LLM:
        def generate_execution_graph(self, prompt):
            prompts.append(prompt)
            return ExecutionGraph.model_validate(responses.pop(0))

    result = plan_request("read x", LLM(), catalog=CATALOG)
    assert result.context.attempts == 2
    assert "AVAILABLE TOOLS" in prompts[0]
    assert "UNKNOWN_OPERATION" in prompts[1]
    assert result.plan.tasks[0].operation == "read"


def test_schema_failure_is_retried_instead_of_crashing():
    """Regression: a schema-invalid first response used to hit an assert."""
    calls = []

    class LLM:
        def generate_execution_graph(self, prompt):
            calls.append(prompt)
            if len(calls) == 1:
                return ExecutionGraph.model_validate({"nodes": [{"id": "a"}]})
            return ExecutionGraph.model_validate(
                {"version": 1, "nodes": [{"id": "a", "service": "s", "operation": "o"}]}
            )

    result = plan_request("do a", LLM())
    assert result.context.attempts == 2
    assert result.context.failures[0].code == "SCHEMA_VALIDATION_ERROR"
    assert "PREVIOUS ATTEMPT FAILED" in calls[1]


def test_object_key_flows_from_graph_to_runtime_plan():
    from nano_orchestrator.compiler import compile_execution_graph

    plan = compile_execution_graph(
        graph({"id": "p", "service": "pronsole", "operation": "print", "object_key": "printer-a"})
    )
    assert plan.tasks[0].object_key == "printer-a"


def test_graph_rejects_unknown_fields_still():
    with pytest.raises(ValidationError):
        graph({"id": "a", "service": "s", "operation": "o", "magic": 1})


def test_argument_values_checked_against_schema():
    from nano_orchestrator.catalog import OperationSpec, argument_problems

    op = OperationSpec("write", input_schema={
        "type": "object", "additionalProperties": False, "required": ["path"],
        "properties": {"path": {"type": "string"}, "mode": {"type": "string", "enum": ["overwrite", "append"]},
                       "count": {"type": "integer"}, "tags": {"type": ["array", "null"]}},
    })
    assert argument_problems(op, {"path": "a", "mode": "append", "count": 2, "tags": None}) == []
    assert argument_problems(op, {"path": {"ref": "x", "field": "p"}}) == []
    problems = argument_problems(op, {"path": 3, "mode": "replace", "count": True, "extra": 1})
    assert len(problems) == 4
    assert any("'mode' must be one of ['overwrite', 'append'], got 'replace'" in p for p in problems)
    assert any("unknown argument 'extra'" in p for p in problems)
    assert any("'count' must be of type integer, got bool" in p for p in problems)


AGENT_CATALOG = ToolCatalog.from_dict({"services": {
    "shell": {"operations": {"run": {"input_schema": {"x-nano-timeout-ms": 600_000}}}},
    "agents": {"operations": {"run": {}}},
    "printing": {"operations": {"print": {"input_schema": {"x-nano-effects": "physical"}}, "status": {}}},
}})


def test_sub_agents_get_neither_agents_nor_physical_operations():
    assert set(AGENT_CATALOG.without("agents", effects=False).to_dict()["services"]) == {"shell", "printing"}
    reduced = AGENT_CATALOG.without("agents", effects=False)
    assert reduced.operation("printing", "status") and not reduced.operation("printing", "print")
    assert AGENT_CATALOG.without("agents").operation("printing", "print")


def test_timeouts_grow_to_what_the_operation_declares():
    plan = AGENT_CATALOG.extend_timeouts(RuntimePlan(tasks=[
        RuntimeTask(id="a", service="shell", operation="run", arguments={}, timeout_ms=30_000),
        RuntimeTask(id="b", service="shell", operation="run", arguments={}, timeout_ms=900_000),
        RuntimeTask(id="c", service="printing", operation="status", arguments={}, timeout_ms=30_000)]))
    assert [t.timeout_ms for t in plan.tasks] == [600_000, 900_000, 30_000]


def test_giving_up_is_questioned_until_a_sub_agent_tried():
    decision = TurnDecision(action="reply", message="I can't create a PDF: LaTeX is not installed.")
    assert "agents.run" in gave_up_note(decision, AGENT_CATALOG, [])
    assert gave_up_note(decision, AGENT_CATALOG, [{"tasks": [{"tool": "agents.run"}]}]) is None
    assert gave_up_note(decision, CATALOG, []) is None
    assert gave_up_note(TurnDecision(action="reply", message="Paris."), AGENT_CATALOG, []) is None
