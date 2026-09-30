use nano_call_plane::proto::{
    call_event::Payload,
    call_plane_client::CallPlaneClient,
    CallEventKind,
    CallRequest,
    GetCapabilitiesRequest,
};
use serde_json::Value;
use std::{
    net::SocketAddr,
    time::Duration,
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
    time::timeout,
};

type Client = CallPlaneClient<tonic::transport::Channel>;

async fn execute(
    client: &mut Client,
    call_id: &str,
    service: &str,
    operation: &str,
    arguments: Value,
    timeout_ms: u64,
) -> Result<Vec<(CallEventKind, Option<Payload>)>, tonic::Status> {
    let request = CallRequest {
        call_id: call_id.to_owned(),
        task_id: format!("edge-{call_id}"),
        service: service.to_owned(),
        operation: operation.to_owned(),
        arguments: serde_json::to_vec(&arguments).unwrap(),
        timeout_ms,
    };

    let response = client.execute(request).await?;
    let mut stream = response.into_inner();

    let mut events = Vec::new();

    while let Some(event) = stream.message().await? {
        match CallEventKind::try_from(event.kind) {
            Ok(kind) => {
                events.push((kind, event.payload));
            }
            Err(_) => {
                println!("  UNKNOWN EVENT KIND: {}", event.kind);
            }
        }
    }

    Ok(events)
}

fn print_result(
    name: &str,
    result: &Result<Vec<(CallEventKind, Option<Payload>)>, tonic::Status>,
) {
    println!("\n=== {name} ===");

    match result {
        Ok(events) => {
            for (kind, payload) in events {
                match payload {
                    Some(Payload::Output(bytes)) => {
                        println!(
                            "  {kind:?}: {}",
                            String::from_utf8_lossy(bytes)
                        );
                    }

                    Some(Payload::Error(error)) => {
                        println!(
                            "  {kind:?}: category={} code={} retryable={} message={}",
                            error.category,
                            error.code,
                            error.retryable,
                            error.message
                        );
                    }

                    Some(Payload::Progress(progress)) => {
                        println!(
                            "  {kind:?}: fraction={} message={}",
                            progress.fraction,
                            progress.message
                        );
                    }

                    None => {
                        println!("  {kind:?}");
                    }
                }
            }
        }

        Err(status) => {
            println!(
                "  RPC ERROR: code={} message={}",
                status.code(),
                status.message()
            );
        }
    }
}

async fn start_http_fixture() -> Result<SocketAddr, Box<dyn std::error::Error>> {
    let listener = TcpListener::bind("127.0.0.1:0").await?;
    let addr = listener.local_addr()?;

    tokio::spawn(async move {
        loop {
            let Ok((mut socket, _)) = listener.accept().await else {
                break;
            };

            tokio::spawn(async move {
                let mut buffer = vec![0u8; 8192];

                let Ok(n) = socket.read(&mut buffer).await else {
                    return;
                };

                let request = String::from_utf8_lossy(&buffer[..n]);

                let first_line = request.lines().next().unwrap_or("");
                let mut parts = first_line.split_whitespace();

                let method = parts.next().unwrap_or("");
                let path = parts.next().unwrap_or("");

                let response = match (method, path) {
                    ("GET", "/ok") => {
                        "HTTP/1.1 200 OK\r\n\
                         Content-Type: text/plain\r\n\
                         X-Test: yes\r\n\
                         Content-Length: 5\r\n\
                         \r\n\
                         hello"
                    }

                    ("POST", "/echo") => {
                        let body = request
                            .split("\r\n\r\n")
                            .nth(1)
                            .unwrap_or("");

                        if body == "hello" {
                            "HTTP/1.1 200 OK\r\n\
                             Content-Type: text/plain\r\n\
                             Content-Length: 5\r\n\
                             \r\n\
                             hello"
                        } else {
                            "HTTP/1.1 400 Bad Request\r\n\
                             Content-Length: 7\r\n\
                             \r\n\
                             invalid"
                        }
                    }

                    ("GET", "/not-found") => {
                        "HTTP/1.1 404 Not Found\r\n\
                         Content-Length: 7\r\n\
                         \r\n\
                         missing"
                    }

                    ("GET", "/delay") => {
                        tokio::time::sleep(Duration::from_secs(10)).await;

                        "HTTP/1.1 200 OK\r\n\
                         Content-Length: 4\r\n\
                         \r\n\
                         late"
                    }

                    _ => {
                        "HTTP/1.1 400 Bad Request\r\n\
                         Content-Length: 5\r\n\
                         \r\n\
                         error"
                    }
                };

                let _ = socket.write_all(response.as_bytes()).await;
            });
        }
    });

    Ok(addr)
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut client =
        Client::connect("http://127.0.0.1:50051").await?;

    // ============================================================
    // LOCAL HTTP FIXTURE
    // ============================================================

    let http_addr = start_http_fixture().await?;
    let http_base = format!("http://{http_addr}");

    println!("HTTP fixture listening at {http_base}");

    // ============================================================
    // CAPABILITIES
    // ============================================================

    println!("\n=== CAPABILITY DISCOVERY ===");

    let capabilities = client
        .get_capabilities(GetCapabilitiesRequest {})
        .await?
        .into_inner();

    println!("generation={}", capabilities.generation);

    for capability in &capabilities.capabilities {
        println!(
            "  {}.{}",
            capability.service,
            capability.operation
        );
    }

    // ============================================================
    // BASIC SUCCESS
    // ============================================================

    let result = execute(
        &mut client,
        "success-read",
        "filesystem",
        "read",
        serde_json::json!({
            "path": "inside.txt"
        }),
        5_000,
    )
    .await;

    print_result("SUCCESSFUL READ", &result);

    // ============================================================
    // MISSING FILE
    // ============================================================

    let result = execute(
        &mut client,
        "missing-file",
        "filesystem",
        "read",
        serde_json::json!({
            "path": "does-not-exist.txt"
        }),
        5_000,
    )
    .await;

    print_result("MISSING FILE", &result);

    // ============================================================
    // MISSING REQUIRED ARGUMENT
    // ============================================================

    let result = execute(
        &mut client,
        "missing-path",
        "filesystem",
        "read",
        serde_json::json!({}),
        5_000,
    )
    .await;

    print_result("MISSING REQUIRED ARGUMENT", &result);

    // ============================================================
    // WRONG ARGUMENT TYPE
    // ============================================================

    let result = execute(
        &mut client,
        "wrong-path-type",
        "filesystem",
        "read",
        serde_json::json!({
            "path": 123
        }),
        5_000,
    )
    .await;

    print_result("WRONG ARGUMENT TYPE", &result);

    // ============================================================
    // ABSOLUTE PATH
    // ============================================================

    let result = execute(
        &mut client,
        "absolute-path",
        "filesystem",
        "read",
        serde_json::json!({
            "path": "/etc/passwd"
        }),
        5_000,
    )
    .await;

    print_result("ABSOLUTE PATH", &result);

    // ============================================================
    // PARENT DIRECTORY ESCAPE
    // ============================================================

    let result = execute(
        &mut client,
        "parent-escape",
        "filesystem",
        "read",
        serde_json::json!({
            "path": "../../etc/passwd"
        }),
        5_000,
    )
    .await;

    print_result("PARENT DIRECTORY ESCAPE", &result);

    // ============================================================
    // NORMALIZED PARENT PATH
    // ============================================================

    let result = execute(
        &mut client,
        "normalized-parent",
        "filesystem",
        "read",
        serde_json::json!({
            "path": "foo/../inside.txt"
        }),
        5_000,
    )
    .await;

    print_result("NORMALIZED SAFE PATH", &result);

    // ============================================================
    // SYMLINK ESCAPE
    // ============================================================

    let result = execute(
        &mut client,
        "symlink-escape",
        "filesystem",
        "read",
        serde_json::json!({
            "path": "link/secret.txt"
        }),
        5_000,
    )
    .await;

    print_result("SYMLINK ESCAPE", &result);

    // ============================================================
    // SYMLINK WRITE ESCAPE
    // ============================================================

    let result = execute(
        &mut client,
        "symlink-write-escape",
        "filesystem",
        "write",
        serde_json::json!({
            "path": "link/evil.txt",
            "content": "should never escape"
        }),
        5_000,
    )
    .await;

    print_result("SYMLINK WRITE ESCAPE", &result);

    // ============================================================
    // SYMLINK LIST ESCAPE
    // ============================================================

    let result = execute(
        &mut client,
        "symlink-list-escape",
        "filesystem",
        "list",
        serde_json::json!({
            "path": "link"
        }),
        5_000,
    )
    .await;

    print_result("SYMLINK LIST ESCAPE", &result);

    // ============================================================
    // SYMLINK DELETE ESCAPE
    // ============================================================

    let result = execute(
        &mut client,
        "symlink-delete-escape",
        "filesystem",
        "delete",
        serde_json::json!({
            "path": "link/secret.txt"
        }),
        5_000,
    )
    .await;

    print_result("SYMLINK DELETE ESCAPE", &result);

    // ============================================================
    // WRITE
    // ============================================================

    let result = execute(
        &mut client,
        "write",
        "filesystem",
        "write",
        serde_json::json!({
            "path": "nested/output.txt",
            "content": "edge test"
        }),
        5_000,
    )
    .await;

    print_result("WRITE", &result);

    // ============================================================
    // LIST
    // ============================================================

    let result = execute(
        &mut client,
        "list",
        "filesystem",
        "list",
        serde_json::json!({
            "path": ""
        }),
        5_000,
    )
    .await;

    print_result("LIST", &result);

    // ============================================================
    // DELETE
    // ============================================================

    let result = execute(
        &mut client,
        "delete",
        "filesystem",
        "delete",
        serde_json::json!({
            "path": "nested/output.txt"
        }),
        5_000,
    )
    .await;

    print_result("DELETE", &result);

    // ============================================================
    // HTTP GET SUCCESS
    // ============================================================

    let result = execute(
        &mut client,
        "http-get-ok",
        "http",
        "request",
        serde_json::json!({
            "method": "GET",
            "url": format!("{http_base}/ok")
        }),
        5_000,
    )
    .await;

    print_result("HTTP GET SUCCESS", &result);

    // ============================================================
    // HTTP POST SUCCESS
    // ============================================================

    let result = execute(
        &mut client,
        "http-post-echo",
        "http",
        "request",
        serde_json::json!({
            "method": "POST",
            "url": format!("{http_base}/echo"),
            "body": "hello"
        }),
        5_000,
    )
    .await;

    print_result("HTTP POST SUCCESS", &result);

    // ============================================================
    // HTTP 404
    // ============================================================

    let result = execute(
        &mut client,
        "http-404",
        "http",
        "request",
        serde_json::json!({
            "method": "GET",
            "url": format!("{http_base}/not-found")
        }),
        5_000,
    )
    .await;

    print_result("HTTP 404", &result);

    // ============================================================
    // HTTP INVALID METHOD
    // ============================================================

    let result = execute(
        &mut client,
        "http-invalid-method",
        "http",
        "request",
        serde_json::json!({
            "method": "INVALID",
            "url": format!("{http_base}/ok")
        }),
        5_000,
    )
    .await;

    print_result("HTTP INVALID METHOD", &result);

    // ============================================================
    // HTTP INVALID HEADER
    // ============================================================

    let result = execute(
        &mut client,
        "http-invalid-header",
        "http",
        "request",
        serde_json::json!({
            "method": "GET",
            "url": format!("{http_base}/ok"),
            "headers": {
                "Bad Header\n": "value"
            }
        }),
        5_000,
    )
    .await;

    print_result("HTTP INVALID HEADER", &result);

    // ============================================================
    // HTTP TIMEOUT
    // ============================================================

    let result = execute(
        &mut client,
        "http-timeout",
        "http",
        "request",
        serde_json::json!({
            "method": "GET",
            "url": format!("{http_base}/delay")
        }),
        100,
    )
    .await;

    print_result("HTTP TIMEOUT", &result);

    // ============================================================
    // HTTP MALFORMED URL
    // ============================================================

    let result = execute(
        &mut client,
        "http-malformed-url",
        "http",
        "request",
        serde_json::json!({
            "method": "GET",
            "url": "not a url"
        }),
        5_000,
    )
    .await;

    print_result("HTTP MALFORMED URL", &result);

    // ============================================================
    // HTTP UNREACHABLE ENDPOINT
    // ============================================================

    let result = execute(
        &mut client,
        "http-unreachable",
        "http",
        "request",
        serde_json::json!({
            "method": "GET",
            "url": "http://127.0.0.1:1/unreachable"
        }),
        1_000,
    )
    .await;

    print_result("HTTP UNREACHABLE ENDPOINT", &result);

    // ============================================================
    // UNKNOWN SERVICE
    // ============================================================

    let result = execute(
        &mut client,
        "unknown-service",
        "does-not-exist",
        "thing",
        serde_json::json!({}),
        5_000,
    )
    .await;

    print_result("UNKNOWN SERVICE", &result);

    // ============================================================
    // UNKNOWN OPERATION
    // ============================================================

    let result = execute(
        &mut client,
        "unknown-operation",
        "filesystem",
        "explode",
        serde_json::json!({}),
        5_000,
    )
    .await;

    print_result("UNKNOWN OPERATION", &result);

    // ============================================================
    // MALFORMED JSON
    // ============================================================

    println!("\n=== MALFORMED JSON ===");

    let request = CallRequest {
        call_id: "malformed-json".into(),
        task_id: "edge-malformed-json".into(),
        service: "filesystem".into(),
        operation: "read".into(),
        arguments: b"{not valid json".to_vec(),
        timeout_ms: 5_000,
    };

    match client.execute(request).await {
        Ok(_) => println!("  ERROR: malformed JSON was accepted"),
        Err(status) => println!(
            "  EXPECTED RPC ERROR: code={} message={}",
            status.code(),
            status.message()
        ),
    }

    // ============================================================
    // GENERATED CALL ID
    // ============================================================

    println!("\n=== GENERATED CALL ID ===");

    let request = CallRequest {
        call_id: String::new(),
        task_id: "edge-generated-id".into(),
        service: "filesystem".into(),
        operation: "read".into(),
        arguments: serde_json::to_vec(
            &serde_json::json!({"path": "inside.txt"})
        )?,
        timeout_ms: 5_000,
    };

    let mut stream = client.execute(request).await?.into_inner();

    while let Some(event) = stream.message().await? {
        println!(
            "  kind={:?} call_id={}",
            CallEventKind::try_from(event.kind),
            event.call_id
        );
    }

    // ============================================================
    // CANCEL
    // ============================================================

    println!("\n=== CANCEL UNKNOWN CALL ===");

    let response = client
        .cancel(nano_call_plane::proto::CancelRequest {
            call_id: "does-not-exist".into(),
        })
        .await?
        .into_inner();

    println!("  accepted={}", response.accepted);

    // ============================================================
    // WATCH CAPABILITIES
    //
    // There should currently be no update until the server
    // actually publishes one.
    // ============================================================

    println!("\n=== WATCH CAPABILITIES ===");

    let response = client
        .watch_capabilities(
            nano_call_plane::proto::WatchCapabilitiesRequest {}
        )
        .await?;

    let mut stream = response.into_inner();

    match timeout(Duration::from_millis(500), stream.message()).await {
        Ok(Ok(Some(update))) => {
            println!(
                "  UPDATE generation={} added={} removed={}",
                update.generation,
                update.added.len(),
                update.removed.len()
            );
        }

        Ok(Ok(None)) => {
            println!("  stream closed");
        }

        Ok(Err(error)) => {
            println!("  stream error: {error}");
        }

        Err(_) => {
            println!(
                "  no update within 500ms (expected with static capabilities)"
            );
        }
    }

    Ok(())
}