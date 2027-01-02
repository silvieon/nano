from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class GraphNode(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    service: str
    operation: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)
    timeout_ms: int = 30_000
    retry_limit: int = 0
    # Durable-object key: routes the task to the daemon instance that owns
    # this object (e.g. one specific printer). Empty = let the runtime derive
    # it from the operation's declared key argument.
    object_key: str = ""


class ExecutionGraph(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = 1
    nodes: list[GraphNode]


class RuntimeTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    service: str
    operation: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)
    timeout_ms: int = 30_000
    retry_limit: int = 0
    object_key: str = ""


class RuntimePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = 1
    tasks: list[RuntimeTask]


class TurnDecision(BaseModel):
    """What the planner wants to do next in a chat turn (see agent.py)."""

    model_config = ConfigDict(extra="forbid")
    action: Literal["run", "reply", "clarify"]
    graph: ExecutionGraph | None = Field(None, description='required when action is "run"')
    message: str = Field("", description="reply text, or the clarifying question")
    options: list[str] = Field(default_factory=list, description="choices offered with a clarifying question")
