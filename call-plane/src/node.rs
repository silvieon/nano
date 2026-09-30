use std::{collections::HashMap, sync::Arc};

use tokio::sync::RwLock;

use crate::{tools::default_tools, Tool};

#[derive(Clone)]
pub struct LocalNode {
    tools: Arc<RwLock<HashMap<(String, String), Arc<dyn Tool>>>>,
}

impl LocalNode {
    pub fn with_default_tools() -> Self {
        let mut tools = HashMap::new();
        for tool in default_tools() {
            tools.insert((tool.service().into(), tool.operation().into()), tool);
        }
        Self { tools: Arc::new(RwLock::new(tools)) }
    }

    pub async fn get(&self, service: &str, operation: &str) -> Option<Arc<dyn Tool>> {
        self.tools.read().await.get(&(service.to_owned(), operation.to_owned())).cloned()
    }

    pub async fn capabilities(&self) -> Vec<crate::proto::Capability> {
        self.tools.read().await.values().map(|tool| crate::proto::Capability {
            service: tool.service().into(),
            operation: tool.operation().into(),
            description: tool.description().into(),
            input_schema: tool.input_schema().into(),
            output_schema: tool.output_schema().into(),
            long_running: tool.long_running(),
            supports_progress: tool.supports_progress(),
            supports_heartbeat: tool.supports_heartbeat(),
            supports_cancel: tool.supports_cancel(),
        }).collect()
    }
}
