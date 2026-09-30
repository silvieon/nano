use std::{pin::Pin, sync::Arc, time::Duration};

use serde_json::Value;
use tokio::sync::{broadcast, RwLock};
use tokio_stream::{
    wrappers::{BroadcastStream, ReceiverStream},
    Stream, StreamExt,
};
use tonic::{Request, Response, Status};
use uuid::Uuid;

use crate::{
    node::LocalNode,
    proto::{
        self,
        call_event::Payload,
        call_plane_server::{CallPlane, CallPlaneServer},
    },
    ToolContext,
};

#[derive(Clone)]
pub struct CallPlaneServerImpl {
    node: LocalNode,
    generation: Arc<RwLock<u64>>,
    updates: broadcast::Sender<proto::CapabilityUpdate>,
}

impl CallPlaneServerImpl {
    pub fn new(node: LocalNode) -> Self {
        let (updates, _) = broadcast::channel(32);

        Self {
            node,
            generation: Arc::new(RwLock::new(1)),
            updates,
        }
    }

    pub async fn capabilities(&self) -> proto::Capabilities {
        proto::Capabilities {
            generation: *self.generation.read().await,
            capabilities: self.node.capabilities().await,
        }
    }
}

type EventStream =
    Pin<Box<dyn Stream<Item = Result<proto::CallEvent, Status>> + Send + 'static>>;

fn accepted(call_id: String) -> proto::CallEvent {
    proto::CallEvent {
        call_id,
        kind: proto::CallEventKind::Accepted as i32,
        payload: None,
    }
}

fn running(call_id: String) -> proto::CallEvent {
    proto::CallEvent {
        call_id,
        kind: proto::CallEventKind::Running as i32,
        payload: None,
    }
}

fn output(call_id: String, output: Vec<u8>) -> proto::CallEvent {
    proto::CallEvent {
        call_id,
        kind: proto::CallEventKind::Output as i32,
        payload: Some(Payload::Output(output)),
    }
}

fn failed(call_id: String, error: proto::CallError) -> proto::CallEvent {
    proto::CallEvent {
        call_id,
        kind: proto::CallEventKind::Failed as i32,
        payload: Some(Payload::Error(error)),
    }
}

fn completed(call_id: String) -> proto::CallEvent {
    proto::CallEvent {
        call_id,
        kind: proto::CallEventKind::Completed as i32,
        payload: None,
    }
}

#[tonic::async_trait]
impl CallPlane for CallPlaneServerImpl {
    type ExecuteStream = EventStream;

    type WatchCapabilitiesStream =
        Pin<Box<dyn Stream<Item = Result<proto::CapabilityUpdate, Status>> + Send + 'static>>;

    async fn execute(
        &self,
        request: Request<proto::CallRequest>,
    ) -> Result<Response<Self::ExecuteStream>, Status> {
        let request = request.into_inner();

        let call_id = if request.call_id.is_empty() {
            Uuid::new_v4().to_string()
        } else {
            request.call_id.clone()
        };

        let tool = self
            .node
            .get(&request.service, &request.operation)
            .await
            .ok_or_else(|| {
                Status::not_found(format!(
                    "capability unavailable: {}.{}",
                    request.service, request.operation
                ))
            })?;

        let arguments: Value = serde_json::from_slice(&request.arguments)
            .map_err(|e| Status::invalid_argument(format!("arguments must be JSON: {e}")))?;

        let timeout = Duration::from_millis(if request.timeout_ms == 0 {
            30_000
        } else {
            request.timeout_ms
        });

        let (tx, rx) = tokio::sync::mpsc::channel(16);

        let ctx = ToolContext {
            call_id: call_id.clone(),
            task_id: request.task_id,
            timeout,
        };

        let accepted = accepted(call_id.clone());

        tx.send(Ok(accepted))
            .await
            .map_err(|_| Status::cancelled("caller disconnected"))?;

        let running = running(call_id.clone());

        tx.send(Ok(running))
            .await
            .map_err(|_| Status::cancelled("caller disconnected"))?;

        tokio::spawn(async move {
            let result =
                tokio::time::timeout(ctx.timeout, tool.execute(ctx.clone(), arguments)).await;

            let event = match result {
                Ok(Ok(value)) => {
                    let output_bytes = serde_json::to_vec(&value)
                        .unwrap_or_else(|e| format!("{{\"error\":\"{e}\"}}").into_bytes());
                    
                    output(call_id.clone(), output_bytes)
                }

                Ok(Err(error)) => failed(
                    call_id.clone(),
                    proto::CallError {
                        category: error.category,
                        code: error.code,
                        message: error.message,
                        retryable: error.retryable,
                        details: serde_json::to_vec(&error.details).unwrap_or_default(),
                    },
                ),

                Err(_) => failed(
                    call_id.clone(),
                    proto::CallError {
                        category: "execution".into(),
                        code: "TIMEOUT".into(),
                        message: "tool execution timed out".into(),
                        retryable: true,
                        details: Vec::new(),
                    },
                ),
            };

            let failed_event = event.kind == proto::CallEventKind::Failed as i32;

            if tx.send(Ok(event)).await.is_err() {
                return;
            }

            if !failed_event {
                let completed = completed(call_id);
                let _ = tx.send(Ok(completed)).await;
            }
        });

        Ok(Response::new(
            Box::pin(ReceiverStream::new(rx)) as Self::ExecuteStream
        ))
    }

    async fn get_capabilities(
        &self,
        _request: Request<proto::GetCapabilitiesRequest>,
    ) -> Result<Response<proto::Capabilities>, Status> {
        Ok(Response::new(self.capabilities().await))
    }

    async fn watch_capabilities(
        &self,
        _request: Request<proto::WatchCapabilitiesRequest>,
    ) -> Result<Response<Self::WatchCapabilitiesStream>, Status> {
        let rx = self.updates.subscribe();

        let stream = BroadcastStream::new(rx).filter_map(|item| match item {
            Ok(update) => Some(Ok(update)),
            Err(_) => None,
        });

        Ok(Response::new(Box::pin(stream)))
    }

    async fn cancel(
        &self,
        _request: Request<proto::CancelRequest>,
    ) -> Result<Response<proto::CancelResponse>, Status> {
        Ok(Response::new(proto::CancelResponse { accepted: false }))
    }
}

pub async fn serve(
    addr: std::net::SocketAddr,
) -> Result<(), Box<dyn std::error::Error>> {
    let node = LocalNode::with_default_tools();
    let server = CallPlaneServerImpl::new(node);

    tracing::info!(%addr, "nano call plane listening");

    tonic::transport::Server::builder()
        .add_service(CallPlaneServer::new(server))
        .serve(addr)
        .await?;

    Ok(())
}