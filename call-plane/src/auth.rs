//! Shared secret between Nano's own processes (`NANO_INTERNAL_TOKEN`).
//!
//! The gRPC services listen on loopback, which every local program can reach,
//! including commands Nano itself runs in its sandbox. With a token set, the
//! runtime and the daemons only answer callers that present it. Unset (e.g. on
//! Kubernetes, where NetworkPolicies isolate the pods) nothing is checked.

use tonic::{
    metadata::{Ascii, MetadataValue},
    service::Interceptor,
    Request, Status,
};

pub const HEADER: &str = "x-nano-internal-token";

/// Client side: attaches the token to every request.
#[derive(Clone, Default)]
pub struct InternalAuth(Option<MetadataValue<Ascii>>);

/// Server side: rejects requests without the token.
#[derive(Clone, Default)]
pub struct RequireInternalAuth(Option<MetadataValue<Ascii>>);

impl InternalAuth {
    pub fn new(token: &str) -> Self {
        Self((!token.is_empty()).then(|| {
            token
                .parse()
                .expect("NANO_INTERNAL_TOKEN must be printable ASCII")
        }))
    }

    pub fn from_env() -> Self {
        Self::new(&std::env::var("NANO_INTERNAL_TOKEN").unwrap_or_default())
    }

    pub fn server(self) -> RequireInternalAuth {
        RequireInternalAuth(self.0)
    }
}

impl Interceptor for InternalAuth {
    fn call(&mut self, mut request: Request<()>) -> Result<Request<()>, Status> {
        if let Some(token) = &self.0 {
            request.metadata_mut().insert(HEADER, token.clone());
        }
        Ok(request)
    }
}

impl Interceptor for RequireInternalAuth {
    fn call(&mut self, request: Request<()>) -> Result<Request<()>, Status> {
        let Some(token) = &self.0 else {
            return Ok(request);
        };
        let supplied = request.metadata().get(HEADER).map(|v| v.as_bytes());
        if same(supplied.unwrap_or_default(), token.as_bytes()) {
            Ok(request)
        } else {
            Err(Status::unauthenticated("missing or wrong internal token"))
        }
    }
}

/// Compares without revealing, by timing, how much of the token matched.
fn same(a: &[u8], b: &[u8]) -> bool {
    a.len() == b.len() && a.iter().zip(b).fold(0, |acc, (x, y)| acc | (x ^ y)) == 0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn token_is_required_only_when_configured() {
        let mut client = InternalAuth::new("s3cret");
        let mut server = client.clone().server();
        assert!(server.call(client.call(Request::new(())).unwrap()).is_ok());
        assert!(server.call(Request::new(())).is_err());
        let wrong = InternalAuth::new("s3creT").call(Request::new(())).unwrap();
        assert!(server.call(wrong).is_err());
        assert!(InternalAuth::new("")
            .server()
            .call(Request::new(()))
            .is_ok());
    }
}
