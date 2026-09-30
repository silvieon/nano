mod filesystem;
mod http;
mod web_search;

pub use filesystem::{FilesystemDelete, FilesystemList, FilesystemRead, FilesystemWrite};
pub use http::HttpRequest;
pub use web_search::WebSearch;

use std::sync::Arc;

use crate::Tool;

pub fn default_tools() -> Vec<Arc<dyn Tool>> {
    vec![
        Arc::new(WebSearch),
        Arc::new(HttpRequest),
        Arc::new(FilesystemRead),
        Arc::new(FilesystemWrite),
        Arc::new(FilesystemList),
        Arc::new(FilesystemDelete),
    ]
}
