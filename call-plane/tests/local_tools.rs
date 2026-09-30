use nano_call_plane::{node::LocalNode, proto::{call_plane_server::CallPlane, CallRequest, GetCapabilitiesRequest}, server::CallPlaneServerImpl};
use tonic::{Request, Code};

#[tokio::test]
async fn local_node_advertises_initial_capabilities() {
    let server = CallPlaneServerImpl::new(LocalNode::with_default_tools());
    let response = server.get_capabilities(Request::new(GetCapabilitiesRequest {})).await.unwrap().into_inner();
    let names: Vec<_> = response.capabilities.iter().map(|c| format!("{}.{}", c.service, c.operation)).collect();
    assert!(names.contains(&"filesystem.read".to_string()));
    assert!(names.contains(&"filesystem.write".to_string()));
    assert!(names.contains(&"filesystem.list".to_string()));
    assert!(names.contains(&"filesystem.delete".to_string()));
    assert!(names.contains(&"http.request".to_string()));
    assert!(names.contains(&"web.search".to_string()));
}

#[tokio::test]
async fn malformed_arguments_are_rejected_before_tool_execution() {
    let server = CallPlaneServerImpl::new(LocalNode::with_default_tools());
    let request = CallRequest {
        call_id: "test".into(), task_id: "task".into(), service: "filesystem".into(), operation: "read".into(), arguments: b"not-json".to_vec(), timeout_ms: 1000,
    };
    let error = match server.execute(Request::new(request)).await {
        Ok(_) => panic!("malformed arguments unexpectedly accepted"),
        Err(error) => error,
    };
    assert_eq!(error.code(), Code::InvalidArgument);
}

#[tokio::test]
async fn unknown_capability_is_rejected() {
    let server = CallPlaneServerImpl::new(LocalNode::with_default_tools());
    let request = CallRequest {
        call_id: "test".into(), task_id: "task".into(), service: "does_not_exist".into(), operation: "run".into(), arguments: b"{}".to_vec(), timeout_ms: 1000,
    };
    let error = match server.execute(Request::new(request)).await {
        Ok(_) => panic!("unknown capability unexpectedly accepted"),
        Err(error) => error,
    };
    assert_eq!(error.code(), Code::NotFound);
}
