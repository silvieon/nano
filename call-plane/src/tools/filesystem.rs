use std::path::{Path, PathBuf};

use serde_json::{json, Value};
use tokio::fs;

use crate::{Tool, ToolContext, ToolError};

fn root() -> PathBuf {
    std::env::var_os("NANO_FILESYSTEM_ROOT")
        .map(PathBuf::from)
        .unwrap_or_else(|| std::env::current_dir().unwrap())
}

/// Return the configured root after resolving any symlinks in the root itself.
async fn canonical_root() -> Result<PathBuf, ToolError> {
    fs::canonicalize(root())
        .await
        .map_err(|e| ToolError::internal(format!("failed to resolve filesystem root: {e}")))
}

/// Perform lexical validation without resolving symlinks.
///
/// This prevents obvious `..` escapes, while the operation-specific helpers
/// below perform the actual filesystem-aware containment checks.
fn safe_path(raw: &str) -> Result<PathBuf, ToolError> {
    let raw_path = Path::new(raw);

    if raw_path.is_absolute() {
        return Err(ToolError::invalid_argument(
            "filesystem paths must be relative to the configured root",
        ));
    }

    let mut out = root();

    for component in raw_path.components() {
        match component {
            std::path::Component::Normal(part) => out.push(part),
            std::path::Component::CurDir => {}
            std::path::Component::ParentDir => {
                if !out.pop() || !out.starts_with(root()) {
                    return Err(ToolError::invalid_argument(
                        "path escapes filesystem root",
                    ));
                }
            }
            _ => {
                return Err(ToolError::invalid_argument(
                    "invalid filesystem path",
                ))
            }
        }
    }

    Ok(out)
}

/// Resolve an existing filesystem object and verify that the resolved target
/// remains inside the configured root.
async fn safe_existing_path(raw: &str) -> Result<PathBuf, ToolError> {
    let path = safe_path(raw)?;
    let root = canonical_root().await?;

    let resolved = fs::canonicalize(&path).await.map_err(|e| {
        if e.kind() == std::io::ErrorKind::NotFound {
            ToolError::not_found(format!("file or directory not found: {path:?}"))
        } else {
            ToolError::internal(e.to_string())
        }
    })?;

    if !resolved.starts_with(&root) {
        return Err(ToolError::invalid_argument(
            "path escapes filesystem root",
        ));
    }

    Ok(resolved)
}

/// Validate the existing parent directory of a path.
///
/// This is used for writes because the final file may not exist yet.
async fn safe_parent_path(raw: &str) -> Result<(PathBuf, PathBuf), ToolError> {
    let path = safe_path(raw)?;

    let parent = path.parent().ok_or_else(|| {
        ToolError::invalid_argument("filesystem path has no parent directory")
    })?;

    let root = canonical_root().await?;

    let resolved_parent = fs::canonicalize(parent).await.map_err(|e| {
        if e.kind() == std::io::ErrorKind::NotFound {
            ToolError::not_found(format!(
                "parent directory not found: {parent:?}"
            ))
        } else {
            ToolError::internal(e.to_string())
        }
    })?;

    if !resolved_parent.starts_with(&root) {
        return Err(ToolError::invalid_argument(
            "path escapes filesystem root",
        ));
    }

    let filename = path.file_name().ok_or_else(|| {
        ToolError::invalid_argument("filesystem path must name a file")
    })?;

    Ok((resolved_parent, PathBuf::from(filename)))
}

pub struct FilesystemRead;

#[async_trait::async_trait]
impl Tool for FilesystemRead {
    fn service(&self) -> &'static str {
        "filesystem"
    }

    fn operation(&self) -> &'static str {
        "read"
    }

    fn description(&self) -> &'static str {
        "Read a UTF-8 text file from the configured filesystem root."
    }

    fn input_schema(&self) -> &'static str {
        r#"{"type":"object","required":["path"],"properties":{"path":{"type":"string"}}}"#
    }

    fn output_schema(&self) -> &'static str {
        r#"{"type":"object","required":["content"],"properties":{"content":{"type":"string"}}}"#
    }

    async fn execute(
        &self,
        _ctx: ToolContext,
        args: Value,
    ) -> Result<Value, ToolError> {
        let path = args
            .get("path")
            .and_then(Value::as_str)
            .ok_or_else(|| ToolError::invalid_argument("path must be a string"))?;

        let path = safe_existing_path(path).await?;

        let content = fs::read_to_string(&path).await.map_err(|e| {
            if e.kind() == std::io::ErrorKind::NotFound {
                ToolError::not_found(format!("file not found: {path:?}"))
            } else {
                ToolError::internal(e.to_string())
            }
        })?;

        Ok(json!({"content": content}))
    }
}

pub struct FilesystemWrite;

#[async_trait::async_trait]
impl Tool for FilesystemWrite {
    fn service(&self) -> &'static str {
        "filesystem"
    }

    fn operation(&self) -> &'static str {
        "write"
    }

    fn description(&self) -> &'static str {
        "Write UTF-8 text to a file below the configured filesystem root."
    }

    fn input_schema(&self) -> &'static str {
        r#"{"type":"object","required":["path","content"],"properties":{"path":{"type":"string"},"content":{"type":"string"}}}"#
    }

    fn output_schema(&self) -> &'static str {
        r#"{"type":"object","required":["bytes_written"],"properties":{"bytes_written":{"type":"integer"}}}"#
    }

    async fn execute(
        &self,
        _ctx: ToolContext,
        args: Value,
    ) -> Result<Value, ToolError> {
        let path = args
            .get("path")
            .and_then(Value::as_str)
            .ok_or_else(|| ToolError::invalid_argument("path must be a string"))?;

        let content = args
            .get("content")
            .and_then(Value::as_str)
            .ok_or_else(|| ToolError::invalid_argument("content must be a string"))?;

        let (parent, filename) = safe_parent_path(path).await?;

        let path = parent.join(filename);

        fs::write(&path, content)
            .await
            .map_err(|e| ToolError::internal(e.to_string()))?;

        Ok(json!({"bytes_written": content.as_bytes().len()}))
    }
}

pub struct FilesystemList;

#[async_trait::async_trait]
impl Tool for FilesystemList {
    fn service(&self) -> &'static str {
        "filesystem"
    }

    fn operation(&self) -> &'static str {
        "list"
    }

    fn description(&self) -> &'static str {
        "List entries in a directory below the configured filesystem root."
    }

    fn input_schema(&self) -> &'static str {
        r#"{"type":"object","properties":{"path":{"type":"string"}}}"#
    }

    fn output_schema(&self) -> &'static str {
        r#"{"type":"object","required":["entries"],"properties":{"entries":{"type":"array"}}}"#
    }

    async fn execute(
        &self,
        _ctx: ToolContext,
        args: Value,
    ) -> Result<Value, ToolError> {
        let path = args
            .get("path")
            .and_then(Value::as_str)
            .unwrap_or("");

        let path = safe_existing_path(path).await?;

        let mut dir = fs::read_dir(&path).await.map_err(|e| {
            if e.kind() == std::io::ErrorKind::NotFound {
                ToolError::not_found(format!(
                    "directory not found: {path:?}"
                ))
            } else {
                ToolError::internal(e.to_string())
            }
        })?;

        let mut entries = Vec::new();

        while let Some(entry) = dir
            .next_entry()
            .await
            .map_err(|e| ToolError::internal(e.to_string()))?
        {
            let metadata = entry
                .metadata()
                .await
                .map_err(|e| ToolError::internal(e.to_string()))?;

            entries.push(json!({
                "name": entry.file_name().to_string_lossy(),
                "directory": metadata.is_dir(),
                "size_bytes": metadata.len()
            }));
        }

        Ok(json!({"entries": entries}))
    }
}

pub struct FilesystemDelete;

#[async_trait::async_trait]
impl Tool for FilesystemDelete {
    fn service(&self) -> &'static str {
        "filesystem"
    }

    fn operation(&self) -> &'static str {
        "delete"
    }

    fn description(&self) -> &'static str {
        "Delete a file below the configured filesystem root."
    }

    fn input_schema(&self) -> &'static str {
        r#"{"type":"object","required":["path"],"properties":{"path":{"type":"string"}}}"#
    }

    fn output_schema(&self) -> &'static str {
        r#"{"type":"object","properties":{"deleted":{"type":"boolean"}}}"#
    }

    async fn execute(
        &self,
        _ctx: ToolContext,
        args: Value,
    ) -> Result<Value, ToolError> {
        let raw_path = args
            .get("path")
            .and_then(Value::as_str)
            .ok_or_else(|| ToolError::invalid_argument("path must be a string"))?;

        let path = safe_path(raw_path)?;
        let root = canonical_root().await?;

        let parent = path.parent().ok_or_else(|| {
            ToolError::invalid_argument("filesystem path has no parent directory")
        })?;

        let resolved_parent = fs::canonicalize(parent).await.map_err(|e| {
            if e.kind() == std::io::ErrorKind::NotFound {
                ToolError::not_found(format!(
                    "parent directory not found: {parent:?}"
                ))
            } else {
                ToolError::internal(e.to_string())
            }
        })?;

        if !resolved_parent.starts_with(&root) {
            return Err(ToolError::invalid_argument(
                "path escapes filesystem root",
            ));
        }

        // Deliberately operate on the original path rather than its
        // canonicalized target. This means deleting a symlink deletes the
        // symlink itself instead of deleting whatever it points to.
        fs::remove_file(&path).await.map_err(|e| {
            if e.kind() == std::io::ErrorKind::NotFound {
                ToolError::not_found(format!("file not found: {path:?}"))
            } else {
                ToolError::internal(e.to_string())
            }
        })?;

        Ok(json!({"deleted": true}))
    }
}