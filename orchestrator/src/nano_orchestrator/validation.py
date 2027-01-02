from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Literal

from .graph_utils import find_cycle_members, iter_refs
from .models import ExecutionGraph

if TYPE_CHECKING:
    from .catalog import ToolCatalog


ValidationSource = Literal["deterministic", "probabilistic"]
ValidationStatus = Literal["pass", "fail", "unknown"]


class ValidationCode(StrEnum):
    UNSUPPORTED_GRAPH_VERSION = "UNSUPPORTED_GRAPH_VERSION"
    EMPTY_GRAPH = "EMPTY_GRAPH"
    DUPLICATE_NODE_ID = "DUPLICATE_NODE_ID"
    EMPTY_NODE_ID = "EMPTY_NODE_ID"
    EMPTY_SERVICE = "EMPTY_SERVICE"
    EMPTY_OPERATION = "EMPTY_OPERATION"
    INVALID_TIMEOUT = "INVALID_TIMEOUT"
    INVALID_RETRY_LIMIT = "INVALID_RETRY_LIMIT"
    DUPLICATE_DEPENDENCY = "DUPLICATE_DEPENDENCY"
    UNKNOWN_DEPENDENCY = "UNKNOWN_DEPENDENCY"
    SELF_DEPENDENCY = "SELF_DEPENDENCY"
    UNKNOWN_STRUCTURED_REF = "UNKNOWN_STRUCTURED_REF"
    SELF_STRUCTURED_REF = "SELF_STRUCTURED_REF"
    REF_MISSING_DEPENDENCY = "REF_MISSING_DEPENDENCY"
    DEPENDENCY_CYCLE = "DEPENDENCY_CYCLE"
    # Catalog checks (only when a ToolCatalog is supplied).
    UNKNOWN_SERVICE = "UNKNOWN_SERVICE"
    UNKNOWN_OPERATION = "UNKNOWN_OPERATION"
    MISSING_REQUIRED_ARGUMENT = "MISSING_REQUIRED_ARGUMENT"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"


@dataclass(frozen=True)
class ValidationFailure:
    source: ValidationSource
    code: ValidationCode
    message: str
    node_id: str | None = None


@dataclass(frozen=True)
class ValidationResult:
    status: ValidationStatus
    checked: tuple[str, ...] = ()
    failures: tuple[ValidationFailure, ...] = ()


def _fail(
    code: ValidationCode,
    message: str,
    node_id: str | None = None,
) -> ValidationFailure:
    return ValidationFailure(
        source="deterministic",
        code=code,
        message=message,
        node_id=node_id,
    )


def _collect_task_refs(
    value: object,
    known: set[str],
) -> list[tuple[str, str]]:
    """Collect canonical structured task references.

    Returns (ref, error) pairs; ``error`` is empty for valid references.
    """
    refs: list[tuple[str, str]] = []

    for ref in iter_refs(value):
        if not isinstance(ref, str):
            refs.append(
                (
                    "",
                    "structured task reference field 'ref' "
                    "must contain a string",
                )
            )
        elif ref not in known:
            refs.append(
                (
                    ref,
                    "structured task reference points to "
                    f"unknown node {ref!r}",
                )
            )
        else:
            refs.append((ref, ""))

    return refs


def validate_execution_graph(
    graph: ExecutionGraph,
    catalog: ToolCatalog | None = None,
    *,
    allow_empty: bool = False,
) -> ValidationResult:
    """Prove deterministic structural properties of an ExecutionGraph.

    When ``catalog`` is supplied, services, operations and required
    arguments are also checked against the tools actually deployed.
    """

    failures: list[ValidationFailure] = []
    checked: list[str] = ["supported_graph_version", "nonempty_graph"]

    if graph.version != 1:
        failures.append(
            _fail(
                ValidationCode.UNSUPPORTED_GRAPH_VERSION,
                f"execution graph version must be 1, got {graph.version!r}",
            )
        )

    if not graph.nodes:
        if allow_empty and not failures:
            # Conversational turns: nothing to execute is a valid plan.
            return ValidationResult(status="pass", checked=tuple(checked))
        failures.append(
            _fail(
                ValidationCode.EMPTY_GRAPH,
                "execution graph must contain at least one node",
            )
        )
        return ValidationResult(
            status="fail",
            checked=tuple(checked),
            failures=tuple(failures),
        )

    # Unique node IDs.
    checked.append("unique_node_ids")

    known: set[str] = set()

    for node in graph.nodes:
        if node.id in known:
            failures.append(
                _fail(
                    ValidationCode.DUPLICATE_NODE_ID,
                    f"node ID {node.id!r} appears more than once",
                    node.id,
                )
            )
        known.add(node.id)

    # Node-level structural properties.
    checked.extend(
        [
            "nonempty_node_ids",
            "nonempty_services",
            "nonempty_operations",
            "valid_timeouts",
            "valid_retry_limits",
        ]
    )

    for node in graph.nodes:
        if not node.id.strip():
            failures.append(
                _fail(ValidationCode.EMPTY_NODE_ID, "node ID must not be empty", node.id)
            )

        if not node.service.strip():
            failures.append(
                _fail(
                    ValidationCode.EMPTY_SERVICE,
                    f"node {node.id!r} must have a nonempty service",
                    node.id,
                )
            )

        if not node.operation.strip():
            failures.append(
                _fail(
                    ValidationCode.EMPTY_OPERATION,
                    f"node {node.id!r} must have a nonempty operation",
                    node.id,
                )
            )

        if node.timeout_ms <= 0:
            failures.append(
                _fail(
                    ValidationCode.INVALID_TIMEOUT,
                    f"node {node.id!r} timeout_ms must be greater "
                    f"than zero, got {node.timeout_ms}",
                    node.id,
                )
            )

        if node.retry_limit < 0:
            failures.append(
                _fail(
                    ValidationCode.INVALID_RETRY_LIMIT,
                    f"node {node.id!r} retry_limit must be "
                    f"nonnegative, got {node.retry_limit}",
                    node.id,
                )
            )

    # Dependencies.
    checked.extend(
        [
            "dependency_uniqueness",
            "known_dependencies",
            "no_self_dependencies",
        ]
    )

    dependencies: dict[str, set[str]] = {}

    for node in graph.nodes:
        dependency_set: set[str] = set()

        for dependency in node.depends_on:
            if dependency in dependency_set:
                failures.append(
                    _fail(
                        ValidationCode.DUPLICATE_DEPENDENCY,
                        f"node {node.id!r} lists dependency "
                        f"{dependency!r} more than once",
                        node.id,
                    )
                )

            dependency_set.add(dependency)

            if dependency not in known:
                failures.append(
                    _fail(
                        ValidationCode.UNKNOWN_DEPENDENCY,
                        f"node {node.id!r} depends on unknown "
                        f"node {dependency!r}",
                        node.id,
                    )
                )

            if dependency == node.id:
                failures.append(
                    _fail(
                        ValidationCode.SELF_DEPENDENCY,
                        f"node {node.id!r} depends on itself",
                        node.id,
                    )
                )

        dependencies[node.id] = dependency_set

    # Structured refs.
    checked.extend(
        [
            "structured_refs_exist",
            "structured_refs_not_self",
            "structured_refs_have_dependencies",
        ]
    )

    for node in graph.nodes:
        for ref, error in _collect_task_refs(node.arguments, known):
            if error:
                failures.append(
                    _fail(ValidationCode.UNKNOWN_STRUCTURED_REF, error, node.id)
                )
                continue

            if ref == node.id:
                failures.append(
                    _fail(
                        ValidationCode.SELF_STRUCTURED_REF,
                        f"node {node.id!r} contains a structured "
                        "reference to itself",
                        node.id,
                    )
                )
                continue

            if ref not in dependencies[node.id]:
                failures.append(
                    _fail(
                        ValidationCode.REF_MISSING_DEPENDENCY,
                        f"node {node.id!r} references task {ref!r} "
                        f'using {{"ref": "{ref}"}} but does not '
                        f"list {ref!r} in depends_on",
                        node.id,
                    )
                )

    # Dependency acyclicity, O(V + E).
    checked.append("dependency_acyclicity")

    cycle_members = find_cycle_members(dependencies)

    if cycle_members:
        failures.append(
            _fail(
                ValidationCode.DEPENDENCY_CYCLE,
                "execution graph contains a dependency cycle "
                f"involving {sorted(cycle_members)}",
            )
        )

    if catalog is not None:
        checked.extend(
            ["known_services", "known_operations", "required_arguments"]
        )
        failures.extend(catalog.validate_nodes(graph.nodes))

    return ValidationResult(
        status="fail" if failures else "pass",
        checked=tuple(checked),
        failures=tuple(failures),
    )
