//! Simulated executor used by the scheduler CLI and tests.
//!
//! Behaviour is driven by an optional `simulate` object in task arguments:
//!
//! ```json
//! {"simulate": {"outcomes": ["transient_failure", "success"], "failure_class": "transient"}}
//! {"simulate": {"outcome": "timeout"}}
//! {"simulate": {"outcome": "hang"}}            // never completes (timeout/cancel tests)
//! {"simulate": {"delay_ms": 500}}
//! ```
//!
//! Outcome strings: `success`, `hang`, `timeout`, `cancelled`, and any other
//! string is a failure. A failure string containing `permanent` is permanent,
//! `unavailable` is unavailable, otherwise `failure_class` (default
//! `transient`) applies.

use std::{collections::HashMap, sync::Mutex, time::Duration};

use async_trait::async_trait;
use serde_json::{json, Value};
use tokio_util::sync::CancellationToken;

use crate::{Executor, FailureClass, TaskCall, TaskError, TaskOutcome, TaskSuccess, ToolEventSink};

#[derive(Debug, Default)]
pub struct SimulatedExecutor {
    pub default_delay_ms: u64,
    /// Every call observed, in dispatch order (for tests).
    pub calls: Mutex<Vec<TaskCall>>,
    /// Peak concurrent executions per service (for tests).
    active: Mutex<HashMap<String, (usize, usize)>>,
}

impl SimulatedExecutor {
    pub fn new(default_delay_ms: u64) -> Self {
        Self {
            default_delay_ms,
            ..Default::default()
        }
    }

    pub fn peak_concurrency(&self, service: &str) -> usize {
        self.active
            .lock()
            .unwrap()
            .get(service)
            .map(|(_, peak)| *peak)
            .unwrap_or(0)
    }

    fn enter(&self, service: &str) {
        let mut active = self.active.lock().unwrap();
        let entry = active.entry(service.to_string()).or_default();
        entry.0 += 1;
        entry.1 = entry.1.max(entry.0);
    }

    fn exit(&self, service: &str) {
        if let Some(entry) = self.active.lock().unwrap().get_mut(service) {
            entry.0 -= 1;
        }
    }
}

pub fn outcome_for(arguments: &Value, attempt: u32) -> String {
    let Some(simulate) = arguments.get("simulate") else {
        return "success".into();
    };
    if let Some(list) = simulate.get("outcomes").and_then(Value::as_array) {
        return list
            .get(attempt.saturating_sub(1) as usize)
            .and_then(Value::as_str)
            .unwrap_or("success")
            .to_string();
    }
    simulate
        .get("outcome")
        .and_then(Value::as_str)
        .unwrap_or("success")
        .to_string()
}

fn failure_class(arguments: &Value, outcome: &str) -> FailureClass {
    if outcome.contains("permanent") {
        return FailureClass::Permanent;
    }
    if outcome.contains("unavailable") {
        return FailureClass::Unavailable;
    }
    let class = arguments
        .get("simulate")
        .and_then(|s| s.get("failure_class"))
        .and_then(Value::as_str)
        .unwrap_or("transient");
    serde_json::from_value(json!(class)).unwrap_or(FailureClass::Transient)
}

struct Guard<'a>(&'a SimulatedExecutor, String);
impl Drop for Guard<'_> {
    fn drop(&mut self) {
        self.0.exit(&self.1);
    }
}

#[async_trait]
impl Executor for SimulatedExecutor {
    type ToolEvent = ();

    async fn execute(
        &self,
        call: TaskCall,
        _events: ToolEventSink<()>,
        cancel: CancellationToken,
    ) -> TaskOutcome {
        self.calls.lock().unwrap().push(call.clone());
        self.enter(&call.service);
        let _guard = Guard(self, call.service.clone());

        let delay = call
            .arguments
            .get("simulate")
            .and_then(|s| s.get("delay_ms"))
            .and_then(Value::as_u64)
            .unwrap_or(self.default_delay_ms);

        let outcome = outcome_for(&call.arguments, call.attempt);

        if outcome == "hang" {
            cancel.cancelled().await;
            return Err(TaskError::cancelled("cancelled while hanging"));
        }

        if delay == 0 {
            // A zero-length timer still costs one OS timer tick (~15 ms on
            // Windows); yield instead so benchmarks measure the engine.
            tokio::task::yield_now().await;
        } else {
            tokio::select! {
                _ = cancel.cancelled() => return Err(TaskError::cancelled("cancelled")),
                _ = tokio::time::sleep(Duration::from_millis(delay)) => {}
            }
        }

        match outcome.as_str() {
            "success" => Ok(TaskSuccess {
                output: json!({
                    "task_id": call.task_id,
                    "service": call.service,
                    "operation": call.operation,
                    "attempt": call.attempt,
                    "arguments": call.arguments,
                }),
                artifacts: vec![],
            }),
            "timeout" => Err(TaskError::timeout(call.timeout_ms)),
            "cancelled" => Err(TaskError::cancelled("simulated cancellation")),
            other => {
                let class = failure_class(&call.arguments, other);
                Err(TaskError::new(
                    class,
                    "SIMULATED_FAILURE",
                    format!("simulated outcome {other:?}"),
                ))
            }
        }
    }
}
