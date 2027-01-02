"""Tool catalog: what services/operations are actually deployed.

The catalog is built from daemon ``Describe`` responses (via the runtime's
``ListServices``) or from a static JSON file. It serves two purposes:

* it is rendered into the planning prompt so the LLM chooses real
  services, operations and argument names instead of inventing them, and
* it lets the deterministic validator reject graphs that call tools which
  do not exist, before anything is submitted to the runtime.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .models import GraphNode, RuntimePlan
    from .validation import ValidationFailure


@dataclass(frozen=True)
class OperationSpec:
    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)
    long_running: bool = False
    object_key_argument: str = ""
    exclusive: bool = False

    @property
    def required(self) -> tuple[str, ...]:
        return tuple(self.input_schema.get("required", ()))

    @property
    def properties(self) -> dict[str, Any]:
        return dict(self.input_schema.get("properties", {}))

    @property
    def effects(self) -> str:
        """Declared via ``x-nano-effects``; sub-agents get no operation that has any.

        ``physical``: acts on a device. ``external``: acts on a website. Both need the user's yes
        once per target. ``consequential`` and ``command``: need it every time. ``persistent``: keeps acting later,
        so it must not follow from content Nano read. ``destructive``: deletes something.
        """
        return str(self.input_schema.get("x-nano-effects", ""))

    @property
    def min_timeout_ms(self) -> int:
        """How long the operation may legitimately take, when longer than the default task timeout."""
        return int(self.input_schema.get("x-nano-timeout-ms", 0))


_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
    "null": (type(None),),
}


def _is_ref(value: Any) -> bool:
    return isinstance(value, dict) and "ref" in value and set(value) <= {"ref", "field"}


def _type_ok(value: Any, expected: Any) -> bool:
    names = expected if isinstance(expected, list) else [expected]
    for name in names:
        types = _JSON_TYPES.get(name)
        if types is None:
            return True  # unknown type keyword: do not guess
        if isinstance(value, bool) and name in ("integer", "number"):
            continue
        if isinstance(value, types):
            return True
    return False


_TEMPLATE_RE = re.compile(
    r"(\$\{|@\{|\{\{|<<)[^}>]*(\}|>>)"           # ${x} @{x} {{x}} <<x>>
    r"|<[A-Z][A-Za-z0-9]*(_[A-Za-z0-9]+)+>"           # <URI_OF_DEVICE>, <Node_id>
)


def _template_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if _TEMPLATE_RE.search(value) else []
    if isinstance(value, dict) and not _is_ref(value):
        return [s for v in value.values() for s in _template_strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _template_strings(v)]
    return []


def argument_problems(op: OperationSpec, arguments: dict[str, Any]) -> list[str]:
    """Shallow JSON-schema checks a planner commonly gets wrong.

    Checks top-level ``enum``, ``type`` and unknown arguments (when the
    schema sets ``additionalProperties: false``). Values that are
    ``{"ref": ...}`` are resolved at run time and are not checked.
    """
    problems: list[str] = []
    props = op.properties
    for name, value in arguments.items():
        if value is None:
            continue  # null means "not provided"; daemons treat it the same way
        for text in _template_strings(value)[:1]:
            problems.append(
                f"argument {name!r} contains template syntax {text[:60]!r}; templates are never filled in. "
                'Use a literal value, or {"ref": "<node_id>", "field": "<path>"} for another node\'s output'
            )
        spec = props.get(name)
        if spec is None:
            if op.input_schema.get("additionalProperties") is False:
                problems.append(f"unknown argument {name!r}; allowed: {sorted(props)}")
            continue
        if _is_ref(value) or not isinstance(spec, dict):
            continue
        if "enum" in spec and value not in spec["enum"]:
            problems.append(f"argument {name!r} must be one of {spec['enum']}, got {value!r}")
        elif "type" in spec and not _type_ok(value, spec["type"]):
            problems.append(f"argument {name!r} must be of type {spec['type']}, got {type(value).__name__}")
    return problems


@dataclass(frozen=True)
class ServiceSpec:
    name: str
    operations: dict[str, OperationSpec]
    description: str = ""


class ToolCatalog:
    def __init__(self, services: Iterable[ServiceSpec]) -> None:
        self.services: dict[str, ServiceSpec] = {s.name: s for s in services}
        self.must_act = False  # the planner may not reply or ask instead of calling a tool (steps.py)

    # -- construction -----------------------------------------------------

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ToolCatalog:
        """Build from ``{"services": {name: {"operations": {op: {...}}}}}``."""
        services = []
        for name, svc in data.get("services", {}).items():
            ops = {
                op_name: OperationSpec(
                    name=op_name,
                    description=op.get("description", ""),
                    input_schema=op.get("input_schema", {}),
                    long_running=op.get("long_running", False),
                    object_key_argument=op.get("object_key_argument", ""),
                    exclusive=op.get("exclusive", False),
                )
                for op_name, op in svc.get("operations", {}).items()
            }
            services.append(
                ServiceSpec(name, ops, svc.get("description", ""))
            )
        return cls(services)

    @classmethod
    def from_file(cls, path: str | Path) -> ToolCatalog:
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    @classmethod
    def from_describe(cls, describes: Iterable[Any]) -> ToolCatalog:
        """Build from protobuf ``DescribeResponse`` messages."""
        services = []
        for d in describes:
            ops = {}
            for op in d.operations:
                try:
                    schema = json.loads(op.input_schema_json or "{}")
                except json.JSONDecodeError:
                    schema = {}
                if schema.get("x-nano-internal"):
                    continue  # Nano's own bookkeeping, not a tool
                ops[op.name] = OperationSpec(
                    name=op.name,
                    description=op.description,
                    input_schema=schema,
                    long_running=op.long_running,
                    object_key_argument=op.object_key_argument,
                    exclusive=op.exclusive,
                )
            services.append(ServiceSpec(d.service, ops))
        return cls(services)

    def to_dict(self) -> dict[str, Any]:
        return {
            "services": {
                s.name: {
                    "description": s.description,
                    "operations": {
                        o.name: {
                            "description": o.description,
                            "input_schema": o.input_schema,
                            "long_running": o.long_running,
                            "object_key_argument": o.object_key_argument,
                            "exclusive": o.exclusive,
                        }
                        for o in s.operations.values()
                    },
                }
                for s in self.services.values()
            }
        }

    # -- prompt rendering -------------------------------------------------

    def render_for_prompt(self) -> str:
        """Compact, deterministic tool listing for the planning prompt."""
        lines = [
            "AVAILABLE TOOLS",
            "Use only these services and operations. Argument names must "
            "match exactly; required arguments are marked with *.",
            "",
        ]
        for service in sorted(self.services.values(), key=lambda s: s.name):
            lines.append(f"service: {service.name}")
            for op in sorted(service.operations.values(), key=lambda o: o.name):
                required = set(op.required)
                args = ", ".join(
                    f"{name}{'*' if name in required else ''}"
                    f": {spec.get('type', 'any') if isinstance(spec, dict) else 'any'}"
                    for name, spec in op.properties.items()
                )
                flags = []
                if op.long_running:
                    flags.append("long-running")
                if op.object_key_argument:
                    flags.append(f"object key: {op.object_key_argument}")
                if op.effects:
                    flags.append(f"{op.effects} effect")
                suffix = f" [{'; '.join(flags)}]" if flags else ""
                lines.append(f"  - {op.name}({args}){suffix}: {op.description}")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    # -- validation -------------------------------------------------------

    def without(self, *services: str, effects: bool = True) -> ToolCatalog:
        """A copy without ``services``, and without operations that have effects unless ``effects``."""
        return ToolCatalog(
            ServiceSpec(s.name, {n: o for n, o in s.operations.items() if effects or not o.effects}, s.description)
            for s in self.services.values() if s.name not in services
        )

    def only(self, tools: Iterable[str]) -> ToolCatalog:
        """A copy with just these tools (``service.operation``)."""
        keep = set(tools)
        return ToolCatalog(ServiceSpec(s.name, ops, s.description) for s in self.services.values()
                           if (ops := {n: o for n, o in s.operations.items() if f"{s.name}.{n}" in keep}))

    def extend_timeouts(self, plan: RuntimePlan) -> RuntimePlan:
        """Planners leave ``timeout_ms`` at 30 s, which would cut off an install. In place."""
        for t in plan.tasks:
            op = self.operation(t.service, t.operation)
            if op is not None:
                t.timeout_ms = max(t.timeout_ms, op.min_timeout_ms)
        return plan

    def operation(self, service: str, operation: str) -> OperationSpec | None:
        svc = self.services.get(service)
        return svc.operations.get(operation) if svc else None

    def validate_nodes(
        self,
        nodes: Iterable[GraphNode],
    ) -> list[ValidationFailure]:
        from .validation import ValidationCode, ValidationFailure

        failures: list[ValidationFailure] = []

        for node in nodes:
            service = self.services.get(node.service)
            if service is None:
                failures.append(
                    ValidationFailure(
                        source="deterministic",
                        code=ValidationCode.UNKNOWN_SERVICE,
                        message=(
                            f"node {node.id!r} uses unknown service "
                            f"{node.service!r}; available: "
                            f"{sorted(self.services)}"
                        ),
                        node_id=node.id,
                    )
                )
                continue

            op = service.operations.get(node.operation)
            if op is None:
                failures.append(
                    ValidationFailure(
                        source="deterministic",
                        code=ValidationCode.UNKNOWN_OPERATION,
                        message=(
                            f"node {node.id!r} uses unknown operation "
                            f"{node.operation!r} on service "
                            f"{node.service!r}; available: "
                            f"{sorted(service.operations)}"
                        ),
                        node_id=node.id,
                    )
                )
                continue

            missing = [
                name for name in op.required if name not in node.arguments
            ]
            if missing:
                failures.append(
                    ValidationFailure(
                        source="deterministic",
                        code=ValidationCode.MISSING_REQUIRED_ARGUMENT,
                        message=(
                            f"node {node.id!r} ({node.service}.{node.operation}) "
                            f"is missing required arguments {missing}"
                        ),
                        node_id=node.id,
                    )
                )

            for message in argument_problems(op, node.arguments):
                failures.append(
                    ValidationFailure(
                        source="deterministic",
                        code=ValidationCode.INVALID_ARGUMENT,
                        message=f"node {node.id!r} ({node.service}.{node.operation}): {message}",
                        node_id=node.id,
                    )
                )

        return failures
