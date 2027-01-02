# nano-runtime (scheduler + call plane + event store)
# Build from the repository root:
#   docker build -f deploy/docker/runtime.Dockerfile -t nano/runtime:0.2.0 .
FROM rust:1.98-bookworm AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY proto proto
COPY crates crates
COPY scheduler scheduler
COPY call-plane call-plane
COPY event-store event-store
COPY runtime runtime
COPY tools/echo-daemon tools/echo-daemon
RUN cargo build --release --locked -p nano-runtime --bin nano-runtime \
 && cargo build --release --locked -p nano-scheduler --bin nano-scheduler

FROM debian:bookworm-slim
RUN useradd --uid 10001 --create-home nano \
 && mkdir -p /var/lib/nano && chown nano /var/lib/nano
COPY --from=build /src/target/release/nano-runtime /usr/local/bin/nano-runtime
COPY --from=build /src/target/release/nano-scheduler /usr/local/bin/nano-scheduler
USER 10001
ENV NANO_STATE_DIR=/var/lib/nano NANO_RUNTIME_ADDR=0.0.0.0:50050
EXPOSE 50050
ENTRYPOINT ["nano-runtime"]
