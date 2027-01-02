use std::path::PathBuf;

fn main() -> Result<(), Box<dyn std::error::Error>> {
    // Vendored protoc: no system protobuf installation is required to build.
    let protoc = protoc_bin_vendored::protoc_bin_path()?;
    std::env::set_var("PROTOC", protoc);

    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../proto");
    let include = protoc_bin_vendored::include_path()?;

    let files = [
        "nano/common/v1/common.proto",
        "nano/service/v1/service.proto",
        "nano/runtime/v1/runtime.proto",
    ]
    .map(|f| root.join(f));

    for file in &files {
        println!("cargo:rerun-if-changed={}", file.display());
    }

    tonic_build::configure()
        .build_server(true)
        .build_client(true)
        .compile_protos(&files, &[root, include])?;

    Ok(())
}
