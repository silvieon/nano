import datetime

from google.protobuf import struct_pb2 as _struct_pb2
from google.protobuf import timestamp_pb2 as _timestamp_pb2
from nano.common.v1 import common_pb2 as _common_pb2
from nano.service.v1 import service_pb2 as _service_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class PlanState(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    PLAN_STATE_UNSPECIFIED: _ClassVar[PlanState]
    PLAN_STATE_RUNNING: _ClassVar[PlanState]
    PLAN_STATE_SUCCEEDED: _ClassVar[PlanState]
    PLAN_STATE_FAILED: _ClassVar[PlanState]
    PLAN_STATE_CANCELLED: _ClassVar[PlanState]
PLAN_STATE_UNSPECIFIED: PlanState
PLAN_STATE_RUNNING: PlanState
PLAN_STATE_SUCCEEDED: PlanState
PLAN_STATE_FAILED: PlanState
PLAN_STATE_CANCELLED: PlanState

class PlanTask(_message.Message):
    __slots__ = ("task_id", "service", "operation", "arguments", "depends_on", "timeout_ms", "retry_limit", "object_key")
    TASK_ID_FIELD_NUMBER: _ClassVar[int]
    SERVICE_FIELD_NUMBER: _ClassVar[int]
    OPERATION_FIELD_NUMBER: _ClassVar[int]
    ARGUMENTS_FIELD_NUMBER: _ClassVar[int]
    DEPENDS_ON_FIELD_NUMBER: _ClassVar[int]
    TIMEOUT_MS_FIELD_NUMBER: _ClassVar[int]
    RETRY_LIMIT_FIELD_NUMBER: _ClassVar[int]
    OBJECT_KEY_FIELD_NUMBER: _ClassVar[int]
    task_id: str
    service: str
    operation: str
    arguments: _struct_pb2.Struct
    depends_on: _containers.RepeatedScalarFieldContainer[str]
    timeout_ms: int
    retry_limit: int
    object_key: str
    def __init__(self, task_id: _Optional[str] = ..., service: _Optional[str] = ..., operation: _Optional[str] = ..., arguments: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., depends_on: _Optional[_Iterable[str]] = ..., timeout_ms: _Optional[int] = ..., retry_limit: _Optional[int] = ..., object_key: _Optional[str] = ...) -> None: ...

class PlanOptions(_message.Message):
    __slots__ = ("max_concurrency", "fail_fast", "labels")
    class LabelsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    MAX_CONCURRENCY_FIELD_NUMBER: _ClassVar[int]
    FAIL_FAST_FIELD_NUMBER: _ClassVar[int]
    LABELS_FIELD_NUMBER: _ClassVar[int]
    max_concurrency: int
    fail_fast: bool
    labels: _containers.ScalarMap[str, str]
    def __init__(self, max_concurrency: _Optional[int] = ..., fail_fast: _Optional[bool] = ..., labels: _Optional[_Mapping[str, str]] = ...) -> None: ...

class SubmitPlanRequest(_message.Message):
    __slots__ = ("plan_id", "tasks", "options")
    PLAN_ID_FIELD_NUMBER: _ClassVar[int]
    TASKS_FIELD_NUMBER: _ClassVar[int]
    OPTIONS_FIELD_NUMBER: _ClassVar[int]
    plan_id: str
    tasks: _containers.RepeatedCompositeFieldContainer[PlanTask]
    options: PlanOptions
    def __init__(self, plan_id: _Optional[str] = ..., tasks: _Optional[_Iterable[_Union[PlanTask, _Mapping]]] = ..., options: _Optional[_Union[PlanOptions, _Mapping]] = ...) -> None: ...

class SubmitPlanResponse(_message.Message):
    __slots__ = ("plan_id", "state", "created")
    PLAN_ID_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    CREATED_FIELD_NUMBER: _ClassVar[int]
    plan_id: str
    state: PlanState
    created: bool
    def __init__(self, plan_id: _Optional[str] = ..., state: _Optional[_Union[PlanState, str]] = ..., created: _Optional[bool] = ...) -> None: ...

class SubmitTaskRequest(_message.Message):
    __slots__ = ("plan_id", "task")
    PLAN_ID_FIELD_NUMBER: _ClassVar[int]
    TASK_FIELD_NUMBER: _ClassVar[int]
    plan_id: str
    task: PlanTask
    def __init__(self, plan_id: _Optional[str] = ..., task: _Optional[_Union[PlanTask, _Mapping]] = ...) -> None: ...

class SubmitTaskResponse(_message.Message):
    __slots__ = ("plan_id", "task_id", "state")
    PLAN_ID_FIELD_NUMBER: _ClassVar[int]
    TASK_ID_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    plan_id: str
    task_id: str
    state: _common_pb2.TaskState
    def __init__(self, plan_id: _Optional[str] = ..., task_id: _Optional[str] = ..., state: _Optional[_Union[_common_pb2.TaskState, str]] = ...) -> None: ...

class TaskSnapshot(_message.Message):
    __slots__ = ("task_id", "service", "operation", "state", "attempt", "output", "artifacts", "error", "depends_on", "object_key", "endpoint")
    TASK_ID_FIELD_NUMBER: _ClassVar[int]
    SERVICE_FIELD_NUMBER: _ClassVar[int]
    OPERATION_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_FIELD_NUMBER: _ClassVar[int]
    OUTPUT_FIELD_NUMBER: _ClassVar[int]
    ARTIFACTS_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    DEPENDS_ON_FIELD_NUMBER: _ClassVar[int]
    OBJECT_KEY_FIELD_NUMBER: _ClassVar[int]
    ENDPOINT_FIELD_NUMBER: _ClassVar[int]
    task_id: str
    service: str
    operation: str
    state: _common_pb2.TaskState
    attempt: int
    output: _struct_pb2.Struct
    artifacts: _containers.RepeatedCompositeFieldContainer[_common_pb2.ArtifactRef]
    error: _common_pb2.ErrorStatus
    depends_on: _containers.RepeatedScalarFieldContainer[str]
    object_key: str
    endpoint: str
    def __init__(self, task_id: _Optional[str] = ..., service: _Optional[str] = ..., operation: _Optional[str] = ..., state: _Optional[_Union[_common_pb2.TaskState, str]] = ..., attempt: _Optional[int] = ..., output: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., artifacts: _Optional[_Iterable[_Union[_common_pb2.ArtifactRef, _Mapping]]] = ..., error: _Optional[_Union[_common_pb2.ErrorStatus, _Mapping]] = ..., depends_on: _Optional[_Iterable[str]] = ..., object_key: _Optional[str] = ..., endpoint: _Optional[str] = ...) -> None: ...

class PlanSnapshot(_message.Message):
    __slots__ = ("plan_id", "state", "tasks", "created_unix_ms", "updated_unix_ms", "labels", "last_sequence")
    class LabelsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    PLAN_ID_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    TASKS_FIELD_NUMBER: _ClassVar[int]
    CREATED_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    UPDATED_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    LABELS_FIELD_NUMBER: _ClassVar[int]
    LAST_SEQUENCE_FIELD_NUMBER: _ClassVar[int]
    plan_id: str
    state: PlanState
    tasks: _containers.RepeatedCompositeFieldContainer[TaskSnapshot]
    created_unix_ms: int
    updated_unix_ms: int
    labels: _containers.ScalarMap[str, str]
    last_sequence: int
    def __init__(self, plan_id: _Optional[str] = ..., state: _Optional[_Union[PlanState, str]] = ..., tasks: _Optional[_Iterable[_Union[TaskSnapshot, _Mapping]]] = ..., created_unix_ms: _Optional[int] = ..., updated_unix_ms: _Optional[int] = ..., labels: _Optional[_Mapping[str, str]] = ..., last_sequence: _Optional[int] = ...) -> None: ...

class GetPlanRequest(_message.Message):
    __slots__ = ("plan_id",)
    PLAN_ID_FIELD_NUMBER: _ClassVar[int]
    plan_id: str
    def __init__(self, plan_id: _Optional[str] = ...) -> None: ...

class ListPlansRequest(_message.Message):
    __slots__ = ("limit", "active_only")
    LIMIT_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_ONLY_FIELD_NUMBER: _ClassVar[int]
    limit: int
    active_only: bool
    def __init__(self, limit: _Optional[int] = ..., active_only: _Optional[bool] = ...) -> None: ...

class ListPlansResponse(_message.Message):
    __slots__ = ("plans",)
    PLANS_FIELD_NUMBER: _ClassVar[int]
    plans: _containers.RepeatedCompositeFieldContainer[PlanSnapshot]
    def __init__(self, plans: _Optional[_Iterable[_Union[PlanSnapshot, _Mapping]]] = ...) -> None: ...

class GetTaskRequest(_message.Message):
    __slots__ = ("plan_id", "task_id")
    PLAN_ID_FIELD_NUMBER: _ClassVar[int]
    TASK_ID_FIELD_NUMBER: _ClassVar[int]
    plan_id: str
    task_id: str
    def __init__(self, plan_id: _Optional[str] = ..., task_id: _Optional[str] = ...) -> None: ...

class GetTaskResponse(_message.Message):
    __slots__ = ("task",)
    TASK_FIELD_NUMBER: _ClassVar[int]
    task: TaskSnapshot
    def __init__(self, task: _Optional[_Union[TaskSnapshot, _Mapping]] = ...) -> None: ...

class ControlTaskRequest(_message.Message):
    __slots__ = ("plan_id", "task_id", "command", "command_id", "reason")
    PLAN_ID_FIELD_NUMBER: _ClassVar[int]
    TASK_ID_FIELD_NUMBER: _ClassVar[int]
    COMMAND_FIELD_NUMBER: _ClassVar[int]
    COMMAND_ID_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    plan_id: str
    task_id: str
    command: _service_pb2.ControlCommand
    command_id: str
    reason: str
    def __init__(self, plan_id: _Optional[str] = ..., task_id: _Optional[str] = ..., command: _Optional[_Union[_service_pb2.ControlCommand, str]] = ..., command_id: _Optional[str] = ..., reason: _Optional[str] = ...) -> None: ...

class ControlTaskResponse(_message.Message):
    __slots__ = ("task_id", "command_id", "accepted", "state", "message")
    TASK_ID_FIELD_NUMBER: _ClassVar[int]
    COMMAND_ID_FIELD_NUMBER: _ClassVar[int]
    ACCEPTED_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    task_id: str
    command_id: str
    accepted: bool
    state: _common_pb2.TaskState
    message: str
    def __init__(self, task_id: _Optional[str] = ..., command_id: _Optional[str] = ..., accepted: _Optional[bool] = ..., state: _Optional[_Union[_common_pb2.TaskState, str]] = ..., message: _Optional[str] = ...) -> None: ...

class CancelPlanRequest(_message.Message):
    __slots__ = ("plan_id", "reason")
    PLAN_ID_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    plan_id: str
    reason: str
    def __init__(self, plan_id: _Optional[str] = ..., reason: _Optional[str] = ...) -> None: ...

class CancelPlanResponse(_message.Message):
    __slots__ = ("plan_id", "accepted", "state")
    PLAN_ID_FIELD_NUMBER: _ClassVar[int]
    ACCEPTED_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    plan_id: str
    accepted: bool
    state: PlanState
    def __init__(self, plan_id: _Optional[str] = ..., accepted: _Optional[bool] = ..., state: _Optional[_Union[PlanState, str]] = ...) -> None: ...

class TaskStateEvent(_message.Message):
    __slots__ = ("state", "attempt", "message", "error", "output", "endpoint")
    STATE_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    OUTPUT_FIELD_NUMBER: _ClassVar[int]
    ENDPOINT_FIELD_NUMBER: _ClassVar[int]
    state: _common_pb2.TaskState
    attempt: int
    message: str
    error: _common_pb2.ErrorStatus
    output: _struct_pb2.Struct
    endpoint: str
    def __init__(self, state: _Optional[_Union[_common_pb2.TaskState, str]] = ..., attempt: _Optional[int] = ..., message: _Optional[str] = ..., error: _Optional[_Union[_common_pb2.ErrorStatus, _Mapping]] = ..., output: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., endpoint: _Optional[str] = ...) -> None: ...

class PlanStateEvent(_message.Message):
    __slots__ = ("state", "message")
    STATE_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    state: PlanState
    message: str
    def __init__(self, state: _Optional[_Union[PlanState, str]] = ..., message: _Optional[str] = ...) -> None: ...

class RuntimeEvent(_message.Message):
    __slots__ = ("plan_id", "sequence", "task_id", "timestamp", "task_state", "tool_event", "plan_state")
    PLAN_ID_FIELD_NUMBER: _ClassVar[int]
    SEQUENCE_FIELD_NUMBER: _ClassVar[int]
    TASK_ID_FIELD_NUMBER: _ClassVar[int]
    TIMESTAMP_FIELD_NUMBER: _ClassVar[int]
    TASK_STATE_FIELD_NUMBER: _ClassVar[int]
    TOOL_EVENT_FIELD_NUMBER: _ClassVar[int]
    PLAN_STATE_FIELD_NUMBER: _ClassVar[int]
    plan_id: str
    sequence: int
    task_id: str
    timestamp: _timestamp_pb2.Timestamp
    task_state: TaskStateEvent
    tool_event: _service_pb2.ExecutionEvent
    plan_state: PlanStateEvent
    def __init__(self, plan_id: _Optional[str] = ..., sequence: _Optional[int] = ..., task_id: _Optional[str] = ..., timestamp: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ..., task_state: _Optional[_Union[TaskStateEvent, _Mapping]] = ..., tool_event: _Optional[_Union[_service_pb2.ExecutionEvent, _Mapping]] = ..., plan_state: _Optional[_Union[PlanStateEvent, _Mapping]] = ...) -> None: ...

class StreamPlanEventsRequest(_message.Message):
    __slots__ = ("plan_id", "after_sequence", "follow")
    PLAN_ID_FIELD_NUMBER: _ClassVar[int]
    AFTER_SEQUENCE_FIELD_NUMBER: _ClassVar[int]
    FOLLOW_FIELD_NUMBER: _ClassVar[int]
    plan_id: str
    after_sequence: int
    follow: bool
    def __init__(self, plan_id: _Optional[str] = ..., after_sequence: _Optional[int] = ..., follow: _Optional[bool] = ...) -> None: ...

class StreamTaskEventsRequest(_message.Message):
    __slots__ = ("plan_id", "task_id", "after_sequence", "follow")
    PLAN_ID_FIELD_NUMBER: _ClassVar[int]
    TASK_ID_FIELD_NUMBER: _ClassVar[int]
    AFTER_SEQUENCE_FIELD_NUMBER: _ClassVar[int]
    FOLLOW_FIELD_NUMBER: _ClassVar[int]
    plan_id: str
    task_id: str
    after_sequence: int
    follow: bool
    def __init__(self, plan_id: _Optional[str] = ..., task_id: _Optional[str] = ..., after_sequence: _Optional[int] = ..., follow: _Optional[bool] = ...) -> None: ...

class RegisterServiceRequest(_message.Message):
    __slots__ = ("service", "endpoints", "descriptor")
    SERVICE_FIELD_NUMBER: _ClassVar[int]
    ENDPOINTS_FIELD_NUMBER: _ClassVar[int]
    DESCRIPTOR_FIELD_NUMBER: _ClassVar[int]
    service: str
    endpoints: _containers.RepeatedScalarFieldContainer[str]
    descriptor: _service_pb2.DescribeResponse
    def __init__(self, service: _Optional[str] = ..., endpoints: _Optional[_Iterable[str]] = ..., descriptor: _Optional[_Union[_service_pb2.DescribeResponse, _Mapping]] = ...) -> None: ...

class RegisterServiceResponse(_message.Message):
    __slots__ = ("accepted",)
    ACCEPTED_FIELD_NUMBER: _ClassVar[int]
    accepted: bool
    def __init__(self, accepted: _Optional[bool] = ...) -> None: ...

class ListServicesRequest(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class ServiceEntry(_message.Message):
    __slots__ = ("service", "endpoints", "descriptor", "source")
    SERVICE_FIELD_NUMBER: _ClassVar[int]
    ENDPOINTS_FIELD_NUMBER: _ClassVar[int]
    DESCRIPTOR_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    service: str
    endpoints: _containers.RepeatedScalarFieldContainer[str]
    descriptor: _service_pb2.DescribeResponse
    source: str
    def __init__(self, service: _Optional[str] = ..., endpoints: _Optional[_Iterable[str]] = ..., descriptor: _Optional[_Union[_service_pb2.DescribeResponse, _Mapping]] = ..., source: _Optional[str] = ...) -> None: ...

class ListServicesResponse(_message.Message):
    __slots__ = ("services",)
    SERVICES_FIELD_NUMBER: _ClassVar[int]
    services: _containers.RepeatedCompositeFieldContainer[ServiceEntry]
    def __init__(self, services: _Optional[_Iterable[_Union[ServiceEntry, _Mapping]]] = ...) -> None: ...
