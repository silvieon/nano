use nano_proto::common;
use nano_scheduler::{FailureClass, TaskError};
use serde_json::{json, Value};

pub use nano_call_plane::executor::class_to_proto;

pub fn task_error_to_status(e: &TaskError) -> common::ErrorStatus {
    common::ErrorStatus {
        code: e.code.clone(),
        message: e.message.clone(),
        failure_class: class_to_proto(e.class) as i32,
        retryable: e.retryable,
        details: Default::default(),
    }
}

pub fn artifacts_from_json(items: &[Value]) -> Vec<common::ArtifactRef> {
    items
        .iter()
        .map(|a| common::ArtifactRef {
            artifact_id: a["artifact_id"].as_str().unwrap_or_default().into(),
            uri: a["uri"].as_str().unwrap_or_default().into(),
            mime_type: a["mime_type"].as_str().unwrap_or_default().into(),
            size_bytes: a["size_bytes"].as_u64().unwrap_or(0),
            sha256: a["sha256"].as_str().unwrap_or_default().into(),
        })
        .collect()
}

pub fn artifacts_to_json(items: &[common::ArtifactRef]) -> Value {
    Value::Array(
        items
            .iter()
            .map(|a| {
                json!({
                    "artifact_id": a.artifact_id, "uri": a.uri, "mime_type": a.mime_type,
                    "size_bytes": a.size_bytes, "sha256": a.sha256,
                })
            })
            .collect(),
    )
}

#[allow(dead_code)]
pub fn is_cancel(e: &TaskError) -> bool {
    e.class == FailureClass::Cancelled
}
