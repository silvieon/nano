//! Service registry: service name → replica endpoints (+ capabilities).

use std::{collections::HashMap, sync::RwLock};

use nano_proto::service::{DescribeResponse, OperationDescriptor};
use serde_json::Value;

use crate::config::RuntimeConfig;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ServiceSource {
    Static,
    Kubernetes,
    Registered,
}

impl ServiceSource {
    pub fn as_str(self) -> &'static str {
        match self {
            ServiceSource::Static => "static",
            ServiceSource::Kubernetes => "kubernetes",
            ServiceSource::Registered => "registered",
        }
    }
}

#[derive(Debug, Clone)]
pub struct ServiceRecord {
    pub service: String,
    /// Replica endpoints in stable order. For durable-object services this is
    /// the full shard set; routing depends on it.
    pub endpoints: Vec<String>,
    pub descriptor: Option<DescribeResponse>,
    pub source: ServiceSource,
    pub max_concurrency: usize,
}

impl ServiceRecord {
    pub fn operation(&self, name: &str) -> Option<&OperationDescriptor> {
        self.descriptor
            .as_ref()?
            .operations
            .iter()
            .find(|o| o.name == name)
    }

    /// Durable-object key for a call: explicit key, else the operation's
    /// declared key argument, else the service's default object ("").
    pub fn object_key(&self, operation: &str, explicit: &str, arguments: &Value) -> String {
        if !explicit.is_empty() {
            return explicit.to_string();
        }
        let Some(op) = self.operation(operation) else {
            return String::new();
        };
        if op.object_key_argument.is_empty() {
            return String::new();
        }
        match arguments.get(&op.object_key_argument) {
            Some(Value::String(s)) => s.clone(),
            Some(Value::Null) | None => String::new(),
            Some(other) => other.to_string(),
        }
    }
}

#[derive(Debug, Default)]
pub struct Registry {
    services: RwLock<HashMap<String, ServiceRecord>>,
}

impl Registry {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn from_config(config: &RuntimeConfig) -> Self {
        let registry = Self::new();
        {
            let mut map = registry.services.write().unwrap();
            for (name, svc) in &config.services {
                let source = if svc.statefulset.is_some() {
                    ServiceSource::Kubernetes
                } else {
                    ServiceSource::Static
                };
                map.insert(
                    name.clone(),
                    ServiceRecord {
                        service: name.clone(),
                        endpoints: svc.resolved_endpoints(&config.runtime.cluster_domain),
                        descriptor: None,
                        source,
                        max_concurrency: svc.max_concurrency,
                    },
                );
            }
        }
        registry
    }

    pub fn get(&self, service: &str) -> Option<ServiceRecord> {
        self.services.read().unwrap().get(service).cloned()
    }

    pub fn list(&self) -> Vec<ServiceRecord> {
        let mut v: Vec<_> = self.services.read().unwrap().values().cloned().collect();
        v.sort_by(|a, b| a.service.cmp(&b.service));
        v
    }

    pub fn service_limits(&self) -> HashMap<String, usize> {
        self.services
            .read()
            .unwrap()
            .values()
            .filter(|r| r.max_concurrency > 0)
            .map(|r| (r.service.clone(), r.max_concurrency))
            .collect()
    }

    /// Daemon self-registration. Endpoints are merged into the existing set
    /// (de-duplicated, stable order) so replicas can register independently.
    pub fn register(
        &self,
        service: &str,
        endpoints: &[String],
        descriptor: Option<DescribeResponse>,
    ) {
        let mut map = self.services.write().unwrap();
        let record = map
            .entry(service.to_string())
            .or_insert_with(|| ServiceRecord {
                service: service.to_string(),
                endpoints: Vec::new(),
                descriptor: None,
                source: ServiceSource::Registered,
                max_concurrency: 0,
            });
        for ep in endpoints {
            if !record.endpoints.contains(ep) {
                record.endpoints.push(ep.clone());
            }
        }
        if record.source == ServiceSource::Registered {
            record.endpoints.sort();
        }
        if descriptor.is_some() {
            record.descriptor = descriptor;
        }
    }

    pub fn set_descriptor(&self, service: &str, descriptor: DescribeResponse) {
        if let Some(r) = self.services.write().unwrap().get_mut(service) {
            r.descriptor = Some(descriptor);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn describe(op: &str, key_arg: &str) -> DescribeResponse {
        DescribeResponse {
            service: "pronsole".into(),
            operations: vec![OperationDescriptor {
                name: op.into(),
                object_key_argument: key_arg.into(),
                ..Default::default()
            }],
            ..Default::default()
        }
    }

    #[test]
    fn object_key_precedence() {
        let reg = Registry::new();
        reg.register(
            "pronsole",
            &["http://a".into()],
            Some(describe("print", "printer")),
        );
        let r = reg.get("pronsole").unwrap();
        assert_eq!(
            r.object_key("print", "explicit", &json!({"printer": "p1"})),
            "explicit"
        );
        assert_eq!(r.object_key("print", "", &json!({"printer": "p1"})), "p1");
        assert_eq!(r.object_key("print", "", &json!({})), "");
        assert_eq!(r.object_key("status", "", &json!({"printer": "p1"})), "");
    }

    #[test]
    fn registration_merges_replicas_in_stable_order() {
        let reg = Registry::new();
        reg.register("fs", &["http://b".into()], None);
        reg.register("fs", &["http://a".into(), "http://b".into()], None);
        assert_eq!(
            reg.get("fs").unwrap().endpoints,
            vec!["http://a", "http://b"]
        );
    }

    #[test]
    fn config_marks_statefulsets_as_kubernetes() {
        let cfg = RuntimeConfig::from_toml(
            r#"
            [services.fs]
            endpoints = ["http://x:1"]
            max_concurrency = 3
            [services.pronsole]
            statefulset = { name = "p", service = "p", namespace = "n", replicas = 1, port = 1 }
            "#,
        )
        .unwrap();
        let reg = Registry::from_config(&cfg);
        assert_eq!(reg.get("fs").unwrap().source, ServiceSource::Static);
        assert_eq!(
            reg.get("pronsole").unwrap().source,
            ServiceSource::Kubernetes
        );
        assert_eq!(reg.service_limits().get("fs"), Some(&3));
    }
}
