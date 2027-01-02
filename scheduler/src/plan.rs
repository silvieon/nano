//! Runtime plan IR (the compiler's output) and structural validation.

use std::collections::{HashMap, HashSet};

use serde::{Deserialize, Serialize};
use serde_json::Value;
use thiserror::Error;

#[derive(Debug, Deserialize, Serialize, Clone, PartialEq)]
pub struct RuntimePlan {
    #[serde(default = "default_version")]
    pub version: u32,
    pub tasks: Vec<RuntimeTask>,
}

#[derive(Debug, Deserialize, Serialize, Clone, PartialEq)]
pub struct RuntimeTask {
    pub id: String,
    pub service: String,
    pub operation: String,
    #[serde(default)]
    pub arguments: Value,
    #[serde(default)]
    pub depends_on: Vec<String>,
    #[serde(default = "default_timeout")]
    pub timeout_ms: u64,
    #[serde(default)]
    pub retry_limit: u32,
    /// Durable-object key; empty = derive from arguments / service default.
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub object_key: String,
}

fn default_version() -> u32 {
    1
}

pub fn default_timeout() -> u64 {
    30_000
}

#[derive(Debug, Error, PartialEq)]
pub enum PlanError {
    #[error("plan contains no tasks")]
    Empty,
    #[error("duplicate task ID: {0}")]
    DuplicateId(String),
    #[error("unknown dependency: {0} -> {1}")]
    UnknownDependency(String, String),
    #[error("self dependency: {0}")]
    SelfDependency(String),
    #[error("dependency cycle involving: {0:?}")]
    Cycle(Vec<String>),
}

/// Structural validation: unique IDs, known dependencies, no cycles.
///
/// The orchestrator validates semantically richer properties before a plan is
/// ever submitted; this is the runtime's own defensive check so a malformed
/// plan can never deadlock the engine.
pub fn validate_plan(plan: &RuntimePlan) -> Result<(), PlanError> {
    if plan.tasks.is_empty() {
        return Err(PlanError::Empty);
    }

    let mut index: HashMap<&str, usize> = HashMap::with_capacity(plan.tasks.len());
    for (i, task) in plan.tasks.iter().enumerate() {
        if index.insert(task.id.as_str(), i).is_some() {
            return Err(PlanError::DuplicateId(task.id.clone()));
        }
    }

    let mut indegree = vec![0usize; plan.tasks.len()];
    let mut dependents: Vec<Vec<usize>> = vec![Vec::new(); plan.tasks.len()];
    for (i, task) in plan.tasks.iter().enumerate() {
        let mut seen = HashSet::new();
        for dep in &task.depends_on {
            if dep == &task.id {
                return Err(PlanError::SelfDependency(task.id.clone()));
            }
            let Some(&d) = index.get(dep.as_str()) else {
                return Err(PlanError::UnknownDependency(task.id.clone(), dep.clone()));
            };
            if seen.insert(d) {
                indegree[i] += 1;
                dependents[d].push(i);
            }
        }
    }

    // Kahn's algorithm, O(V + E).
    let mut queue: Vec<usize> = (0..plan.tasks.len())
        .filter(|&i| indegree[i] == 0)
        .collect();
    let mut visited = 0usize;
    while let Some(i) = queue.pop() {
        visited += 1;
        for &d in &dependents[i] {
            indegree[d] -= 1;
            if indegree[d] == 0 {
                queue.push(d);
            }
        }
    }

    if visited != plan.tasks.len() {
        let mut stuck: Vec<String> = plan
            .tasks
            .iter()
            .enumerate()
            .filter(|(i, _)| indegree[*i] > 0)
            .map(|(_, t)| t.id.clone())
            .collect();
        stuck.sort();
        return Err(PlanError::Cycle(stuck));
    }

    Ok(())
}

/// The engine indexes dependencies by position; de-duplicate repeated
/// `depends_on` entries so in-degree counts stay exact.
pub fn normalize(mut plan: RuntimePlan) -> RuntimePlan {
    for task in &mut plan.tasks {
        let mut seen = HashSet::new();
        task.depends_on.retain(|d| seen.insert(d.clone()));
    }
    plan
}
