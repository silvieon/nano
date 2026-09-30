use reqwest::Method;
use serde_json::{json, Value};

use crate::{Tool, ToolContext, ToolError};

pub struct HttpRequest;

#[async_trait::async_trait]
impl Tool for HttpRequest {
    fn service(&self) -> &'static str { "http" }
    fn operation(&self) -> &'static str { "request" }
    fn description(&self) -> &'static str { "Make an HTTP request to a URL." }
    fn input_schema(&self) -> &'static str { r#"{"type":"object","required":["url"],"properties":{"url":{"type":"string"},"method":{"type":"string"},"headers":{"type":"object"},"body":{"type":"string"}}}"# }
    fn output_schema(&self) -> &'static str { r#"{"type":"object","required":["status","headers","body"],"properties":{"status":{"type":"integer"},"headers":{"type":"object"},"body":{"type":"string"}}}"# }
    async fn execute(&self, ctx: ToolContext, args: Value) -> Result<Value, ToolError> {
        let url = args.get("url").and_then(Value::as_str).ok_or_else(|| ToolError::invalid_argument("url must be a string"))?;
        let method = args.get("method").and_then(Value::as_str).unwrap_or("GET").parse::<Method>().map_err(|_| ToolError::invalid_argument("invalid HTTP method"))?;
        let client = reqwest::Client::builder().timeout(ctx.timeout).build().map_err(|e| ToolError::internal(e.to_string()))?;
        let mut request = client.request(method, url);
        if let Some(headers) = args.get("headers").and_then(Value::as_object) {
            for (name, value) in headers {
                let value = value.as_str().ok_or_else(|| ToolError::invalid_argument("HTTP header values must be strings"))?;
                request = request.header(name, value);
            }
        }
        if let Some(body) = args.get("body").and_then(Value::as_str) { request = request.body(body.to_owned()); }
        let response = request.send().await.map_err(|e| ToolError { category: "transport".into(), code: "HTTP_REQUEST_FAILED".into(), message: e.to_string(), retryable: e.is_timeout() || e.is_connect(), details: Value::Null })?;
        let status = response.status().as_u16();
        let headers = response.headers().iter().map(|(k,v)| (k.to_string(), serde_json::Value::String(v.to_str().unwrap_or_default().to_owned()))).collect::<serde_json::Map<_,_>>();
        let body = response.text().await.map_err(|e| ToolError {
            category: "transport".into(),
            code: "HTTP_RESPONSE_READ_FAILED".into(),
            message: e.to_string(),
            retryable: true,
            details: Value::Null,
        })?;
        Ok(json!({"status": status, "headers": headers, "body": body}))
    }
}
