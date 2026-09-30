use std::time::Duration;

use nano_call_plane::proto::{
    call_event::Payload,
    call_plane_client::CallPlaneClient,
    CallEventKind,
    CallRequest,
};
use serde_json::Value;
use tonic::transport::Channel;
use uuid::Uuid;

#[derive(Debug)]
pub struct CallFailure {
    pub code: String,
    pub message: String,
    pub retryable: bool,
}

pub async fn execute(
    address: &str,
    task_id: &str,
    service: &str,
    operation: &str,
    arguments: &Value,
    timeout_ms: u64,
) -> Result<Value, CallFailure> {
    let endpoint = if address.starts_with("http://") || address.starts_with("https://") {
        address.to_owned()
    } else {
        format!("http://{address}")
    };

    let channel = Channel::from_shared(endpoint)
        .map_err(|error| CallFailure {
            code: "INVALID_ENDPOINT".into(),
            message: error.to_string(),
            retryable: false,
        })?
        .connect_timeout(Duration::from_secs(3))
        .connect()
        .await
        .map_err(|error| CallFailure {
            code: "NODE_UNAVAILABLE".into(),
            message: error.to_string(),
            retryable: true,
        })?;

    let mut client = CallPlaneClient::new(channel);
    let request = CallRequest {
        call_id: Uuid::new_v4().to_string(),
        task_id: task_id.to_owned(),
        service: service.to_owned(),
        operation: operation.to_owned(),
        arguments: serde_json::to_vec(arguments).map_err(|error| CallFailure {
            code: "INVALID_ARGUMENTS".into(),
            message: error.to_string(),
            retryable: false,
        })?,
        timeout_ms,
    };

    let mut stream = client
        .execute(request)
        .await
        .map_err(map_rpc_error)?
        .into_inner();

    let mut output: Option<Vec<u8>> = None;
    let mut started = false;

    while let Some(event) = stream.message().await.map_err(|error| CallFailure {
        code: if started {
            "CALL_EXECUTION_STATE_UNKNOWN"
        } else {
            "CALL_STREAM_FAILED"
        }
        .into(),
        message: error.to_string(),
        retryable: false,
    })? {
        let kind = CallEventKind::try_from(event.kind)
            .unwrap_or(CallEventKind::Unspecified);

        match kind {
            CallEventKind::Accepted => {}

            CallEventKind::Running => {
                started = true;
            }

            CallEventKind::Heartbeat | CallEventKind::Progress => {
                started = true;
            }

            CallEventKind::Output => {
                if let Some(Payload::Output(bytes)) = event.payload {
                    output = Some(bytes);
                } else {
                    return Err(CallFailure {
                        code: "INVALID_TOOL_OUTPUT".into(),
                        message: "output event did not contain an output payload".into(),
                        retryable: false,
                    });
                }
            }

            CallEventKind::Completed => {
                let bytes = output.ok_or_else(|| CallFailure {
                    code: "MISSING_TOOL_OUTPUT".into(),
                    message: "call completed without an output event".into(),
                    retryable: false,
                })?;

                return serde_json::from_slice(&bytes).map_err(|error| CallFailure {
                    code: "INVALID_TOOL_OUTPUT".into(),
                    message: error.to_string(),
                    retryable: false,
                });
            }

            CallEventKind::Failed => {
                let error = match event.payload {
                    Some(Payload::Error(error)) => error,
                    _ => {
                        return Err(CallFailure {
                            code: "UNKNOWN_FAILURE".into(),
                            message: "call failed without an error payload".into(),
                            retryable: false,
                        })
                    }
                };

                return Err(CallFailure {
                    code: error.code,
                    message: error.message,
                    retryable: error.retryable,
                });
            }

            CallEventKind::Cancelled => {
                return Err(CallFailure {
                    code: "CANCELLED".into(),
                    message: "call was cancelled".into(),
                    retryable: false,
                });
            }

            CallEventKind::Unspecified => {
                return Err(CallFailure {
                    code: "INVALID_CALL_EVENT".into(),
                    message: "call plane emitted an unspecified event".into(),
                    retryable: false,
                });
            }
        }
    }

    Err(CallFailure {
        code: if started {
            "CALL_EXECUTION_STATE_UNKNOWN".into()
        } else {
            "CALL_STREAM_ENDED".into()
        },
        message: "call stream ended before completion".into(),
        retryable: false,
    })
}

fn map_rpc_error(error: tonic::Status) -> CallFailure {
    let (code, retryable) = match error.code() {
        tonic::Code::Unavailable => ("NODE_UNAVAILABLE", true),
        tonic::Code::DeadlineExceeded => ("CALL_DEADLINE_EXCEEDED", true),
        tonic::Code::NotFound => ("CAPABILITY_UNAVAILABLE", false),
        tonic::Code::InvalidArgument => ("INVALID_ARGUMENT", false),
        tonic::Code::Cancelled => ("CANCELLED", false),
        tonic::Code::ResourceExhausted => ("RESOURCE_EXHAUSTED", true),
        tonic::Code::Internal => ("CALL_PLANE_INTERNAL", false),
        _ => ("CALL_PLANE_ERROR", false),
    };

    CallFailure {
        code: code.into(),
        message: error.message().to_owned(),
        retryable,
    }
}
