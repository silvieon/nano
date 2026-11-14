//! Reference Rust implementation of Nano's `ToolService` contract.
//!
//! Minimal by design: one `echo` operation, streaming lifecycle events and
//! in-memory re-attach. Production daemons should use the durable SDK
//! (`daemons/sdk`) or replicate its journal semantics.

#![allow(clippy::result_large_err)]

use std::{
    collections::HashMap,
    net::SocketAddr,
    sync::{Arc, Mutex},
};

use nano_proto::{
    common::{ErrorStatus, FailureClass, TaskState, TaskStatus},
    json,
    service::{
        execution_event::Payload,
        tool_service_server::{ToolService, ToolServiceServer},
        ControlRequest, ControlResponse, DescribeRequest, DescribeResponse, ExecuteRequest,
        ExecuteResponse, ExecutionEvent, HeartbeatEvent, OperationDescriptor, OutputEvent,
        StatusEvent,
    },
    time,
};
use tonic::{transport::Server, Request, Response, Status};
use uuid::Uuid;

type EventLog = HashMap<(String, u32), Vec<ExecutionEvent>>;

#[derive(Clone, Default)]
struct EchoDaemon {
    instance_id: String,
    /// (task_id, attempt) -> completed event log, for idempotent re-attach.
    completed: Arc<Mutex<EventLog>>,
}

fn event(task_id: &str, sequence: u64, payload: Payload) -> ExecutionEvent {
    ExecutionEvent {
        event_id: Uuid::new_v4().to_string(),
        task_id: task_id.to_string(),
        sequence,
        timestamp: Some(time::now()),
        payload: Some(payload),
    }
}

fn status(state: TaskState, attempt: u32, message: &str) -> Payload {
    Payload::Status(StatusEvent {
        state: state as i32,
        attempt,
        phase: "execute".into(),
        message: message.into(),
    })
}

impl EchoDaemon {
    fn run(&self, req: &ExecuteRequest) -> Vec<ExecutionEvent> {
        let key = (req.task_id.clone(), req.attempt);
        if let Some(events) = self.completed.lock().unwrap().get(&key) {
            return events.clone();
        }
        let args = json::from_opt_struct(req.arguments.as_ref());
        let t = &req.task_id;
        let mut events = vec![
            event(
                t,
                1,
                status(TaskState::Accepted, req.attempt, "task accepted"),
            ),
            event(
                t,
                2,
                status(TaskState::Running, req.attempt, "task running"),
            ),
            event(
                t,
                3,
                Payload::Heartbeat(HeartbeatEvent {
                    phase: "execute".into(),
                    message: "daemon alive".into(),
                }),
            ),
        ];
        match args.get("text").and_then(|v| v.as_str()) {
            Some(text) => {
                let output = json::to_struct(&serde_json::json!({
                    "text": text, "instance_id": self.instance_id,
                }));
                events.push(event(
                    t,
                    4,
                    Payload::Output(OutputEvent {
                        value: Some(output),
                        artifacts: vec![],
                    }),
                ));
                events.push(event(
                    t,
                    5,
                    status(TaskState::Succeeded, req.attempt, "echo completed"),
                ));
            }
            None => {
                events.push(event(
                    t,
                    4,
                    Payload::Error(nano_proto::service::ErrorEvent {
                        error: Some(ErrorStatus {
                            code: "INVALID_ARGUMENT".into(),
                            message: "arguments.text must be a string".into(),
                            failure_class: FailureClass::InvalidInput as i32,
                            retryable: false,
                            details: Default::default(),
                        }),
                    }),
                ));
                events.push(event(
                    t,
                    5,
                    status(TaskState::Failed, req.attempt, "invalid input"),
                ));
            }
        }
        self.completed.lock().unwrap().insert(key, events.clone());
        events
    }
}

#[tonic::async_trait]
impl ToolService for EchoDaemon {
    async fn execute(
        &self,
        request: Request<ExecuteRequest>,
    ) -> Result<Response<ExecuteResponse>, Status> {
        let req = request.into_inner();
        let events = self.run(&req);
        let mut resp = ExecuteResponse {
            task_id: req.task_id.clone(),
            ..Default::default()
        };
        for e in events {
            match e.payload {
                Some(Payload::Output(o)) => resp.output = o.value,
                Some(Payload::Error(err)) => resp.error = err.error,
                Some(Payload::Status(s)) => {
                    resp.status = Some(TaskStatus {
                        state: s.state,
                        attempt: s.attempt,
                        progress: 1.0,
                        phase: s.phase,
                        message: s.message,
                        timestamp: e.timestamp,
                    })
                }
                _ => {}
            }
        }
        Ok(Response::new(resp))
    }

    type ExecuteStreamStream =
        tokio_stream::wrappers::ReceiverStream<Result<ExecutionEvent, Status>>;

    async fn execute_stream(
        &self,
        request: Request<ExecuteRequest>,
    ) -> Result<Response<Self::ExecuteStreamStream>, Status> {
        let req = request.into_inner();
        let events = self.run(&req);
        let (tx, rx) = tokio::sync::mpsc::channel(8);
        tokio::spawn(async move {
            for e in events
                .into_iter()
                .filter(|e| e.sequence > req.after_sequence)
            {
                if tx.send(Ok(e)).await.is_err() {
                    return;
                }
            }
        });
        Ok(Response::new(tokio_stream::wrappers::ReceiverStream::new(
            rx,
        )))
    }

    async fn control(
        &self,
        request: Request<ControlRequest>,
    ) -> Result<Response<ControlResponse>, Status> {
        let req = request.into_inner();
        // Echo executions complete immediately; nothing is ever controllable.
        Ok(Response::new(ControlResponse {
            task_id: req.task_id,
            command_id: req.command_id,
            accepted: false,
            state: TaskState::Unspecified as i32,
            message: "echo operation is already terminal".into(),
        }))
    }

    async fn describe(
        &self,
        _request: Request<DescribeRequest>,
    ) -> Result<Response<DescribeResponse>, Status> {
        Ok(Response::new(DescribeResponse {
            service: "echo".into(),
            version: env!("CARGO_PKG_VERSION").into(),
            instance_id: self.instance_id.clone(),
            operations: vec![OperationDescriptor {
                name: "echo".into(),
                description: "Return the supplied text unchanged.".into(),
                input_schema_json: r#"{"type":"object","required":["text"],"properties":{"text":{"type":"string"}}}"#.into(),
                output_schema_json: r#"{"type":"object","required":["text"],"properties":{"text":{"type":"string"},"instance_id":{"type":"string"}}}"#.into(),
                ..Default::default()
            }],
            supports_streaming: true,
            emits_heartbeats: true,
            ..Default::default()
        }))
    }
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let addr: SocketAddr = std::env::var("NANO_ECHO_ADDR")
        .or_else(|_| std::env::var("NANO_DAEMON_ADDR"))
        .unwrap_or_else(|_| "127.0.0.1:50051".into())
        .parse()?;

    let daemon = EchoDaemon {
        instance_id: std::env::var("HOSTNAME").unwrap_or_else(|_| Uuid::new_v4().to_string()),
        ..Default::default()
    };

    println!("nano echo daemon listening on {addr}");

    Server::builder()
        .add_service(ToolServiceServer::new(daemon))
        .serve_with_shutdown(addr, async {
            tokio::signal::ctrl_c().await.ok();
        })
        .await?;

    Ok(())
}
