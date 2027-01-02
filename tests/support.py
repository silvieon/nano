"""Shared helpers for building and running Nano's Rust binaries in tests.

Binaries are built once per process (``functools.cache``) from the Cargo
workspace at the repository root, instead of invoking ``cargo build`` for
every test case.
"""

from __future__ import annotations

import functools
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGET_DIR = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target"))
EXE = ".exe" if os.name == "nt" else ""


class BuildError(RuntimeError):
    pass


def cargo() -> str | None:
    return shutil.which("cargo")


@functools.cache
def build_binary(package: str, binary: str | None = None) -> Path:
    """Build ``package`` (debug profile) and return the binary path.

    ``NANO_TEST_BIN`` names a directory with binaries that are built already."""
    if ready := os.environ.get("NANO_TEST_BIN"):
        return Path(ready) / f"{binary or package}{EXE}"
    cargo_bin = cargo()
    if cargo_bin is None:
        raise BuildError("cargo is not installed or not on PATH")

    binary = binary or package
    build = subprocess.run(
        [cargo_bin, "build", "--quiet", "-p", package, "--bin", binary],
        text=True,
        capture_output=True,
        cwd=ROOT,
        check=False,
    )
    if build.returncode != 0:
        raise BuildError(
            f"cargo build -p {package} failed\n"
            f"stdout:\n{build.stdout}\nstderr:\n{build.stderr}"
        )

    path = TARGET_DIR / "debug" / f"{binary}{EXE}"
    if not path.is_file():
        raise BuildError(f"binary was not produced: {path}")
    return path


def scheduler_binary() -> Path:
    return build_binary("nano-scheduler")


def run_scheduler(
    plan_json: str,
    *args: str,
    timeout: float = 30,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(scheduler_binary()), *args],
        input=plan_json + "\n",
        text=True,
        capture_output=True,
        cwd=ROOT,
        check=False,
        timeout=timeout,
    )
