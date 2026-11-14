"""Graph primitives shared by the validator and the compiler.

Both components need the same two operations:

* walk arguments for canonical ``{"ref": "<task_id>"}`` references, and
* detect dependency cycles.

Keeping one implementation guarantees the validator and compiler can never
disagree about what counts as a reference, and lets both run in O(V + E)
instead of re-scanning every node for every visited node.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Iterator, Mapping
from typing import Any


def iter_refs(value: Any) -> Iterator[Any]:
    """Yield the raw value of every ``ref`` key found in ``value``.

    Nano has exactly one dependency-bearing argument form, ``{"ref": id}``.
    Bare strings, ``source`` fields, nested ``id`` fields and template syntax
    are ordinary data and never yielded. Non-string ``ref`` values are yielded
    unchanged so callers can report them as malformed.
    """
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            if "ref" in current:
                yield current["ref"]
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)


def find_cycle_members(
    dependencies: Mapping[str, Iterable[str]],
) -> set[str]:
    """Return nodes that cannot be topologically ordered (empty if acyclic).

    Dependencies naming unknown nodes are ignored here; callers report them
    separately.
    """
    nodes = set(dependencies)
    indegree = {node: 0 for node in nodes}
    dependents: dict[str, list[str]] = {node: [] for node in nodes}

    for node, deps in dependencies.items():
        for dep in set(deps):
            if dep in nodes:
                indegree[node] += 1
                dependents[dep].append(node)

    queue = deque(node for node, degree in indegree.items() if degree == 0)
    visited = 0

    while queue:
        current = queue.popleft()
        visited += 1
        for child in dependents[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)

    if visited == len(nodes):
        return set()

    return {node for node, degree in indegree.items() if degree > 0}
