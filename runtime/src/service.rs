//! `RuntimeService` gRPC implementation.

use std::{pin::Pin, sync::Arc};

use futures::Stream;
use nano_proto::{
    runtime::{self as rt, runtime_service_server::RuntimeService},
    service::ControlCommand,
};
use tokio::sync::{broadcast, mpsc};
use tokio_stream::wrappers::ReceiverStream;
use tonic::{Request, Response, Status};

use crate::Runtime;

pub struct RuntimeApi {
    pub runtime: Arc<Runtime>,
}

type EventStream = Pin<Box<dyn Stream<Item = Result<rt::RuntimeEvent, Status>> + Send>>;

fn is_terminal_plan_event(e: &rt::RuntimeEvent) -> bool {
    matches!(
        &e.payload,
        Some(rt::runtime_event::Payload::PlanState(p)) if p.state != rt::PlanState::Running as i32
    )
}

impl RuntimeApi {
    /// Replay stored events after `after`, then (optionally) follow live
    /// events until the plan finishes. `task_filter` narrows to one task.
    async fn stream(
        &self,
        plan_id: String,
        after: u64,
        follow: bool,
        task_filter: Option<String>,
    ) -> Result<EventStream, Status> {
        let (tx, rx) = mpsc::channel::<Result<rt::RuntimeEvent, Status>>(256);
        let matches = move |e: &rt::RuntimeEvent, filter: &Option<String>| match filter {
            Some(t) => e.task_id == *t || is_terminal_plan_event(e),
            None => true,
        };

        let Some(entry) = self.runtime.plan(&plan_id) else {
            // Not live in memory: serve history from the event store.
            let events = self
                .runtime
                .store
                .load_events(plan_id.clone(), after, None)
                .await
                .map_err(|e| Status::internal(e.to_string()))?;
            if events.is_empty()
                && self
                    .runtime
                    .store
                    .load_plan(plan_id.clone())
                    .await
                    .ok()
                    .flatten()
                    .is_none()
            {
                return Err(Status::not_found(format!("unknown plan {plan_id}")));
            }
            tokio::spawn(async move {
                for e in events.into_iter().filter(|e| matches(e, &task_filter)) {
                    if tx.send(Ok(e)).await.is_err() {
                        return;
                    }
                }
            });
            return Ok(Box::pin(ReceiverStream::new(rx)));
        };

        let (backlog, mut live, finished) = entry.attach(after);
        tokio::spawn(async move {
            let mut last = after;
            for e in backlog {
                last = last.max(e.sequence);
                let done = is_terminal_plan_event(&e);
                if matches(&e, &task_filter) && tx.send(Ok(e)).await.is_err() {
                    return;
                }
                if done {
                    return;
                }
            }
            if !follow || finished {
                return;
            }
            loop {
                match live.recv().await {
                    Ok(e) => {
                        // Sequence 0 = unsequenced live telemetry (heartbeats).
                        if e.sequence != 0 && e.sequence <= last {
                            continue;
                        }
                        last = last.max(e.sequence);
                        let done = is_terminal_plan_event(&e);
                        if matches(&e, &task_filter) && tx.send(Ok(e)).await.is_err() {
                            return;
                        }
                        if done {
                            return;
                        }
                    }
                    Err(broadcast::error::RecvError::Lagged(_)) => {
                        // Slow consumer: catch up from the retained log.
                        for e in entry.events_after(last) {
                            last = last.max(e.sequence);
                            let done = is_terminal_plan_event(&e);
                            if matches(&e, &task_filter) && tx.send(Ok(e)).await.is_err() {
                                return;
                            }
                            if done {
                                return;
                            }
                        }
                    }
                    Err(broadcast::error::RecvError::Closed) => return,
                }
            }
        });
        Ok(Box::pin(ReceiverStream::new(rx)))
    }
}

#[tonic::async_trait]
impl RuntimeService for RuntimeApi {
    async fn submit_plan(
        &self,
        request: Request<rt::SubmitPlanRequest>,
    ) -> Result<Response<rt::SubmitPlanResponse>, Status> {
        let (plan_id, created) = self
            .runtime
            .submit(request.into_inner())
            .await
            .map_err(|e| match e {
                crate::SubmitError::Invalid(m) => Status::invalid_argument(m),
                other => Status::internal(other.to_string()),
            })?;
        let state = self
            .runtime
            .plan(&plan_id)
            .map(|p| p.snapshot().state)
            .unwrap_or(rt::PlanState::Running as i32);
        Ok(Response::new(rt::SubmitPlanResponse {
            plan_id,
            state,
            created,
        }))
    }

    async fn submit_task(
        &self,
        request: Request<rt::SubmitTaskRequest>,
    ) -> Result<Response<rt::SubmitTaskResponse>, Status> {
        let req = request.into_inner();
        let task = req
            .task
            .ok_or_else(|| Status::invalid_argument("task is required"))?;
        let task_id = task.task_id.clone();
        let (plan_id, _) = self
            .runtime
            .submit(rt::SubmitPlanRequest {
                plan_id: req.plan_id,
                tasks: vec![task],
                options: None,
            })
            .await
            .map_err(|e| Status::invalid_argument(e.to_string()))?;
        let state = self
            .runtime
            .plan(&plan_id)
            .and_then(|p| p.task(&task_id))
            .map(|t| t.state)
            .unwrap_or_default();
        Ok(Response::new(rt::SubmitTaskResponse {
            plan_id,
            task_id,
            state,
        }))
    }

    async fn get_plan(
        &self,
        request: Request<rt::GetPlanRequest>,
    ) -> Result<Response<rt::PlanSnapshot>, Status> {
        let id = request.into_inner().plan_id;
        self.runtime
            .get_plan(&id)
            .await
            .map(Response::new)
            .ok_or_else(|| Status::not_found(format!("unknown plan {id}")))
    }

    async fn list_plans(
        &self,
        request: Request<rt::ListPlansRequest>,
    ) -> Result<Response<rt::ListPlansResponse>, Status> {
        let req = request.into_inner();
        let rows = self
            .runtime
            .store
            .list_plans(if req.limit == 0 { 50 } else { req.limit }, req.active_only)
            .await
            .map_err(|e| Status::internal(e.to_string()))?;
        let mut plans = Vec::with_capacity(rows.len());
        for row in rows {
            if let Some(p) = self.runtime.get_plan(&row.plan_id).await {
                plans.push(p);
            }
        }
        Ok(Response::new(rt::ListPlansResponse { plans }))
    }

    async fn get_task(
        &self,
        request: Request<rt::GetTaskRequest>,
    ) -> Result<Response<rt::GetTaskResponse>, Status> {
        let req = request.into_inner();
        let plan = self
            .runtime
            .get_plan(&req.plan_id)
            .await
            .ok_or_else(|| Status::not_found("unknown plan"))?;
        let task = plan
            .tasks
            .into_iter()
            .find(|t| t.task_id == req.task_id)
            .ok_or_else(|| Status::not_found("unknown task"))?;
        Ok(Response::new(rt::GetTaskResponse { task: Some(task) }))
    }

    async fn control_task(
        &self,
        request: Request<rt::ControlTaskRequest>,
    ) -> Result<Response<rt::ControlTaskResponse>, Status> {
        let req = request.into_inner();
        let entry = self
            .runtime
            .plan(&req.plan_id)
            .ok_or_else(|| Status::not_found("plan is not active"))?;
        let command = ControlCommand::try_from(req.command).unwrap_or(ControlCommand::Unspecified);
        match command {
            ControlCommand::Cancel => {
                let accepted = entry
                    .engine_handle()
                    .map(|h| h.cancel_task(req.task_id.clone(), req.reason.clone()))
                    .unwrap_or(false);
                Ok(Response::new(rt::ControlTaskResponse {
                    task_id: req.task_id,
                    command_id: req.command_id,
                    accepted,
                    state: 0,
                    message: "cancellation requested".into(),
                }))
            }
            ControlCommand::Pause | ControlCommand::Resume => {
                let key = format!("{}/{}", req.plan_id, req.task_id);
                let resp = self
                    .runtime
                    .executor
                    .control(&key, command, &req.command_id, &req.reason)
                    .await?;
                Ok(Response::new(rt::ControlTaskResponse {
                    task_id: req.task_id,
                    command_id: resp.command_id,
                    accepted: resp.accepted,
                    state: resp.state,
                    message: resp.message,
                }))
            }
            ControlCommand::Unspecified => Err(Status::invalid_argument("command is required")),
        }
    }

    async fn cancel_plan(
        &self,
        request: Request<rt::CancelPlanRequest>,
    ) -> Result<Response<rt::CancelPlanResponse>, Status> {
        let req = request.into_inner();
        let entry = self
            .runtime
            .plan(&req.plan_id)
            .ok_or_else(|| Status::not_found("plan is not active"))?;
        let reason = if req.reason.is_empty() {
            "cancelled by client".to_string()
        } else {
            req.reason
        };
        let accepted = !entry.is_finished()
            && entry
                .engine_handle()
                .map(|h| h.cancel_plan(reason))
                .unwrap_or(false);
        Ok(Response::new(rt::CancelPlanResponse {
            plan_id: req.plan_id,
            accepted,
            state: entry.snapshot().state,
        }))
    }

    type StreamPlanEventsStream = EventStream;

    async fn stream_plan_events(
        &self,
        request: Request<rt::StreamPlanEventsRequest>,
    ) -> Result<Response<Self::StreamPlanEventsStream>, Status> {
        let req = request.into_inner();
        Ok(Response::new(
            self.stream(req.plan_id, req.after_sequence, req.follow, None)
                .await?,
        ))
    }

    type StreamTaskEventsStream = EventStream;

    async fn stream_task_events(
        &self,
        request: Request<rt::StreamTaskEventsRequest>,
    ) -> Result<Response<Self::StreamTaskEventsStream>, Status> {
        let req = request.into_inner();
        Ok(Response::new(
            self.stream(
                req.plan_id,
                req.after_sequence,
                req.follow,
                Some(req.task_id),
            )
            .await?,
        ))
    }

    async fn register_service(
        &self,
        request: Request<rt::RegisterServiceRequest>,
    ) -> Result<Response<rt::RegisterServiceResponse>, Status> {
        let req = request.into_inner();
        if req.service.is_empty() || req.endpoints.is_empty() {
            return Err(Status::invalid_argument(
                "service and endpoints are required",
            ));
        }
        self.runtime
            .registry()
            .register(&req.service, &req.endpoints, req.descriptor.clone());
        if req.descriptor.is_none() {
            let exec = self.runtime.executor.clone();
            tokio::spawn(async move { exec.refresh_descriptors(false).await });
        }
        tracing::info!(service = %req.service, endpoints = ?req.endpoints, "service registered");
        Ok(Response::new(rt::RegisterServiceResponse {
            accepted: true,
        }))
    }

    async fn list_services(
        &self,
        _request: Request<rt::ListServicesRequest>,
    ) -> Result<Response<rt::ListServicesResponse>, Status> {
        // Opportunistically fill in missing descriptors (bounded by Describe timeouts).
        self.runtime.executor.refresh_descriptors(false).await;
        let services = self
            .runtime
            .registry()
            .list()
            .into_iter()
            .map(|r| rt::ServiceEntry {
                service: r.service,
                endpoints: r.endpoints,
                descriptor: r.descriptor,
                source: r.source.as_str().into(),
            })
            .collect();
        Ok(Response::new(rt::ListServicesResponse { services }))
    }
}
