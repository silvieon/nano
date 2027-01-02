//! `nano-runtime`: the Nano scheduler/call-plane server.
//!
//! Configuration: `NANO_RUNTIME_CONFIG=/path/runtime.toml` plus environment
//! overrides (`NANO_RUNTIME_ADDR`, `NANO_STATE_DIR`, `NANO_SERVICE_<NAME>`).

use std::{net::SocketAddr, time::Duration};

use nano_call_plane::{InternalAuth, RuntimeConfig};
use nano_proto::runtime::runtime_service_server::RuntimeServiceServer;
use nano_runtime::{service::RuntimeApi, Runtime};
use tonic::transport::Server;
use tracing_subscriber::EnvFilter;

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    tracing_subscriber::fmt()
        .with_env_filter(
            EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info")),
        )
        .with_target(false)
        .init();

    let config = RuntimeConfig::load()?;

    // `nano-runtime --check-config`: validate configuration and print the
    // resolved service registry (e.g. in CI or a k8s init container).
    if std::env::args().any(|a| a == "--check-config") {
        let registry = nano_call_plane::Registry::from_config(&config);
        let services: serde_json::Map<String, serde_json::Value> = registry
            .list()
            .into_iter()
            .map(|r| {
                (
                    r.service.clone(),
                    serde_json::json!({
                        "endpoints": r.endpoints,
                        "source": r.source.as_str(),
                        "max_concurrency": r.max_concurrency,
                    }),
                )
            })
            .collect();
        println!(
            "{}",
            serde_json::json!({
                "listen": config.runtime.listen,
                "state_dir": config.runtime.state_dir,
                "services": services,
            })
        );
        return Ok(());
    }

    let addr: SocketAddr = config.runtime.listen.parse()?;
    let runtime = Runtime::new(config)?;

    // Resume plans that were running before the last shutdown/crash.
    let resumed = runtime.recover().await?;
    if resumed > 0 {
        tracing::info!(resumed, "resumed in-flight plans");
    }

    // Background capability discovery (daemons may start after the runtime).
    {
        let exec = runtime.executor.clone();
        tokio::spawn(async move {
            loop {
                exec.refresh_descriptors(false).await;
                tokio::time::sleep(Duration::from_secs(15)).await;
            }
        });
    }

    let (mut health_reporter, health_service) = tonic_health::server::health_reporter();
    health_reporter
        .set_serving::<RuntimeServiceServer<RuntimeApi>>()
        .await;

    let services: Vec<String> = runtime
        .registry()
        .list()
        .into_iter()
        .map(|r| r.service)
        .collect();
    tracing::info!(%addr, ?services, state = %runtime.store.path().display(), "nano-runtime listening");
    println!("nano-runtime listening on {addr}");

    let store = runtime.store.clone();
    Server::builder()
        .tcp_nodelay(true)
        .http2_keepalive_interval(Some(Duration::from_secs(20)))
        .add_service(health_service)
        .add_service(RuntimeServiceServer::with_interceptor(
            RuntimeApi { runtime },
            InternalAuth::from_env().server(),
        ))
        .serve_with_shutdown(addr, shutdown_signal())
        .await?;

    // Make sure everything queued is on disk; running plans resume on restart.
    store.flush().await;
    tracing::info!("nano-runtime stopped");
    Ok(())
}

async fn shutdown_signal() {
    #[cfg(unix)]
    {
        use tokio::signal::unix::{signal, SignalKind};
        let mut term = signal(SignalKind::terminate()).expect("SIGTERM handler");
        tokio::select! {
            _ = tokio::signal::ctrl_c() => {},
            _ = term.recv() => {},
        }
    }
    #[cfg(not(unix))]
    {
        let _ = tokio::signal::ctrl_c().await;
    }
}
