"""The internal token: servers refuse callers without it, health checks excepted."""

from __future__ import annotations

import grpc
import pytest
from grpc_health.v1 import health_pb2, health_pb2_grpc

import nano_rpc


async def _echo(request, _context):
    return request


async def _echo_twice(request, _context):
    yield request
    yield request


class _Handlers(grpc.GenericRpcHandler):
    def service(self, details):
        if details.method == "/t/Stream":
            return grpc.unary_stream_rpc_method_handler(_echo_twice)
        if details.method.startswith(("/t/", "/grpc.health.v1.Health/")):
            return grpc.unary_unary_rpc_method_handler(_echo)
        return None


@pytest.fixture
async def address(monkeypatch):
    monkeypatch.setenv("NANO_INTERNAL_TOKEN", "right")
    server = grpc.aio.server(interceptors=[nano_rpc.ServerAuth()])
    server.add_generic_rpc_handlers((_Handlers(),))
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    yield f"127.0.0.1:{port}"
    await server.stop(None)


async def test_with_the_token(address):
    async with nano_rpc.aio_channel(address) as ch:
        assert await ch.unary_unary("/t/Unary")(b"x") == b"x"
        assert [m async for m in ch.unary_stream("/t/Stream")(b"x")] == [b"x", b"x"]


@pytest.mark.parametrize("token", ["", "wrong"])
async def test_without_it(address, monkeypatch, token):
    async with grpc.aio.insecure_channel(address) as ch:
        metadata = ((nano_rpc.HEADER, token),) if token else None
        with pytest.raises(grpc.aio.AioRpcError) as e:
            await ch.unary_unary("/t/Unary")(b"x", metadata=metadata)
        assert e.value.code() == grpc.StatusCode.UNAUTHENTICATED
        with pytest.raises(grpc.aio.AioRpcError) as e:
            async for _ in ch.unary_stream("/t/Stream")(b"x", metadata=metadata):
                pass
        assert e.value.code() == grpc.StatusCode.UNAUTHENTICATED
        # Kubernetes probes and nanoctl have no token.
        assert await health_pb2_grpc.HealthStub(ch).Check(health_pb2.HealthCheckRequest()) is not None
