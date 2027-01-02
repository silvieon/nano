#!/usr/bin/env python3
"""Generate Python protobuf/gRPC bindings into proto/python.

Run from anywhere:  python tools/scripts/gen_python_proto.py
Requires: grpcio-tools (same minor version as the grpcio runtime).
"""

from __future__ import annotations

import sys
from pathlib import Path

from grpc_tools import protoc

ROOT = Path(__file__).resolve().parents[2]
PROTO = ROOT / "proto"
OUT = PROTO / "python"
FILES = [
    "nano/common/v1/common.proto",
    "nano/service/v1/service.proto",
    "nano/runtime/v1/runtime.proto",
]


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    well_known = Path(protoc.__file__).parent / "_proto"
    args = [
        "grpc_tools.protoc",
        f"-I{PROTO}",
        f"-I{well_known}",
        f"--python_out={OUT}",
        f"--pyi_out={OUT}",
        f"--grpc_python_out={OUT}",
        *[str(PROTO / f) for f in FILES],
    ]
    code = protoc.main(args)
    if code != 0:
        return code
    # Namespace packages are fine for imports, but explicit __init__ files
    # make tooling (mypy, pytest rootdir discovery) behave predictably.
    for d in (OUT / "nano").rglob("*"):
        if d.is_dir():
            (d / "__init__.py").touch()
    (OUT / "nano" / "__init__.py").touch()
    print(f"generated bindings in {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
