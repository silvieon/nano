use serde_json::{json, Value};

use crate::{Tool, ToolContext, ToolError};

pub struct WebSearch;

#[async_trait::async_trait]
impl Tool for WebSearch {
    fn service(&self) -> &'static str { "web" }
    fn operation(&self) -> &'static str { "search" }
    fn description(&self) -> &'static str { "Search the public web and return normalized result candidates." }
    fn input_schema(&self) -> &'static str { r#"{"type":"object","required":["query"],"properties":{"query":{"type":"string"},"max_results":{"type":"integer"}}}"# }
    fn output_schema(&self) -> &'static str { r#"{"type":"object","required":["results"],"properties":{"results":{"type":"array"}}}"# }
    async fn execute(&self, ctx: ToolContext, args: Value) -> Result<Value, ToolError> {
        let query = args.get("query").and_then(Value::as_str).ok_or_else(|| ToolError::invalid_argument("query must be a string"))?;
        if query.trim().is_empty() { return Err(ToolError::invalid_argument("query must not be empty")); }
        let max_results = args.get("max_results").and_then(Value::as_u64).unwrap_or(5).clamp(1, 20);
        let client = reqwest::Client::builder().timeout(ctx.timeout).user_agent("nano/0.1").build().map_err(|e| ToolError::internal(e.to_string()))?;
        let html = client.get("https://html.duckduckgo.com/html/").query(&[("q", query)]).send().await.map_err(|e| ToolError { category: "transport".into(), code: "SEARCH_REQUEST_FAILED".into(), message: e.to_string(), retryable: e.is_timeout() || e.is_connect(), details: Value::Null })?.text().await.map_err(|e| ToolError::internal(e.to_string()))?;
        let document = scraper::Html::parse_document(&html);
        let result_selector = scraper::Selector::parse(".result").unwrap();
        let title_selector = scraper::Selector::parse(".result__a").unwrap();
        let snippet_selector = scraper::Selector::parse(".result__snippet").unwrap();
        let mut results = Vec::new();
        for result in document.select(&result_selector).take(max_results as usize) {
            let Some(link) = result.select(&title_selector).next() else { continue; };
            let title = link.text().collect::<String>().trim().to_owned();
            let url = link.value().attr("href").unwrap_or_default().to_owned();
            let snippet = result.select(&snippet_selector).next().map(|n| n.text().collect::<String>().trim().to_owned()).unwrap_or_default();
            if !url.is_empty() { results.push(json!({"title": title, "url": url, "snippet": snippet})); }
        }
        Ok(json!({"results": results}))
    }
}
