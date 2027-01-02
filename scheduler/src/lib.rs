//! Nano scheduler engine.
//!
//! Deterministic DAG execution over a [`RuntimePlan`]. The engine owns task
//! state, readiness, bounded concurrency, retries with backoff, timeouts,
//! cancellation and failure propagation. It does **not** know how work is
//! performed: that is delegated to an [`Executor`] (the call plane's gRPC
//! executor in production, [`sim::SimulatedExecutor`] in tests and the CLI).
//!
//! The engine is event driven. Readiness is tracked with in-degree counters
//! and an adjacency list, completions arrive through a `JoinSet`, and the
//! loop sleeps only while it is waiting for a completion or a control
//! command — there is no polling.

pub mod plan;
pub mod refs;
pub mod sim;

use std::{
    collections::{HashMap, VecDeque},
    sync::Arc,
    time::Duration,
};

use async_trait::async_trait;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use tokio::{sync::mpsc, task::JoinSet};
use tokio_util::sync::CancellationToken;

pub use plan::{validate_plan, PlanError, RuntimePlan, RuntimeTask};

// ---------------------------------------------------------------------------
// Task outcome model
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Hash)]
#[serde(rename_all = "snake_case")]
pub enum FailureClass {
    Transient,
    Permanent,
    Timeout,
    Cancelled,
    InvalidInput,
    Unavailable,
    Resource,
}

impl FailureClass {
    /// Default retry policy per failure class. Executors may override per
    /// error with [`TaskError::retryable`].
    pub fn default_retryable(self) -> bool {
        matches!(
            self,
            FailureClass::Transient
                | FailureClass::Timeout
                | FailureClass::Unavailable
                | FailureClass::Resource
        )
    }

    pub fn as_str(self) -> &'static str {
        match self {
            FailureClass::Transient => "transient",
            FailureClass::Permanent => "permanent",
            FailureClass::Timeout => "timeout",
            FailureClass::Cancelled => "cancelled",
            FailureClass::InvalidInput => "invalid_input",
            FailureClass::Unavailable => "unavailable",
            FailureClass::Resource => "resource",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TaskError {
    pub class: FailureClass,
    pub code: String,
    pub message: String,
    pub retryable: bool,
}

impl TaskError {
    pub fn new(class: FailureClass, code: impl Into<String>, message: impl Into<String>) -> Self {
        Self {
            class,
            code: code.into(),
            message: message.into(),
            retryable: class.default_retryable(),
        }
    }

    pub fn timeout(ms: u64) -> Self {
        Self::new(
            FailureClass::Timeout,
            "TIMEOUT",
            format!("attempt exceeded {ms} ms"),
        )
    }

    pub fn cancelled(reason: impl Into<String>) -> Self {
        let mut e = Self::new(FailureClass::Cancelled, "CANCELLED", reason);
        e.retryable = false;
        e
    }
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct TaskSuccess {
    pub output: Value,
    /// JSON-encoded artifact references (executor specific shape).
    #[serde(default)]
    pub artifacts: Vec<Value>,
}

pub type TaskOutcome = Result<TaskSuccess, TaskError>;

/// One attempt of one task, with `{"ref": ...}` arguments already resolved.
#[derive(Debug, Clone)]
pub struct TaskCall {
    pub plan_id: String,
    pub task_id: String,
    pub service: String,
    pub operation: String,
    pub arguments: Value,
    pub attempt: u32,
    pub timeout_ms: u64,
    pub object_key: String,
}

impl TaskCall {
    /// Globally unique execution key used for daemon-side de-duplication.
    pub fn execution_key(&self) -> String {
        format!("{}/{}", self.plan_id, self.task_id)
    }
}

/// Channel through which an executor can surface tool-level events
/// (progress, heartbeats, raw daemon events) while a task runs.
pub type ToolEventSink<E> = mpsc::UnboundedSender<EngineEvent<E>>;

#[async_trait]
pub trait Executor: Send + Sync + 'static {
    type ToolEvent: Send + Sync + std::fmt::Debug + 'static;

    async fn execute(
        &self,
        call: TaskCall,
        events: ToolEventSink<Self::ToolEvent>,
        cancel: CancellationToken,
    ) -> TaskOutcome;

    /// Called when the engine stops waiting for an attempt (timeout or
    /// cancellation). Remote executors use it to send a best-effort cancel,
    /// because dropping a stream must never cancel remote work implicitly.
    async fn abandon(&self, _call: &TaskCall, _reason: &str) {}
}

// ---------------------------------------------------------------------------
// Engine events
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Hash)]
#[serde(rename_all = "snake_case")]
pub enum TaskState {
    Pending,
    Ready,
    Running,
    Succeeded,
    Failed,
    Cancelled,
    Skipped,
}

impl TaskState {
    pub fn is_terminal(self) -> bool {
        matches!(
            self,
            TaskState::Succeeded | TaskState::Failed | TaskState::Cancelled | TaskState::Skipped
        )
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PlanState {
    Succeeded,
    Failed,
    Cancelled,
}

#[derive(Debug, Clone, Serialize)]
#[serde(tag = "event", rename_all = "snake_case")]
pub enum EngineEvent<E> {
    Ready {
        task_id: String,
    },
    Started {
        task_id: String,
        attempt: u32,
        call_arguments: Value,
    },
    AttemptFailed {
        task_id: String,
        attempt: u32,
        error: TaskError,
    },
    RetryScheduled {
        task_id: String,
        next_attempt: u32,
        remaining: u32,
        delay_ms: u64,
    },
    Succeeded {
        task_id: String,
        attempt: u32,
        result: TaskSuccess,
    },
    Failed {
        task_id: String,
        attempt: u32,
        error: TaskError,
    },
    Skipped {
        task_id: String,
        cause: String,
    },
    Cancelled {
        task_id: String,
        reason: String,
    },
    #[serde(skip)]
    Tool {
        task_id: String,
        event: E,
    },
    PlanFinished {
        state: PlanState,
    },
}

impl<E> EngineEvent<E> {
    pub fn task_id(&self) -> Option<&str> {
        match self {
            EngineEvent::Ready { task_id }
            | EngineEvent::Started { task_id, .. }
            | EngineEvent::AttemptFailed { task_id, .. }
            | EngineEvent::RetryScheduled { task_id, .. }
            | EngineEvent::Succeeded { task_id, .. }
            | EngineEvent::Failed { task_id, .. }
            | EngineEvent::Skipped { task_id, .. }
            | EngineEvent::Cancelled { task_id, .. }
            | EngineEvent::Tool { task_id, .. } => Some(task_id),
            EngineEvent::PlanFinished { .. } => None,
        }
    }
}

// ---------------------------------------------------------------------------
// Configuration, resume state, control
// ---------------------------------------------------------------------------

#[derive(Debug, Clone)]
pub struct EngineConfig {
    /// Maximum concurrently running attempts across the plan. 0 = unlimited.
    pub max_concurrency: usize,
    /// Per-service concurrency caps (e.g. one printer job at a time).
    pub service_limits: HashMap<String, usize>,
    /// Stop launching new work (and cancel running work) after a failure.
    pub fail_fast: bool,
    /// Exponential retry backoff: base * 2^(attempt-1), capped.
    pub retry_backoff_base_ms: u64,
    pub retry_backoff_max_ms: u64,
}

impl Default for EngineConfig {
    fn default() -> Self {
        Self {
            max_concurrency: 0,
            service_limits: HashMap::new(),
            fail_fast: false,
            retry_backoff_base_ms: 200,
            retry_backoff_max_ms: 10_000,
        }
    }
}

impl EngineConfig {
    fn backoff(&self, failed_attempt: u32) -> u64 {
        if self.retry_backoff_base_ms == 0 {
            return 0;
        }
        let shift = failed_attempt.saturating_sub(1).min(16);
        self.retry_backoff_base_ms
            .saturating_mul(1u64 << shift)
            .min(self.retry_backoff_max_ms)
    }
}

/// State carried over when a plan is resumed after a runtime restart.
#[derive(Debug, Clone)]
pub enum ResumeState {
    Succeeded(TaskSuccess),
    Failed(TaskError),
    Cancelled(String),
    Skipped(String),
    /// Was running at `attempt`; re-dispatching the same attempt lets a
    /// durable daemon re-attach instead of re-executing.
    InFlight {
        attempt: u32,
    },
}

#[derive(Debug)]
enum Control {
    CancelPlan(String),
    CancelTask(String, String),
}

/// Cheap, cloneable handle used to control a running engine.
#[derive(Debug, Clone)]
pub struct EngineHandle {
    tx: mpsc::UnboundedSender<Control>,
}

impl EngineHandle {
    pub fn cancel_plan(&self, reason: impl Into<String>) -> bool {
        self.tx.send(Control::CancelPlan(reason.into())).is_ok()
    }

    pub fn cancel_task(&self, task_id: impl Into<String>, reason: impl Into<String>) -> bool {
        self.tx
            .send(Control::CancelTask(task_id.into(), reason.into()))
            .is_ok()
    }
}

#[derive(Debug, Clone)]
pub struct PlanReport {
    pub state: PlanState,
    pub states: HashMap<String, TaskState>,
    pub outputs: HashMap<String, Value>,
}

// ---------------------------------------------------------------------------
// Engine
// ---------------------------------------------------------------------------

enum Completion {
    Finished {
        idx: usize,
        attempt: u32,
        outcome: TaskOutcome,
    },
    RetryDue {
        idx: usize,
    },
}

pub struct Engine<X: Executor> {
    plan_id: String,
    tasks: Vec<RuntimeTask>,
    executor: Arc<X>,
    config: EngineConfig,
    resume: HashMap<String, ResumeState>,
    control_rx: Option<mpsc::UnboundedReceiver<Control>>,
    events: ToolEventSink<X::ToolEvent>,
}

impl<X: Executor> Engine<X> {
    /// Build an engine for a validated plan. Returns the engine and a control
    /// handle; events are delivered to `events`.
    pub fn new(
        plan_id: impl Into<String>,
        plan: RuntimePlan,
        executor: Arc<X>,
        config: EngineConfig,
        events: ToolEventSink<X::ToolEvent>,
    ) -> Result<(Self, EngineHandle), PlanError> {
        validate_plan(&plan)?;
        let plan = plan::normalize(plan);
        let (tx, control_rx) = mpsc::unbounded_channel();
        Ok((
            Self {
                plan_id: plan_id.into(),
                tasks: plan.tasks,
                executor,
                config,
                resume: HashMap::new(),
                control_rx: Some(control_rx),
                events,
            },
            EngineHandle { tx },
        ))
    }

    pub fn with_resume(mut self, resume: HashMap<String, ResumeState>) -> Self {
        self.resume = resume;
        self
    }

    pub async fn run(mut self) -> PlanReport {
        let mut control_rx = self.control_rx.take().expect("engine runs once");
        let n = self.tasks.len();
        let index: HashMap<String, usize> = self
            .tasks
            .iter()
            .enumerate()
            .map(|(i, t)| (t.id.clone(), i))
            .collect();

        let mut dependents: Vec<Vec<usize>> = vec![Vec::new(); n];
        let mut indegree: Vec<usize> = vec![0; n];
        for (i, task) in self.tasks.iter().enumerate() {
            for dep in &task.depends_on {
                let d = index[dep];
                dependents[d].push(i);
                indegree[i] += 1;
            }
        }

        let mut states = vec![TaskState::Pending; n];
        let mut attempts = vec![0u32; n];
        let mut outputs: HashMap<String, Value> = HashMap::new();
        let mut tokens: Vec<Option<CancellationToken>> = vec![None; n];
        let mut running_calls: Vec<Option<TaskCall>> = vec![None; n];
        let mut ready: VecDeque<usize> = VecDeque::new();
        let mut join: JoinSet<Completion> = JoinSet::new();
        let mut running = 0usize;
        let mut running_by_service: HashMap<String, usize> = HashMap::new();
        let mut plan_cancelled: Option<String> = None;
        let mut halted = false; // fail-fast or plan cancellation: no new launches

        // Apply resume state first so readiness reflects completed work.
        let resume = std::mem::take(&mut self.resume);
        for (task_id, rs) in resume {
            let Some(&i) = index.get(&task_id) else {
                continue;
            };
            match rs {
                ResumeState::Succeeded(result) => {
                    states[i] = TaskState::Succeeded;
                    outputs.insert(task_id, result.output);
                }
                ResumeState::Failed(_) => states[i] = TaskState::Failed,
                ResumeState::Cancelled(_) => states[i] = TaskState::Cancelled,
                ResumeState::Skipped(_) => states[i] = TaskState::Skipped,
                ResumeState::InFlight { attempt } => {
                    // Re-dispatch the same attempt number.
                    attempts[i] = attempt.saturating_sub(1);
                }
            }
        }
        for i in 0..n {
            if states[i] == TaskState::Succeeded {
                for &d in &dependents[i] {
                    indegree[d] -= 1;
                }
            }
        }
        for i in 0..n {
            if matches!(
                states[i],
                TaskState::Failed | TaskState::Cancelled | TaskState::Skipped
            ) {
                self.skip_dependents(i, &dependents, &mut states, &self.tasks[i].id.clone());
            }
        }
        for i in 0..n {
            if states[i] == TaskState::Pending && indegree[i] == 0 {
                states[i] = TaskState::Ready;
                self.emit(EngineEvent::Ready {
                    task_id: self.tasks[i].id.clone(),
                });
                ready.push_back(i);
            }
        }

        loop {
            // ---- launch as much ready work as limits allow ----------------
            if !halted {
                let mut deferred = VecDeque::new();
                while let Some(i) = ready.pop_front() {
                    if states[i] != TaskState::Ready {
                        continue;
                    }
                    if self.config.max_concurrency > 0 && running >= self.config.max_concurrency {
                        deferred.push_back(i);
                        deferred.extend(ready.drain(..));
                        break;
                    }
                    let service = &self.tasks[i].service;
                    let svc_running = running_by_service.get(service).copied().unwrap_or(0);
                    if let Some(&limit) = self.config.service_limits.get(service) {
                        if limit > 0 && svc_running >= limit {
                            deferred.push_back(i);
                            continue;
                        }
                    }

                    attempts[i] += 1;
                    states[i] = TaskState::Running;
                    running += 1;
                    *running_by_service.entry(service.clone()).or_default() += 1;

                    let task = &self.tasks[i];
                    let call = TaskCall {
                        plan_id: self.plan_id.clone(),
                        task_id: task.id.clone(),
                        service: task.service.clone(),
                        operation: task.operation.clone(),
                        arguments: refs::resolve_refs(&task.arguments, &outputs),
                        attempt: attempts[i],
                        timeout_ms: task.timeout_ms,
                        object_key: task.object_key.clone(),
                    };
                    self.emit(EngineEvent::Started {
                        task_id: task.id.clone(),
                        attempt: attempts[i],
                        call_arguments: call.arguments.clone(),
                    });

                    let token = CancellationToken::new();
                    tokens[i] = Some(token.clone());
                    running_calls[i] = Some(call.clone());

                    let executor = self.executor.clone();
                    let sink = self.events.clone();
                    let timeout_ms = task.timeout_ms;
                    join.spawn(async move {
                        let attempt = call.attempt;
                        let fut = executor.execute(call.clone(), sink, token.clone());
                        let outcome = tokio::select! {
                            biased;
                            _ = token.cancelled() => {
                                executor.abandon(&call, "cancelled").await;
                                Err(TaskError::cancelled("cancelled by control request"))
                            }
                            r = tokio::time::timeout(Duration::from_millis(timeout_ms.max(1)), fut) => {
                                match r {
                                    Ok(outcome) => outcome,
                                    Err(_) => {
                                        executor.abandon(&call, "timeout").await;
                                        Err(TaskError::timeout(timeout_ms))
                                    }
                                }
                            }
                        };
                        Completion::Finished { idx: i, attempt, outcome }
                    });
                }
                ready = deferred;
            }

            // ---- termination ----------------------------------------------
            if join.is_empty() {
                // Nothing is running or waiting for a retry timer. Anything
                // still pending/ready can never run (halted plan).
                for (state, task) in states.iter_mut().zip(&self.tasks) {
                    if matches!(state, TaskState::Pending | TaskState::Ready) {
                        let id = task.id.clone();
                        if let Some(reason) = &plan_cancelled {
                            *state = TaskState::Cancelled;
                            self.emit(EngineEvent::Cancelled {
                                task_id: id,
                                reason: reason.clone(),
                            });
                        } else {
                            *state = TaskState::Skipped;
                            self.emit(EngineEvent::Skipped {
                                task_id: id,
                                cause: "plan halted after failure (fail_fast)".into(),
                            });
                        }
                    }
                }
                break;
            }

            // ---- wait for a completion or a control command ----------------
            tokio::select! {
                Some(cmd) = control_rx.recv() => {
                    match cmd {
                        Control::CancelPlan(reason) => {
                            if plan_cancelled.is_none() {
                                plan_cancelled = Some(reason.clone());
                                halted = true;
                                for t in tokens.iter().flatten() {
                                    t.cancel();
                                }
                            }
                        }
                        Control::CancelTask(task_id, reason) => {
                            if let Some(&i) = index.get(&task_id) {
                                match states[i] {
                                    TaskState::Running => {
                                        if let Some(t) = &tokens[i] { t.cancel(); }
                                    }
                                    TaskState::Pending | TaskState::Ready => {
                                        states[i] = TaskState::Cancelled;
                                        self.emit(EngineEvent::Cancelled { task_id: task_id.clone(), reason });
                                        self.skip_dependents(i, &dependents, &mut states, &task_id);
                                    }
                                    _ => {}
                                }
                            }
                        }
                    }
                }
                Some(joined) = join.join_next() => {
                    let completion = match joined {
                        Ok(c) => c,
                        Err(e) => {
                            // A panicking executor must not take the engine down.
                            tracing::error!("executor task panicked: {e}");
                            continue;
                        }
                    };
                    match completion {
                        Completion::RetryDue { idx } => {
                            if states[idx] == TaskState::Ready {
                                if halted {
                                    continue;
                                }
                                ready.push_back(idx);
                            }
                        }
                        Completion::Finished { idx, attempt, outcome } => {
                            running -= 1;
                            if let Some(c) = running_by_service.get_mut(&self.tasks[idx].service) {
                                *c = c.saturating_sub(1);
                            }
                            tokens[idx] = None;
                            running_calls[idx] = None;
                            let task_id = self.tasks[idx].id.clone();

                            match outcome {
                                Ok(result) => {
                                    states[idx] = TaskState::Succeeded;
                                    outputs.insert(task_id.clone(), result.output.clone());
                                    self.emit(EngineEvent::Succeeded { task_id, attempt, result });
                                    for &d in &dependents[idx] {
                                        indegree[d] -= 1;
                                        if indegree[d] == 0 && states[d] == TaskState::Pending {
                                            states[d] = TaskState::Ready;
                                            self.emit(EngineEvent::Ready { task_id: self.tasks[d].id.clone() });
                                            ready.push_back(d);
                                        }
                                    }
                                }
                                Err(error) if error.class == FailureClass::Cancelled => {
                                    states[idx] = TaskState::Cancelled;
                                    self.emit(EngineEvent::Cancelled {
                                        task_id: task_id.clone(),
                                        reason: plan_cancelled.clone().unwrap_or(error.message),
                                    });
                                    self.skip_dependents(idx, &dependents, &mut states, &task_id);
                                }
                                Err(error) => {
                                    self.emit(EngineEvent::AttemptFailed {
                                        task_id: task_id.clone(),
                                        attempt,
                                        error: error.clone(),
                                    });
                                    let retries_used = attempt.saturating_sub(1);
                                    let limit = self.tasks[idx].retry_limit;
                                    if error.retryable && retries_used < limit && !halted {
                                        let delay = self.config.backoff(attempt);
                                        self.emit(EngineEvent::RetryScheduled {
                                            task_id,
                                            next_attempt: attempt + 1,
                                            remaining: limit - retries_used,
                                            delay_ms: delay,
                                        });
                                        states[idx] = TaskState::Ready;
                                        if delay == 0 {
                                            ready.push_back(idx);
                                        } else {
                                            join.spawn(async move {
                                                tokio::time::sleep(Duration::from_millis(delay)).await;
                                                Completion::RetryDue { idx }
                                            });
                                        }
                                    } else {
                                        states[idx] = TaskState::Failed;
                                        self.emit(EngineEvent::Failed { task_id: task_id.clone(), attempt, error });
                                        self.skip_dependents(idx, &dependents, &mut states, &task_id);
                                        if self.config.fail_fast && !halted {
                                            halted = true;
                                            for t in tokens.iter().flatten() {
                                                t.cancel();
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        let state = if plan_cancelled.is_some() {
            PlanState::Cancelled
        } else if states.iter().all(|s| *s == TaskState::Succeeded) {
            PlanState::Succeeded
        } else {
            PlanState::Failed
        };
        self.emit(EngineEvent::PlanFinished { state });

        PlanReport {
            state,
            states: self
                .tasks
                .iter()
                .zip(states)
                .map(|(t, s)| (t.id.clone(), s))
                .collect(),
            outputs,
        }
    }

    fn emit(&self, event: EngineEvent<X::ToolEvent>) {
        let _ = self.events.send(event);
    }

    /// Mark every transitive dependent that has not started as SKIPPED.
    fn skip_dependents(
        &self,
        root: usize,
        dependents: &[Vec<usize>],
        states: &mut [TaskState],
        cause_id: &str,
    ) {
        let mut stack: Vec<usize> = dependents[root].clone();
        while let Some(d) = stack.pop() {
            if matches!(states[d], TaskState::Pending | TaskState::Ready) {
                states[d] = TaskState::Skipped;
                self.emit(EngineEvent::Skipped {
                    task_id: self.tasks[d].id.clone(),
                    cause: format!("upstream task {cause_id:?} did not succeed"),
                });
                stack.extend(dependents[d].iter().copied());
            }
        }
    }
}

#[cfg(test)]
mod tests;
