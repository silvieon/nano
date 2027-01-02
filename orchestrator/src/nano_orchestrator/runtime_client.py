"""Client for the Nano runtime (``nano.runtime.v1.RuntimeService``).

Designed for orchestrator responsiveness:

* ``submit`` returns as soon as the runtime has durably recorded the plan;
  nothing blocks on tool execution.
* ``events`` / ``wait`` are optional and resumable (``after`` cursor), so a
  caller can disconnect at any time and pick up where it left off.
* the tool catalog is cached with a TTL so planning does not pay a
  ``ListServices`` round-trip per request.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from typing import Any

import grpc
from google.protobuf import json_format, struct_pb2

from nano.common.v1 import common_pb2
from nano.runtime.v1 import runtime_pb2, runtime_pb2_grpc
from nano.service.v1 import service_pb2
from nano_rpc import channel

from .catalog import ToolCatalog
from .models import RuntimePlan

PLAN_TERMINAL = {
    runtime_pb2.PLAN_STATE_SUCCEEDED,
    runtime_pb2.PLAN_STATE_FAILED,
    runtime_pb2.PLAN_STATE_CANCELLED,
}


def _struct(value: dict[str, Any]) -> struct_pb2.Struct:
    s = struct_pb2.Struct()
    s.update(value)
    return s


def to_dict(message: Any) -> dict[str, Any]:
    return json_format.MessageToDict(
        message, preserving_proto_field_name=True, always_print_fields_with_no_presence=False
    )


def plan_state_name(state: int) -> str:
    return runtime_pb2.PlanState.Name(state).removeprefix("PLAN_STATE_")


def task_state_name(state: int) -> str:
    return common_pb2.TaskState.Name(state).removeprefix("TASK_STATE_")


class RuntimeClient:
    def __init__(
        self,
        address: str = "127.0.0.1:50050",
        *,
        timeout: float = 10.0,
        catalog_ttl: float = 30.0,
    ) -> None:
        self.address = address.removeprefix("http://")
        self.timeout = timeout
        self.catalog_ttl = catalog_ttl
        self._channel = channel(
            self.address,
            options=[
                ("grpc.keepalive_time_ms", 20_000),
                ("grpc.max_receive_message_length", 64 << 20),
            ],
        )
        self.stub = runtime_pb2_grpc.RuntimeServiceStub(self._channel)
        self._catalog: tuple[float, ToolCatalog] | None = None

    def close(self) -> None:
        self._channel.close()

    def __enter__(self) -> RuntimeClient:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def wait_ready(self, timeout: float = 10.0) -> None:
        grpc.channel_ready_future(self._channel).result(timeout=timeout)

    # -- submission --------------------------------------------------------

    def submit(
        self,
        plan: RuntimePlan,
        *,
        plan_id: str | None = None,
        labels: dict[str, str] | None = None,
        max_concurrency: int = 0,
        fail_fast: bool = False,
    ) -> str:
        """Submit a compiled plan and return its ID immediately."""
        request = runtime_pb2.SubmitPlanRequest(
            plan_id=plan_id or str(uuid.uuid4()),
            tasks=[
                runtime_pb2.PlanTask(
                    task_id=t.id,
                    service=t.service,
                    operation=t.operation,
                    arguments=_struct(t.arguments),
                    depends_on=t.depends_on,
                    timeout_ms=t.timeout_ms,
                    retry_limit=t.retry_limit,
                    object_key=t.object_key,
                )
                for t in plan.tasks
            ],
            options=runtime_pb2.PlanOptions(
                max_concurrency=max_concurrency,
                fail_fast=fail_fast,
                labels=labels or {},
            ),
        )
        # Idempotent: retrying with the same plan_id never duplicates work.
        response = self.stub.SubmitPlan(request, timeout=self.timeout, wait_for_ready=True)
        return response.plan_id

    # -- observation -------------------------------------------------------

    def get_plan(self, plan_id: str) -> dict[str, Any]:
        return to_dict(self.stub.GetPlan(runtime_pb2.GetPlanRequest(plan_id=plan_id), timeout=self.timeout))

    def plan_snapshot(self, plan_id: str) -> runtime_pb2.PlanSnapshot:
        return self.stub.GetPlan(runtime_pb2.GetPlanRequest(plan_id=plan_id), timeout=self.timeout)

    def list_plans(self, limit: int = 20, active_only: bool = False) -> list[dict[str, Any]]:
        resp = self.stub.ListPlans(
            runtime_pb2.ListPlansRequest(limit=limit, active_only=active_only), timeout=self.timeout
        )
        return [to_dict(p) for p in resp.plans]

    def events(
        self,
        plan_id: str,
        after: int = 0,
        *,
        follow: bool = True,
        task_id: str | None = None,
    ) -> Iterator[runtime_pb2.RuntimeEvent]:
        """Yield events after ``after``; re-attaches automatically on drops."""
        cursor = after
        while True:
            try:
                if task_id:
                    stream = self.stub.StreamTaskEvents(
                        runtime_pb2.StreamTaskEventsRequest(
                            plan_id=plan_id, task_id=task_id, after_sequence=cursor, follow=follow
                        )
                    )
                else:
                    stream = self.stub.StreamPlanEvents(
                        runtime_pb2.StreamPlanEventsRequest(
                            plan_id=plan_id, after_sequence=cursor, follow=follow
                        )
                    )
                for event in stream:
                    if event.sequence:
                        cursor = max(cursor, event.sequence)
                    yield event
                return
            except grpc.RpcError as e:
                if e.code() not in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.INTERNAL):
                    raise
                time.sleep(0.5)

    def wait(self, plan_id: str, timeout: float | None = None) -> runtime_pb2.PlanSnapshot:
        """Block until the plan is terminal, then return its snapshot."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            snapshot = self.plan_snapshot(plan_id)
            if snapshot.state in PLAN_TERMINAL:
                return snapshot
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise TimeoutError(f"plan {plan_id} still running")
            try:
                stream = self.stub.StreamPlanEvents(
                    runtime_pb2.StreamPlanEventsRequest(
                        plan_id=plan_id, after_sequence=snapshot.last_sequence, follow=True
                    ),
                    timeout=remaining,
                )
                for event in stream:
                    if event.WhichOneof("payload") == "plan_state" and event.plan_state.state in PLAN_TERMINAL:
                        break
            except grpc.RpcError as e:
                if e.code() == grpc.StatusCode.DEADLINE_EXCEEDED:
                    raise TimeoutError(f"plan {plan_id} still running") from e
                if e.code() != grpc.StatusCode.UNAVAILABLE:
                    raise
                time.sleep(0.5)

    @staticmethod
    def outputs(snapshot: runtime_pb2.PlanSnapshot) -> dict[str, Any]:
        return {
            t.task_id: json_format.MessageToDict(t.output) if t.HasField("output") else None
            for t in snapshot.tasks
        }

    # -- control -----------------------------------------------------------

    def cancel(self, plan_id: str, reason: str = "") -> bool:
        return self.stub.CancelPlan(
            runtime_pb2.CancelPlanRequest(plan_id=plan_id, reason=reason), timeout=self.timeout
        ).accepted

    def control_task(self, plan_id: str, task_id: str, command: str, reason: str = "") -> bool:
        cmd = {
            "cancel": service_pb2.CONTROL_COMMAND_CANCEL,
            "pause": service_pb2.CONTROL_COMMAND_PAUSE,
            "resume": service_pb2.CONTROL_COMMAND_RESUME,
        }[command]
        return self.stub.ControlTask(
            runtime_pb2.ControlTaskRequest(
                plan_id=plan_id, task_id=task_id, command=cmd,
                command_id=str(uuid.uuid4()), reason=reason,
            ),
            timeout=self.timeout,
        ).accepted

    # -- services ----------------------------------------------------------

    def list_services(self) -> list[runtime_pb2.ServiceEntry]:
        return list(
            self.stub.ListServices(runtime_pb2.ListServicesRequest(), timeout=self.timeout).services
        )

    def catalog(self, refresh: bool = False) -> ToolCatalog:
        now = time.monotonic()
        if not refresh and self._catalog and now - self._catalog[0] < self.catalog_ttl:
            return self._catalog[1]
        catalog = ToolCatalog.from_describe(
            s.descriptor for s in self.list_services() if s.HasField("descriptor")
        )
        self._catalog = (now, catalog)
        return catalog
