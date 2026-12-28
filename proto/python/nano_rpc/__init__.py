"""gRPC channels between Nano's own processes, authenticated with a shared secret.

The services listen on loopback, which every local program can reach,
including the commands Nano runs in its sandbox. When ``NANO_INTERNAL_TOKEN``
is set (``nanoctl`` always sets it), servers answer only callers that present
it. The Rust side is ``call-plane/src/auth.rs``.
"""

from __future__ import annotations

import hmac
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import grpc

HEADER = "x-nano-internal-token"
_HEALTH = "/grpc.health.v1.Health/"


def internal_token() -> str:
    """The token from the environment, else the one a local ``nanoctl up`` stored."""
    if "NANO_INTERNAL_TOKEN" in os.environ:
        return os.environ["NANO_INTERNAL_TOKEN"]
    try:
        return Path(".nano-state/run/internal.token").read_text(encoding="ascii").strip()
    except OSError:
        return ""


def _with_token(metadata: Any, token: str) -> list[tuple[str, Any]]:
    return [*(metadata or ()), (HEADER, token)]


class _SyncAuth(grpc.UnaryUnaryClientInterceptor, grpc.UnaryStreamClientInterceptor):
    def __init__(self, token: str) -> None:
        self.token = token

    def _call(self, continuation, details, request):
        class Details(grpc.ClientCallDetails):
            method, timeout, credentials = details.method, details.timeout, details.credentials
            metadata = _with_token(details.metadata, self.token)
            wait_for_ready, compression = details.wait_for_ready, details.compression

        return continuation(Details(), request)

    intercept_unary_unary = intercept_unary_stream = _call


def channel(address: str, options: Sequence[tuple[str, Any]] = ()) -> grpc.Channel:
    ch = grpc.insecure_channel(address, options=list(options))
    token = internal_token()
    return grpc.intercept_channel(ch, _SyncAuth(token)) if token else ch


class _AioAuth:
    def __init__(self, token: str) -> None:
        self.token = token

    async def _call(self, continuation, details, request):
        return await continuation(grpc.aio.ClientCallDetails(
            details.method, details.timeout, grpc.aio.Metadata(*_with_token(details.metadata, self.token)),
            details.credentials, details.wait_for_ready), request)


class _AioUnary(_AioAuth, grpc.aio.UnaryUnaryClientInterceptor):
    intercept_unary_unary = _AioAuth._call


class _AioStream(_AioAuth, grpc.aio.UnaryStreamClientInterceptor):
    intercept_unary_stream = _AioAuth._call


def aio_channel(address: str, options: Sequence[tuple[str, Any]] = ()) -> grpc.aio.Channel:
    token = internal_token()
    interceptors = [_AioUnary(token), _AioStream(token)] if token else None
    return grpc.aio.insecure_channel(address, options=list(options), interceptors=interceptors)


class ServerAuth(grpc.aio.ServerInterceptor):
    """Rejects calls without the token (health checks excepted). No token configured: accepts all."""

    def __init__(self) -> None:
        self.token = os.environ.get("NANO_INTERNAL_TOKEN", "").encode()

    async def intercept_service(self, continuation, details):
        handler = await continuation(details)
        if not self.token or handler is None or details.method.startswith(_HEALTH):
            return handler
        supplied = next((v for k, v in details.invocation_metadata if k == HEADER), "")
        if hmac.compare_digest(supplied.encode() if isinstance(supplied, str) else supplied, self.token):
            return handler

        async def deny(_request, context):
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "missing or wrong internal token")

        async def deny_stream(request, context):
            await deny(request, context)
            yield  # makes this an async generator; never reached

        if handler.response_streaming:
            return grpc.unary_stream_rpc_method_handler(deny_stream, handler.request_deserializer,
                                                        handler.response_serializer)
        return grpc.unary_unary_rpc_method_handler(deny, handler.request_deserializer, handler.response_serializer)
