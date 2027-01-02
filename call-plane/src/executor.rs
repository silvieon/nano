//! gRPC executor: drives `ToolService.ExecuteStream` for scheduler attempts.
//!
//! Transport semantics (see docs/io-contracts.md):
//!
//! * A disconnect never fails a task. Once a daemon has accepted an attempt,
//!   the executor re-attaches with the same `(task_id, attempt)` and the last
//!   seen `after_sequence` until the attempt reaches a terminal state or the
//!   engine's timeout/cancellation fires.
//! * If the owner is unreachable *before* acceptance, the executor keeps
//!   trying for `connect_grace`, then reports `UNAVAILABLE` (retryable) so
//!   the scheduler's retry policy decides what happens next.
//! * Abandoning an attempt (timeout or cancel) sends an explicit
//!   `Control(CANCEL)`; dropping the stream alone would not stop remote work.

use std::{
    collections::HashMap,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

use async_trait::async_trait;
use nano_proto::{
    common::{FailureClass as PFailureClass, TaskState as PTaskState},
    json,
    service::{
        execution_event::Payload, tool_service_client::ToolServiceClient, ControlCommand,
        ControlRequest, ControlResponse, DescribeRequest, DescribeResponse, ExecuteRequest,
        ExecutionEvent,
    },
};
use nano_scheduler::{
    EngineEvent, Executor, FailureClass, TaskCall, TaskError, TaskOutcome, TaskSuccess,
    ToolEventSink,
};
use serde_json::Value;
use tokio_util::sync::CancellationToken;
use tonic::{transport::Channel, Code, Status};

use crate::{auth::InternalAuth, registry::Registry, routing};

/// Events the call plane surfaces to the runtime while an attempt runs.
#[derive(Debug, Clone)]
pub enum CallEvent {
    /// The attempt was routed to `endpoint` as owner of `object_key`.
    Routed {
        endpoint: String,
        object_key: String,
        attempt: u32,
    },
    /// A raw daemon event (status, progress, heartbeat, output, error).
    Daemon(ExecutionEvent),
}

pub struct GrpcExecutor {
    registry: Arc<Registry>,
    channels: Mutex<HashMap<String, Channel>>,
    inflight: Mutex<HashMap<String, String>>,
    connect_grace: Duration,
    auth: InternalAuth,
}

impl GrpcExecutor {
    pub fn new(registry: Arc<Registry>, connect_grace: Duration) -> Self {
        Self {
            registry,
            channels: Mutex::new(HashMap::new()),
            inflight: Mutex::new(HashMap::new()),
            connect_grace,
            auth: InternalAuth::from_env(),
        }
    }

    pub fn registry(&self) -> &Arc<Registry> {
        &self.registry
    }

    /// Lazily-connected, cached channel per endpoint. tonic channels
    /// reconnect transparently, so one channel serves every attempt.
    pub fn channel(&self, endpoint: &str) -> Result<Channel, Status> {
        let mut channels = self.channels.lock().unwrap();
        if let Some(c) = channels.get(endpoint) {
            return Ok(c.clone());
        }
        let ch = tonic::transport::Endpoint::from_shared(endpoint.to_string())
            .map_err(|e| Status::invalid_argument(format!("bad endpoint {endpoint}: {e}")))?
            .connect_timeout(Duration::from_secs(2))
            .tcp_nodelay(true)
            .tcp_keepalive(Some(Duration::from_secs(30)))
            .http2_keep_alive_interval(Duration::from_secs(20))
            .keep_alive_timeout(Duration::from_secs(10))
            .keep_alive_while_idle(true)
            .connect_lazy();
        channels.insert(endpoint.to_string(), ch.clone());
        Ok(ch)
    }

    /// Fetch and cache `Describe` for every registered service that lacks a
    /// descriptor. Failures are ignored (the daemon may not be up yet).
    pub async fn refresh_descriptors(&self, force: bool) {
        for record in self.registry.list() {
            if record.descriptor.is_some() && !force {
                continue;
            }
            for endpoint in &record.endpoints {
                if let Ok(d) = self.describe(endpoint).await {
                    self.registry.set_descriptor(&record.service, d);
                    break;
                }
            }
        }
    }

    pub async fn describe(&self, endpoint: &str) -> Result<DescribeResponse, Status> {
        let mut client =
            ToolServiceClient::with_interceptor(self.channel(endpoint)?, self.auth.clone());
        let mut req = tonic::Request::new(DescribeRequest {});
        req.set_timeout(Duration::from_secs(2));
        Ok(client.describe(req).await?.into_inner())
    }

    /// Forward a control command (pause/resume/cancel) to the daemon that
    /// owns the in-flight execution.
    pub async fn control(
        &self,
        execution_key: &str,
        command: ControlCommand,
        command_id: &str,
        reason: &str,
    ) -> Result<ControlResponse, Status> {
        let endpoint = self
            .inflight
            .lock()
            .unwrap()
            .get(execution_key)
            .cloned()
            .ok_or_else(|| Status::failed_precondition("task is not running on any daemon"))?;
        let mut client =
            ToolServiceClient::with_interceptor(self.channel(&endpoint)?, self.auth.clone());
        let mut req = tonic::Request::new(ControlRequest {
            task_id: execution_key.to_string(),
            command_id: command_id.to_string(),
            command: command as i32,
            reason: reason.to_string(),
        });
        req.set_timeout(Duration::from_secs(5));
        Ok(client.control(req).await?.into_inner())
    }

    fn route(&self, call: &TaskCall) -> Result<(String, String), TaskError> {
        let record = self.registry.get(&call.service).ok_or_else(|| {
            TaskError::new(
                FailureClass::Permanent,
                "UNKNOWN_SERVICE",
                format!("no daemon is registered for service {:?}", call.service),
            )
        })?;
        let key = record.object_key(&call.operation, &call.object_key, &call.arguments);
        let endpoint = routing::owner(&key, &record.endpoints)
            .cloned()
            .ok_or_else(|| {
                TaskError::new(
                    FailureClass::Unavailable,
                    "NO_ENDPOINTS",
                    format!("service {:?} has no endpoints", call.service),
                )
            })?;
        Ok((endpoint, key))
    }
}

fn class_from_proto(c: i32) -> FailureClass {
    match PFailureClass::try_from(c).unwrap_or(PFailureClass::Unspecified) {
        PFailureClass::Permanent => FailureClass::Permanent,
        PFailureClass::Timeout => FailureClass::Timeout,
        PFailureClass::Cancelled => FailureClass::Cancelled,
        PFailureClass::InvalidInput => FailureClass::InvalidInput,
        PFailureClass::Unavailable => FailureClass::Unavailable,
        PFailureClass::Resource => FailureClass::Resource,
        PFailureClass::Transient | PFailureClass::Unspecified => FailureClass::Transient,
    }
}

pub fn class_to_proto(c: FailureClass) -> PFailureClass {
    match c {
        FailureClass::Transient => PFailureClass::Transient,
        FailureClass::Permanent => PFailureClass::Permanent,
        FailureClass::Timeout => PFailureClass::Timeout,
        FailureClass::Cancelled => PFailureClass::Cancelled,
        FailureClass::InvalidInput => PFailureClass::InvalidInput,
        FailureClass::Unavailable => PFailureClass::Unavailable,
        FailureClass::Resource => PFailureClass::Resource,
    }
}

/// Whether a gRPC status means "could not reach / lost the daemon".
fn is_transport(status: &Status) -> bool {
    matches!(
        status.code(),
        Code::Unavailable | Code::Unknown | Code::Cancelled | Code::Aborted
    ) || status.message().contains("transport error")
}

fn status_error(status: &Status) -> TaskError {
    let class = match status.code() {
        Code::InvalidArgument | Code::OutOfRange => FailureClass::InvalidInput,
        Code::NotFound | Code::Unimplemented | Code::PermissionDenied | Code::Unauthenticated => {
            FailureClass::Permanent
        }
        Code::ResourceExhausted => FailureClass::Resource,
        Code::DeadlineExceeded => FailureClass::Timeout,
        Code::FailedPrecondition => FailureClass::Permanent,
        Code::Unavailable => FailureClass::Unavailable,
        _ => FailureClass::Transient,
    };
    TaskError::new(
        class,
        format!("GRPC_{:?}", status.code()).to_uppercase(),
        status.message(),
    )
}

#[async_trait]
impl Executor for GrpcExecutor {
    type ToolEvent = CallEvent;

    async fn execute(
        &self,
        call: TaskCall,
        events: ToolEventSink<CallEvent>,
        _cancel: CancellationToken,
    ) -> TaskOutcome {
        let (endpoint, object_key) = self.route(&call)?;
        let key = call.execution_key();
        self.inflight
            .lock()
            .unwrap()
            .insert(key.clone(), endpoint.clone());
        let _ = events.send(EngineEvent::Tool {
            task_id: call.task_id.clone(),
            event: CallEvent::Routed {
                endpoint: endpoint.clone(),
                object_key: object_key.clone(),
                attempt: call.attempt,
            },
        });

        let result = self
            .run_attempt(&call, &key, &endpoint, &object_key, &events)
            .await;
        self.inflight.lock().unwrap().remove(&key);
        result
    }

    async fn abandon(&self, call: &TaskCall, reason: &str) {
        let key = call.execution_key();
        let _ = self
            .control(
                &key,
                ControlCommand::Cancel,
                &uuid::Uuid::new_v4().to_string(),
                reason,
            )
            .await;
        self.inflight.lock().unwrap().remove(&key);
    }
}

impl GrpcExecutor {
    async fn run_attempt(
        &self,
        call: &TaskCall,
        key: &str,
        endpoint: &str,
        object_key: &str,
        events: &ToolEventSink<CallEvent>,
    ) -> TaskOutcome {
        let channel = self.channel(endpoint).map_err(|s| status_error(&s))?;
        let arguments = json::to_struct(&call.arguments);
        let started = Instant::now();
        let mut accepted = false;
        let mut last_seq = 0u64;
        let mut backoff = Duration::from_millis(50);
        let mut output: Option<Value> = None;
        let mut artifacts: Vec<Value> = Vec::new();
        let mut error: Option<TaskError> = None;

        loop {
            let mut client =
                ToolServiceClient::with_interceptor(channel.clone(), self.auth.clone());
            let req = ExecuteRequest {
                task_id: key.to_string(),
                service: call.service.clone(),
                operation: call.operation.clone(),
                arguments: Some(arguments.clone()),
                input_artifacts: vec![],
                timeout_ms: call.timeout_ms,
                attempt: call.attempt,
                request_id: uuid::Uuid::new_v4().to_string(),
                object_key: object_key.to_string(),
                after_sequence: last_seq,
            };

            let stream = match client.execute_stream(req).await {
                Ok(r) => Some(r.into_inner()),
                Err(status) if is_transport(&status) => {
                    if !accepted && started.elapsed() >= self.connect_grace {
                        return Err(TaskError::new(
                            FailureClass::Unavailable,
                            "DAEMON_UNAVAILABLE",
                            format!("{endpoint}: {}", status.message()),
                        ));
                    }
                    None
                }
                Err(status) => return Err(status_error(&status)),
            };

            if let Some(mut stream) = stream {
                loop {
                    match stream.message().await {
                        Ok(Some(ev)) => {
                            accepted = true;
                            backoff = Duration::from_millis(50);
                            last_seq = last_seq.max(ev.sequence);
                            let mut terminal: Option<TaskOutcome> = None;
                            match &ev.payload {
                                Some(Payload::Output(o)) => {
                                    output = Some(json::from_opt_struct(o.value.as_ref()));
                                    artifacts = o
                                        .artifacts
                                        .iter()
                                        .map(|a| {
                                            serde_json::json!({
                                                "artifact_id": a.artifact_id, "uri": a.uri,
                                                "mime_type": a.mime_type, "size_bytes": a.size_bytes,
                                                "sha256": a.sha256,
                                            })
                                        })
                                        .collect();
                                }
                                Some(Payload::Error(e)) => {
                                    if let Some(es) = &e.error {
                                        let mut te = TaskError::new(
                                            class_from_proto(es.failure_class),
                                            es.code.clone(),
                                            es.message.clone(),
                                        );
                                        te.retryable = es.retryable;
                                        error = Some(te);
                                    }
                                }
                                Some(Payload::Status(s)) => {
                                    match PTaskState::try_from(s.state)
                                        .unwrap_or(PTaskState::Unspecified)
                                    {
                                        PTaskState::Succeeded => {
                                            terminal = Some(Ok(TaskSuccess {
                                                output: output
                                                    .take()
                                                    .unwrap_or(Value::Object(Default::default())),
                                                artifacts: std::mem::take(&mut artifacts),
                                            }));
                                        }
                                        PTaskState::Failed => {
                                            terminal =
                                                Some(Err(error.take().unwrap_or_else(|| {
                                                    TaskError::new(
                                                        FailureClass::Transient,
                                                        "DAEMON_FAILED",
                                                        s.message.clone(),
                                                    )
                                                })));
                                        }
                                        PTaskState::Cancelled => {
                                            terminal =
                                                Some(Err(TaskError::cancelled(s.message.clone())));
                                        }
                                        _ => {}
                                    }
                                }
                                _ => {}
                            }
                            let _ = events.send(EngineEvent::Tool {
                                task_id: call.task_id.clone(),
                                event: CallEvent::Daemon(ev),
                            });
                            if let Some(t) = terminal {
                                return t;
                            }
                        }
                        Ok(None) => break, // stream ended without terminal: re-attach
                        Err(status) if is_transport(&status) => break,
                        Err(status) => return Err(status_error(&status)),
                    }
                }
            }

            tokio::time::sleep(backoff).await;
            backoff = (backoff * 2).min(Duration::from_secs(2));
        }
    }
}
