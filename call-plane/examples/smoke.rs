use nano_call_plane::proto::{
    call_event::Payload,
    call_plane_client::CallPlaneClient,
    CallEventKind,
    CallRequest,
    GetCapabilitiesRequest,
};

async fn execute(
    client: &mut CallPlaneClient<tonic::transport::Channel>,
    call_id: &str,
    service: &str,
    operation: &str,
    arguments: serde_json::Value,
) -> Result<(), Box<dyn std::error::Error>> {
    println!("\n=== EXECUTE {service}.{operation} ===");

    let request = CallRequest {
        call_id: call_id.to_owned(),
        task_id: format!("smoke-task-{call_id}"),
        service: service.to_owned(),
        operation: operation.to_owned(),
        arguments: serde_json::to_vec(&arguments)?,
        timeout_ms: 5_000,
    };

    let response = client.execute(request).await?;
    let mut stream = response.into_inner();

    while let Some(event) = stream.message().await? {
        let kind = CallEventKind::try_from(event.kind)
            .map(|kind| format!("{kind:?}"))
            .unwrap_or_else(|_| format!("UNKNOWN({})", event.kind));

        print!("EVENT {kind}");

        match event.payload {
            Some(Payload::Output(output)) => {
                println!(
                    " output={}",
                    String::from_utf8_lossy(&output)
                );
            }

            Some(Payload::Error(error)) => {
                println!(
                    " category={} code={} retryable={} message={}",
                    error.category,
                    error.code,
                    error.retryable,
                    error.message
                );
            }

            Some(Payload::Progress(progress)) => {
                println!(
                    " progress={} message={}",
                    progress.fraction,
                    progress.message
                );
            }

            None => {
                println!();
            }
        }
    }

    Ok(())
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut client =
        CallPlaneClient::connect("http://127.0.0.1:50051").await?;

    // ------------------------------------------------------------
    // 1. Capability discovery
    // ------------------------------------------------------------

    println!("=== CAPABILITIES ===");

    let response = client
        .get_capabilities(GetCapabilitiesRequest {})
        .await?
        .into_inner();

    println!("generation={}", response.generation);

    for capability in &response.capabilities {
        println!(
            "  {}.{} — {}",
            capability.service,
            capability.operation,
            capability.description
        );
    }

    // ------------------------------------------------------------
    // 2. Filesystem write
    // ------------------------------------------------------------

    execute(
        &mut client,
        "smoke-write",
        "filesystem",
        "write",
        serde_json::json!({
            "path": "test.txt",
            "content": "hello from the Nano call plane"
        }),
    )
    .await?;

    // ------------------------------------------------------------
    // 3. Filesystem read
    // ------------------------------------------------------------

    execute(
        &mut client,
        "smoke-read",
        "filesystem",
        "read",
        serde_json::json!({
            "path": "test.txt"
        }),
    )
    .await?;

    // ------------------------------------------------------------
    // 4. Structured tool failure
    // ------------------------------------------------------------

    execute(
        &mut client,
        "smoke-failure",
        "filesystem",
        "read",
        serde_json::json!({
            "path": "does-not-exist.txt"
        }),
    )
    .await?;

    // ------------------------------------------------------------
    // 5. Path sandbox rejection
    // ------------------------------------------------------------

    execute(
        &mut client,
        "smoke-security",
        "filesystem",
        "read",
        serde_json::json!({
            "path": "../../etc/passwd"
        }),
    )
    .await?;

    Ok(())
}
