//! Nano call plane: transport between the scheduler and tool daemons.
//!
//! * [`registry`] — which endpoints serve which service (static config,
//!   Kubernetes StatefulSet expansion, daemon self-registration).
//! * [`routing`] — durable-object placement: every `object_key` maps to
//!   exactly one replica via rendezvous hashing.
//! * [`executor`] — the scheduler `Executor` that drives `ToolService`
//!   over gRPC, re-attaching across transport failures.

// `tonic::Status` is large; returning it by value is the tonic convention.
#![allow(clippy::result_large_err)]

pub mod auth;
pub mod config;
pub mod executor;
pub mod registry;
pub mod routing;

pub use auth::InternalAuth;
pub use config::{RuntimeConfig, ServiceConfig, StatefulSetRef};
pub use executor::GrpcExecutor;
pub use registry::{Registry, ServiceRecord, ServiceSource};
