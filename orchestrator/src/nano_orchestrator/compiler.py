from __future__ import annotations

from typing import Any

from .graph_utils import find_cycle_members, iter_refs
from .models import ExecutionGraph, RuntimePlan, RuntimeTask


class PlanCompileError(ValueError):
    pass


def _collect_task_refs(value: Any, known: set[str]) -> set[str]:
    """Collect canonical ``{"ref": "task_id"}`` references from arguments.

    Everything else is ordinary argument data: bare strings, ``source``
    fields, nested ``id`` fields and template syntax are never references.
    """
    refs: set[str] = set()

    for ref in iter_refs(value):
        if not isinstance(ref, str):
            raise PlanCompileError(
                "task reference field 'ref' must contain a string"
            )

        if ref not in known:
            raise PlanCompileError(
                f"task reference {ref!r} points to an unknown node"
            )

        refs.add(ref)

    return refs


def compile_execution_graph(graph: ExecutionGraph) -> RuntimePlan:
    """Lower semantic execution graph into deterministic scheduler IR."""
    ids = [node.id for node in graph.nodes]

    if len(ids) != len(set(ids)):
        raise PlanCompileError(
            "execution graph contains duplicate node IDs"
        )

    known = set(ids)
    dependencies: dict[str, set[str]] = {}

    for node in graph.nodes:
        explicit = set(node.depends_on)

        missing = explicit - known
        if missing:
            raise PlanCompileError(
                f"node {node.id!r} depends on unknown nodes: "
                f"{sorted(missing)}"
            )

        deps = explicit | _collect_task_refs(node.arguments, known)

        if node.id in deps:
            raise PlanCompileError(
                f"node {node.id!r} depends on itself"
            )

        dependencies[node.id] = deps

    if find_cycle_members(dependencies):
        raise PlanCompileError(
            "execution graph contains a dependency cycle"
        )

    return RuntimePlan(
        version=1,
        tasks=[
            RuntimeTask(
                id=node.id,
                service=node.service,
                operation=node.operation,
                arguments=node.arguments,
                depends_on=sorted(dependencies[node.id]),
                timeout_ms=node.timeout_ms,
                retry_limit=node.retry_limit,
                object_key=node.object_key,
            )
            for node in graph.nodes
        ],
    )
