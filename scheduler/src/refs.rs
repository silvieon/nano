//! Runtime resolution of structured task references.
//!
//! The planner expresses data flow with exactly one form:
//!
//! ```json
//! {"ref": "<task_id>"}
//! ```
//!
//! optionally narrowed with a dotted `field` path into the producer's output:
//!
//! ```json
//! {"ref": "search", "field": "candidates.0.url"}
//! ```
//!
//! Before an attempt is dispatched, every such object whose producer has
//! succeeded is replaced by the producer's output (or the selected field).
//! References to producers without output are left untouched so the daemon
//! can report a precise error.

use std::collections::HashMap;

use serde_json::Value;

pub fn resolve_refs(value: &Value, outputs: &HashMap<String, Value>) -> Value {
    match value {
        Value::Object(map) => {
            if let Some(Value::String(id)) = map.get("ref") {
                let only_ref_keys = map.keys().all(|k| k == "ref" || k == "field");
                if only_ref_keys {
                    if let Some(output) = outputs.get(id) {
                        return match map.get("field").and_then(Value::as_str) {
                            Some(path) => select(output, path).cloned().unwrap_or(Value::Null),
                            None => output.clone(),
                        };
                    }
                }
            }
            Value::Object(
                map.iter()
                    .map(|(k, v)| (k.clone(), resolve_refs(v, outputs)))
                    .collect(),
            )
        }
        Value::Array(items) => {
            Value::Array(items.iter().map(|v| resolve_refs(v, outputs)).collect())
        }
        other => other.clone(),
    }
}

/// Select a dotted path (`a.b.0.c`) from a JSON value.
pub fn select<'a>(value: &'a Value, path: &str) -> Option<&'a Value> {
    let mut current = value;
    for part in path.split('.').filter(|p| !p.is_empty()) {
        current = match current {
            Value::Object(map) => map.get(part)?,
            Value::Array(items) => items.get(part.parse::<usize>().ok()?)?,
            _ => return None,
        };
    }
    Some(current)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn replaces_whole_output() {
        let outputs = HashMap::from([("a".to_string(), json!({"text": "hi"}))]);
        let args = json!({"input": {"ref": "a"}, "keep": "a"});
        assert_eq!(
            resolve_refs(&args, &outputs),
            json!({"input": {"text": "hi"}, "keep": "a"})
        );
    }

    #[test]
    fn selects_field_and_nested_lists() {
        let outputs = HashMap::from([(
            "s".to_string(),
            json!({"candidates": [{"url": "u0"}, {"url": "u1"}]}),
        )]);
        let args = json!({"urls": [{"ref": "s", "field": "candidates.1.url"}]});
        assert_eq!(resolve_refs(&args, &outputs), json!({"urls": ["u1"]}));
    }

    #[test]
    fn leaves_unknown_and_non_ref_objects() {
        let outputs = HashMap::new();
        let args = json!({"x": {"ref": "missing"}, "y": {"ref": "a", "other": 1}});
        assert_eq!(resolve_refs(&args, &outputs), args);
    }
}
