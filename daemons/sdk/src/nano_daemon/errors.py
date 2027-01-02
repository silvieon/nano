"""Typed tool errors mapped onto ``nano.common.v1.ErrorStatus``.

Raise these from operation handlers. The failure class drives the
scheduler's retry policy, so pick it carefully:

* ``InvalidInput`` / ``NotFound`` / ``PermissionDenied`` — the same request
  will never succeed; not retried.
* ``Transient`` / ``Unavailable`` / ``ResourceExhausted`` / ``Timeout`` —
  may succeed later; retried within the task's ``retry_limit``.
"""

from __future__ import annotations

from nano.common.v1 import common_pb2

FailureClass = common_pb2.FailureClass

_RETRYABLE = {
    common_pb2.FAILURE_CLASS_TRANSIENT,
    common_pb2.FAILURE_CLASS_TIMEOUT,
    common_pb2.FAILURE_CLASS_UNAVAILABLE,
    common_pb2.FAILURE_CLASS_RESOURCE,
}


class ToolError(Exception):
    failure_class: int = common_pb2.FAILURE_CLASS_PERMANENT
    default_code = "TOOL_ERROR"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        failure_class: int | None = None,
        retryable: bool | None = None,
        details: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code or self.default_code
        if failure_class is not None:
            self.failure_class = failure_class
        self.retryable = (
            retryable if retryable is not None else self.failure_class in _RETRYABLE
        )
        self.details = {k: str(v) for k, v in (details or {}).items()}

    def to_status(self) -> common_pb2.ErrorStatus:
        return common_pb2.ErrorStatus(
            code=self.code,
            message=self.message,
            failure_class=self.failure_class,
            retryable=self.retryable,
            details=self.details,
        )


class InvalidInput(ToolError):
    failure_class = common_pb2.FAILURE_CLASS_INVALID_INPUT
    default_code = "INVALID_INPUT"


class NotFound(ToolError):
    failure_class = common_pb2.FAILURE_CLASS_PERMANENT
    default_code = "NOT_FOUND"


class PermissionDenied(ToolError):
    failure_class = common_pb2.FAILURE_CLASS_PERMANENT
    default_code = "PERMISSION_DENIED"


class Permanent(ToolError):
    failure_class = common_pb2.FAILURE_CLASS_PERMANENT
    default_code = "PERMANENT"


class Transient(ToolError):
    failure_class = common_pb2.FAILURE_CLASS_TRANSIENT
    default_code = "TRANSIENT"


class Unavailable(ToolError):
    failure_class = common_pb2.FAILURE_CLASS_UNAVAILABLE
    default_code = "UNAVAILABLE"


class ResourceExhausted(ToolError):
    failure_class = common_pb2.FAILURE_CLASS_RESOURCE
    default_code = "RESOURCE_EXHAUSTED"


class Timeout(ToolError):
    failure_class = common_pb2.FAILURE_CLASS_TIMEOUT
    default_code = "TIMEOUT"
