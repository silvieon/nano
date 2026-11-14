import datetime

from google.protobuf import struct_pb2 as _struct_pb2
from google.protobuf import timestamp_pb2 as _timestamp_pb2
from nano.common.v1 import common_pb2 as _common_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class ControlCommand(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    CONTROL_COMMAND_UNSPECIFIED: _ClassVar[ControlCommand]
    CONTROL_COMMAND_CANCEL: _ClassVar[ControlCommand]
    CONTROL_COMMAND_PAUSE: _ClassVar[ControlCommand]
    CONTROL_COMMAND_RESUME: _ClassVar[ControlCommand]
CONTROL_COMMAND_UNSPECIFIED: ControlCommand
CONTROL_COMMAND_CANCEL: ControlCommand
CONTROL_COMMAND_PAUSE: ControlCommand
CONTROL_COMMAND_RESUME: ControlCommand

class ExecuteRequest(_message.Message):
    __slots__ = ("task_id", "service", "operation", "arguments", "input_artifacts", "timeout_ms", "attempt", "request_id", "object_key", "after_sequence")
    TASK_ID_FIELD_NUMBER: _ClassVar[int]
    SERVICE_FIELD_NUMBER: _ClassVar[int]
    OPERATION_FIELD_NUMBER: _ClassVar[int]
    ARGUMENTS_FIELD_NUMBER: _ClassVar[int]
    INPUT_ARTIFACTS_FIELD_NUMBER: _ClassVar[int]
    TIMEOUT_MS_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_FIELD_NUMBER: _ClassVar[int]
    REQUEST_ID_FIELD_NUMBER: _ClassVar[int]
    OBJECT_KEY_FIELD_NUMBER: _ClassVar[int]
    AFTER_SEQUENCE_FIELD_NUMBER: _ClassVar[int]
    task_id: str
    service: str
    operation: str
    arguments: _struct_pb2.Struct
    input_artifacts: _containers.RepeatedCompositeFieldContainer[_common_pb2.ArtifactRef]
    timeout_ms: int
    attempt: int
    request_id: str
    object_key: str
    after_sequence: int
    def __init__(self, task_id: _Optional[str] = ..., service: _Optional[str] = ..., operation: _Optional[str] = ..., arguments: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., input_artifacts: _Optional[_Iterable[_Union[_common_pb2.ArtifactRef, _Mapping]]] = ..., timeout_ms: _Optional[int] = ..., attempt: _Optional[int] = ..., request_id: _Optional[str] = ..., object_key: _Optional[str] = ..., after_sequence: _Optional[int] = ...) -> None: ...

class ExecuteResponse(_message.Message):
    __slots__ = ("task_id", "status", "output", "artifacts", "error")
    TASK_ID_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    OUTPUT_FIELD_NUMBER: _ClassVar[int]
    ARTIFACTS_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    task_id: str
    status: _common_pb2.TaskStatus
    output: _struct_pb2.Struct
    artifacts: _containers.RepeatedCompositeFieldContainer[_common_pb2.ArtifactRef]
    error: _common_pb2.ErrorStatus
    def __init__(self, task_id: _Optional[str] = ..., status: _Optional[_Union[_common_pb2.TaskStatus, _Mapping]] = ..., output: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., artifacts: _Optional[_Iterable[_Union[_common_pb2.ArtifactRef, _Mapping]]] = ..., error: _Optional[_Union[_common_pb2.ErrorStatus, _Mapping]] = ...) -> None: ...

class ExecutionEvent(_message.Message):
    __slots__ = ("event_id", "task_id", "sequence", "timestamp", "status", "progress", "heartbeat", "output", "error", "control")
    EVENT_ID_FIELD_NUMBER: _ClassVar[int]
    TASK_ID_FIELD_NUMBER: _ClassVar[int]
    SEQUENCE_FIELD_NUMBER: _ClassVar[int]
    TIMESTAMP_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    PROGRESS_FIELD_NUMBER: _ClassVar[int]
    HEARTBEAT_FIELD_NUMBER: _ClassVar[int]
    OUTPUT_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    CONTROL_FIELD_NUMBER: _ClassVar[int]
    event_id: str
    task_id: str
    sequence: int
    timestamp: _timestamp_pb2.Timestamp
    status: StatusEvent
    progress: ProgressEvent
    heartbeat: HeartbeatEvent
    output: OutputEvent
    error: ErrorEvent
    control: ControlEvent
    def __init__(self, event_id: _Optional[str] = ..., task_id: _Optional[str] = ..., sequence: _Optional[int] = ..., timestamp: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ..., status: _Optional[_Union[StatusEvent, _Mapping]] = ..., progress: _Optional[_Union[ProgressEvent, _Mapping]] = ..., heartbeat: _Optional[_Union[HeartbeatEvent, _Mapping]] = ..., output: _Optional[_Union[OutputEvent, _Mapping]] = ..., error: _Optional[_Union[ErrorEvent, _Mapping]] = ..., control: _Optional[_Union[ControlEvent, _Mapping]] = ...) -> None: ...

class StatusEvent(_message.Message):
    __slots__ = ("state", "attempt", "phase", "message")
    STATE_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_FIELD_NUMBER: _ClassVar[int]
    PHASE_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    state: _common_pb2.TaskState
    attempt: int
    phase: str
    message: str
    def __init__(self, state: _Optional[_Union[_common_pb2.TaskState, str]] = ..., attempt: _Optional[int] = ..., phase: _Optional[str] = ..., message: _Optional[str] = ...) -> None: ...

class ProgressEvent(_message.Message):
    __slots__ = ("progress", "phase", "message")
    PROGRESS_FIELD_NUMBER: _ClassVar[int]
    PHASE_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    progress: float
    phase: str
    message: str
    def __init__(self, progress: _Optional[float] = ..., phase: _Optional[str] = ..., message: _Optional[str] = ...) -> None: ...

class HeartbeatEvent(_message.Message):
    __slots__ = ("phase", "message")
    PHASE_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    phase: str
    message: str
    def __init__(self, phase: _Optional[str] = ..., message: _Optional[str] = ...) -> None: ...

class OutputEvent(_message.Message):
    __slots__ = ("value", "artifacts")
    VALUE_FIELD_NUMBER: _ClassVar[int]
    ARTIFACTS_FIELD_NUMBER: _ClassVar[int]
    value: _struct_pb2.Struct
    artifacts: _containers.RepeatedCompositeFieldContainer[_common_pb2.ArtifactRef]
    def __init__(self, value: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., artifacts: _Optional[_Iterable[_Union[_common_pb2.ArtifactRef, _Mapping]]] = ...) -> None: ...

class ErrorEvent(_message.Message):
    __slots__ = ("error",)
    ERROR_FIELD_NUMBER: _ClassVar[int]
    error: _common_pb2.ErrorStatus
    def __init__(self, error: _Optional[_Union[_common_pb2.ErrorStatus, _Mapping]] = ...) -> None: ...

class ControlEvent(_message.Message):
    __slots__ = ("command_id", "command", "accepted", "message")
    COMMAND_ID_FIELD_NUMBER: _ClassVar[int]
    COMMAND_FIELD_NUMBER: _ClassVar[int]
    ACCEPTED_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    command_id: str
    command: str
    accepted: bool
    message: str
    def __init__(self, command_id: _Optional[str] = ..., command: _Optional[str] = ..., accepted: _Optional[bool] = ..., message: _Optional[str] = ...) -> None: ...

class ControlRequest(_message.Message):
    __slots__ = ("task_id", "command_id", "command", "reason")
    TASK_ID_FIELD_NUMBER: _ClassVar[int]
    COMMAND_ID_FIELD_NUMBER: _ClassVar[int]
    COMMAND_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    task_id: str
    command_id: str
    command: ControlCommand
    reason: str
    def __init__(self, task_id: _Optional[str] = ..., command_id: _Optional[str] = ..., command: _Optional[_Union[ControlCommand, str]] = ..., reason: _Optional[str] = ...) -> None: ...

class ControlResponse(_message.Message):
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

class DescribeRequest(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class DescribeResponse(_message.Message):
    __slots__ = ("service", "version", "instance_id", "operations", "supports_streaming", "supports_cancel", "supports_pause", "supports_resume", "emits_heartbeats", "durable")
    SERVICE_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    OPERATIONS_FIELD_NUMBER: _ClassVar[int]
    SUPPORTS_STREAMING_FIELD_NUMBER: _ClassVar[int]
    SUPPORTS_CANCEL_FIELD_NUMBER: _ClassVar[int]
    SUPPORTS_PAUSE_FIELD_NUMBER: _ClassVar[int]
    SUPPORTS_RESUME_FIELD_NUMBER: _ClassVar[int]
    EMITS_HEARTBEATS_FIELD_NUMBER: _ClassVar[int]
    DURABLE_FIELD_NUMBER: _ClassVar[int]
    service: str
    version: str
    instance_id: str
    operations: _containers.RepeatedCompositeFieldContainer[OperationDescriptor]
    supports_streaming: bool
    supports_cancel: bool
    supports_pause: bool
    supports_resume: bool
    emits_heartbeats: bool
    durable: bool
    def __init__(self, service: _Optional[str] = ..., version: _Optional[str] = ..., instance_id: _Optional[str] = ..., operations: _Optional[_Iterable[_Union[OperationDescriptor, _Mapping]]] = ..., supports_streaming: _Optional[bool] = ..., supports_cancel: _Optional[bool] = ..., supports_pause: _Optional[bool] = ..., supports_resume: _Optional[bool] = ..., emits_heartbeats: _Optional[bool] = ..., durable: _Optional[bool] = ...) -> None: ...

class OperationDescriptor(_message.Message):
    __slots__ = ("name", "description", "input_schema_json", "output_schema_json", "long_running", "produces_artifacts", "object_key_argument", "exclusive", "resumable")
    NAME_FIELD_NUMBER: _ClassVar[int]
    DESCRIPTION_FIELD_NUMBER: _ClassVar[int]
    INPUT_SCHEMA_JSON_FIELD_NUMBER: _ClassVar[int]
    OUTPUT_SCHEMA_JSON_FIELD_NUMBER: _ClassVar[int]
    LONG_RUNNING_FIELD_NUMBER: _ClassVar[int]
    PRODUCES_ARTIFACTS_FIELD_NUMBER: _ClassVar[int]
    OBJECT_KEY_ARGUMENT_FIELD_NUMBER: _ClassVar[int]
    EXCLUSIVE_FIELD_NUMBER: _ClassVar[int]
    RESUMABLE_FIELD_NUMBER: _ClassVar[int]
    name: str
    description: str
    input_schema_json: str
    output_schema_json: str
    long_running: bool
    produces_artifacts: bool
    object_key_argument: str
    exclusive: bool
    resumable: bool
    def __init__(self, name: _Optional[str] = ..., description: _Optional[str] = ..., input_schema_json: _Optional[str] = ..., output_schema_json: _Optional[str] = ..., long_running: _Optional[bool] = ..., produces_artifacts: _Optional[bool] = ..., object_key_argument: _Optional[str] = ..., exclusive: _Optional[bool] = ..., resumable: _Optional[bool] = ...) -> None: ...
