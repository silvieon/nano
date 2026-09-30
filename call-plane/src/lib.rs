pub mod node;
pub mod server;
pub mod tools;

pub mod proto {
    tonic::include_proto!("nano.v1");
}

use std::time::Duration;

use serde_json::Value;

#[derive(Debug, Clone)]
pub struct ToolContext {
    pub call_id: String,
    pub task_id: String,
    pub timeout: Duration,
}

#[derive(Debug, Clone)]
pub struct ToolError {
    pub category: String,
    pub code: String,
    pub message: String,
    pub retryable: bool,
    pub details: Value,
}

impl ToolError {
    pub fn invalid_argument(message: impl Into<String>) -> Self {
        Self { category: "semantic".into(), code: "INVALID_ARGUMENT".into(), message: message.into(), retryable: false, details: Value::Null }
    }

    pub fn not_found(message: impl Into<String>) -> Self {
        Self { category: "execution".into(), code: "NOT_FOUND".into(), message: message.into(), retryable: false, details: Value::Null }
    }

    pub fn unavailable(message: impl Into<String>) -> Self {
        Self { category: "transport".into(), code: "NODE_UNAVAILABLE".into(), message: message.into(), retryable: true, details: Value::Null }
    }

    pub fn internal(message: impl Into<String>) -> Self {
        Self { category: "execution".into(), code: "INTERNAL".into(), message: message.into(), retryable: false, details: Value::Null }
    }
}

#[async_trait::async_trait]
pub trait Tool: Send + Sync {
    fn service(&self) -> &'static str;
    fn operation(&self) -> &'static str;
    fn description(&self) -> &'static str;
    fn input_schema(&self) -> &'static str;
    fn output_schema(&self) -> &'static str;
    fn long_running(&self) -> bool { false }
    fn supports_progress(&self) -> bool { false }
    fn supports_heartbeat(&self) -> bool { false }
    fn supports_cancel(&self) -> bool { false }

    async fn execute(
        &self,
        ctx: ToolContext,
        arguments: Value,
    ) -> Result<Value, ToolError>;
}
