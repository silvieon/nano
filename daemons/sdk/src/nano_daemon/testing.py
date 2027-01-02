"""Helpers for testing daemons in-process over real gRPC."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from typing import Any

import grpc

from nano.service.v1 import service_pb2, service_pb2_grpc

from .server import ToolDaemon, from_struct, to_struct


class DaemonClient:
    def __init__(self, channel: grpc.aio.Channel) -> None:
        self.channel = channel
        self.stub = service_pb2_grpc.ToolServiceStub(channel)

    def request(
        self,
        operation: str,
        arguments: dict[str, Any] | None = None,
        *,
        task_id: str | None = None,
        attempt: int = 1,
        object_key: str = "",
        timeout_ms: int = 0,
        after_sequence: int = 0,
        service: str = "",
    ) -> service_pb2.ExecuteRequest:
        return service_pb2.ExecuteRequest(
            task_id=task_id or f"test/{uuid.uuid4().hex}",
            service=service,
            operation=operation,
            arguments=to_struct(arguments or {}),
            attempt=attempt,
            object_key=object_key,
            timeout_ms=timeout_ms,
            after_sequence=after_sequence,
        )

    async def call(self, operation: str, arguments: dict[str, Any] | None = None, **kw: Any):
        """Run to completion; return (state, output dict, error, events)."""
        events = [e async for e in self.stub.ExecuteStream(self.request(operation, arguments, **kw))]
        return summarize(events)

    async def ok(self, operation: str, arguments: dict[str, Any] | None = None, **kw: Any) -> dict:
        state, output, error, _ = await self.call(operation, arguments, **kw)
        assert state == "SUCCEEDED", f"{operation} failed: {error}"
        return output


def summarize(events: list[service_pb2.ExecutionEvent]):
    from nano.common.v1 import common_pb2

    state, output, error = None, None, None
    for e in events:
        kind = e.WhichOneof("payload")
        if kind == "status":
            state = common_pb2.TaskState.Name(e.status.state).removeprefix("TASK_STATE_")
        elif kind == "output":
            output = from_struct(e.output.value)
        elif kind == "error":
            error = e.error.error
    return state, output, error, events


@contextlib.asynccontextmanager
async def running(daemon: ToolDaemon) -> AsyncIterator[DaemonClient]:
    port = await daemon.start("127.0.0.1:0")
    channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
    try:
        yield DaemonClient(channel)
    finally:
        await channel.close()
        await daemon.stop(grace=0.1)
