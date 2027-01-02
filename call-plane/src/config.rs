//! Runtime/call-plane configuration (TOML).
//!
//! ```toml
//! [runtime]
//! listen = "0.0.0.0:50050"
//! state_dir = "/var/lib/nano"
//! max_concurrency = 64
//!
//! # Plain endpoint list (local processes, docker-compose, external hosts).
//! [services.web-search]
//! endpoints = ["http://127.0.0.1:50061"]
//! max_concurrency = 8
//!
//! # Kubernetes StatefulSet: one durable-object shard per pod, addressed
//! # through the headless Service's stable per-pod DNS names.
//! [services.pronsole]
//! statefulset = { name = "nano-pronsole", service = "nano-pronsole", namespace = "nano", replicas = 2, port = 50070 }
//! ```
//!
//! Environment overrides (handy outside Kubernetes):
//! `NANO_SERVICE_<NAME>=http://h1:p,http://h2:p` (NAME upper-cased, `-` → `_`).

use std::collections::BTreeMap;

use serde::Deserialize;

#[derive(Debug, Clone, Deserialize, Default)]
#[serde(default)]
pub struct RuntimeConfig {
    pub runtime: RuntimeSection,
    pub services: BTreeMap<String, ServiceConfig>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default)]
pub struct RuntimeSection {
    pub listen: String,
    pub state_dir: String,
    /// Plan-level concurrency default (0 = unlimited).
    pub max_concurrency: usize,
    pub retry_backoff_base_ms: u64,
    pub retry_backoff_max_ms: u64,
    /// Kubernetes cluster DNS suffix used for StatefulSet expansion.
    pub cluster_domain: String,
    /// How long the executor keeps trying to (re)attach to a daemon that is
    /// unreachable before reporting UNAVAILABLE for the attempt.
    pub connect_grace_ms: u64,
}

impl Default for RuntimeSection {
    fn default() -> Self {
        Self {
            listen: "127.0.0.1:50050".into(),
            state_dir: "./.nano-state".into(),
            max_concurrency: 0,
            retry_backoff_base_ms: 200,
            retry_backoff_max_ms: 10_000,
            cluster_domain: "cluster.local".into(),
            connect_grace_ms: 3_000,
        }
    }
}

#[derive(Debug, Clone, Deserialize, Default)]
#[serde(default)]
pub struct ServiceConfig {
    pub endpoints: Vec<String>,
    pub statefulset: Option<StatefulSetRef>,
    /// Max concurrently running tasks for this service across all plans'
    /// engines in this runtime (0 = unlimited).
    pub max_concurrency: usize,
}

#[derive(Debug, Clone, Deserialize, PartialEq)]
pub struct StatefulSetRef {
    /// StatefulSet name (pod names are `<name>-<ordinal>`).
    pub name: String,
    /// Headless Service governing the StatefulSet.
    pub service: String,
    pub namespace: String,
    pub replicas: u32,
    pub port: u16,
    #[serde(default = "default_scheme")]
    pub scheme: String,
}

fn default_scheme() -> String {
    "http".into()
}

impl StatefulSetRef {
    /// Stable per-pod endpoints in ordinal order:
    /// `http://<name>-<i>.<service>.<namespace>.svc.<domain>:<port>`.
    pub fn endpoints(&self, cluster_domain: &str) -> Vec<String> {
        (0..self.replicas)
            .map(|i| {
                format!(
                    "{}://{}-{}.{}.{}.svc.{}:{}",
                    self.scheme,
                    self.name,
                    i,
                    self.service,
                    self.namespace,
                    cluster_domain,
                    self.port
                )
            })
            .collect()
    }
}

impl ServiceConfig {
    pub fn resolved_endpoints(&self, cluster_domain: &str) -> Vec<String> {
        let mut eps = self.endpoints.clone();
        if let Some(sts) = &self.statefulset {
            eps.extend(sts.endpoints(cluster_domain));
        }
        eps
    }
}

impl RuntimeConfig {
    pub fn from_toml(text: &str) -> Result<Self, toml::de::Error> {
        toml::from_str(text)
    }

    /// Load from `NANO_RUNTIME_CONFIG` (if set), then apply env overrides.
    pub fn load() -> Result<Self, String> {
        let mut cfg = match std::env::var("NANO_RUNTIME_CONFIG") {
            Ok(path) => {
                let text =
                    std::fs::read_to_string(&path).map_err(|e| format!("reading {path}: {e}"))?;
                Self::from_toml(&text).map_err(|e| format!("parsing {path}: {e}"))?
            }
            Err(_) => Self::default(),
        };
        cfg.apply_env(std::env::vars());
        Ok(cfg)
    }

    pub fn apply_env(&mut self, vars: impl IntoIterator<Item = (String, String)>) {
        for (key, value) in vars {
            match key.as_str() {
                "NANO_RUNTIME_ADDR" | "NANO_RUNTIME_LISTEN" => self.runtime.listen = value,
                "NANO_STATE_DIR" => self.runtime.state_dir = value,
                "NANO_MAX_CONCURRENCY" => {
                    if let Ok(v) = value.parse() {
                        self.runtime.max_concurrency = v;
                    }
                }
                "NANO_CLUSTER_DOMAIN" => self.runtime.cluster_domain = value,
                _ => {
                    if let Some(name) = key.strip_prefix("NANO_SERVICE_") {
                        let service = name.to_ascii_lowercase().replace('_', "-");
                        let endpoints = value
                            .split(',')
                            .map(str::trim)
                            .filter(|s| !s.is_empty())
                            .map(String::from)
                            .collect();
                        self.services.entry(service).or_default().endpoints = endpoints;
                    }
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn statefulset_expands_to_stable_pod_dns_names() {
        let cfg = RuntimeConfig::from_toml(
            r#"
            [services.pronsole]
            statefulset = { name = "nano-pronsole", service = "nano-pronsole-hl", namespace = "nano", replicas = 3, port = 50070 }
            "#,
        )
        .unwrap();
        let eps = cfg.services["pronsole"].resolved_endpoints("cluster.local");
        assert_eq!(
            eps,
            vec![
                "http://nano-pronsole-0.nano-pronsole-hl.nano.svc.cluster.local:50070",
                "http://nano-pronsole-1.nano-pronsole-hl.nano.svc.cluster.local:50070",
                "http://nano-pronsole-2.nano-pronsole-hl.nano.svc.cluster.local:50070",
            ]
        );
    }

    #[test]
    fn env_overrides_services_and_listen() {
        let mut cfg = RuntimeConfig::default();
        cfg.apply_env([
            (
                "NANO_SERVICE_WEB_SEARCH".to_string(),
                "http://a:1, http://b:2".to_string(),
            ),
            ("NANO_RUNTIME_ADDR".to_string(), "0.0.0.0:9".to_string()),
        ]);
        assert_eq!(
            cfg.services["web-search"].endpoints,
            vec!["http://a:1", "http://b:2"]
        );
        assert_eq!(cfg.runtime.listen, "0.0.0.0:9");
    }
}
