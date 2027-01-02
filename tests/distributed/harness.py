"""Multi-process cluster harness.

Starts ``nano-runtime`` and daemons as separate OS processes on localhost —
the same topology as the Kubernetes deployment (one process per pod), with
static endpoints standing in for StatefulSet pod DNS names.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import grpc

import nano_rpc
import support
from nano.service.v1 import service_pb2, service_pb2_grpc

ROOT = support.ROOT
PYTHONPATH = os.pathsep.join(
    str(ROOT / p)
    for p in (
        "proto/python",
        "daemons/sdk/src",
        "daemons/filesystem/src",
        "daemons/web-search/src",
        "daemons/pronsole/src",
        "daemons/document/src",
        "daemons/codegen/src",
        "daemons/memory/src",
        "daemons/network/src",
        "daemons/printing/src",
        "daemons/browser/src",
        "daemons/shell/src",
        "daemons/agents/src",
        "daemons/schedule/src",
        "daemons/servers/src",
        "orchestrator/src",
        "tests/distributed",
    )
)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_http(port: int, path: str = "/readyz", timeout: float = 20.0) -> None:
    import urllib.request

    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=1) as r:
                if r.status == 200:
                    return
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(0.1)
    raise TimeoutError(f"http port {port} not ready: {last}")


def wait_grpc(port: int, timeout: float = 20.0, describe: bool = True) -> None:
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with nano_rpc.channel(f"127.0.0.1:{port}") as ch:
                grpc.channel_ready_future(ch).result(timeout=1)
                if describe:
                    service_pb2_grpc.ToolServiceStub(ch).Describe(service_pb2.DescribeRequest(), timeout=2)
                return
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(0.1)
    raise TimeoutError(f"port {port} not ready: {last}")


@dataclass
class Proc:
    name: str
    argv: list[str]
    env: dict[str, str]
    port: int
    log: Path
    is_daemon: bool = True
    http: bool = False
    popen: subprocess.Popen | None = None

    def start(self) -> Proc:
        self.log.parent.mkdir(parents=True, exist_ok=True)
        fh = self.log.open("ab")
        self.popen = subprocess.Popen(
            self.argv, env=self.env, stdout=fh, stderr=subprocess.STDOUT, cwd=ROOT
        )
        try:
            if self.http:
                wait_http(self.port)
            else:
                wait_grpc(self.port, describe=self.is_daemon)
        except TimeoutError as e:
            self.kill()
            raise RuntimeError(f"{self.name} failed to start:\n{self.log.read_text(errors='replace')[-3000:]}") from e
        return self

    def kill(self) -> None:
        """Hard kill (SIGKILL / TerminateProcess): simulates a crashed pod."""
        if self.popen and self.popen.poll() is None:
            self.popen.kill()
            self.popen.wait(timeout=10)

    def restart(self) -> Proc:
        self.kill()
        return self.start()

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}"


@dataclass
class Cluster:
    tmp: Path
    daemons: dict[str, list[Proc]] = field(default_factory=dict)
    runtime: Proc | None = None
    runtime_port: int = 0
    api: Proc | None = None

    def base_env(self, **extra: str) -> dict[str, str]:
        env = dict(os.environ)
        env.update({"PYTHONPATH": PYTHONPATH, "PYTHONUNBUFFERED": "1", "NANO_LOG_LEVEL": "INFO"})
        for k in [k for k in env if k.startswith(("NANO_SERVICE_", "NANO_RUNTIME"))]:
            env.pop(k)
        env.update(extra)
        return env

    def add_daemon(
        self,
        service: str,
        argv: list[str],
        *,
        replicas: int = 1,
        env: dict[str, str] | None = None,
        register: bool = False,
    ) -> list[Proc]:
        procs = []
        for i in range(replicas):
            port = free_port()
            name = f"{service}-{i}"
            e = self.base_env(
                NANO_DAEMON_ADDR=f"127.0.0.1:{port}",
                NANO_DAEMON_STATE_DIR=str(self.tmp / "state" / name),
                NANO_INSTANCE=name,
                HOSTNAME=name,
                **(env or {}),
            )
            if register:
                e["NANO_RUNTIME_ADDR"] = f"127.0.0.1:{self.runtime_port}"
            procs.append(Proc(name, [sys.executable, *argv], e, port, self.tmp / "logs" / f"{name}.log").start())
        self.daemons.setdefault(service, []).extend(procs)
        return procs

    def runtime_config(self) -> str:
        lines = [
            "[runtime]",
            f'listen = "127.0.0.1:{self.runtime_port}"',
            f'state_dir = "{(self.tmp / "runtime").as_posix()}"',
            "retry_backoff_base_ms = 50",
            "retry_backoff_max_ms = 400",
            "connect_grace_ms = 1500",
            "",
        ]
        for service, procs in self.daemons.items():
            if any(p.env.get("NANO_RUNTIME_ADDR") for p in procs):
                continue  # self-registering
            eps = ", ".join(f'"{p.endpoint}"' for p in procs)
            lines += [f"[services.{service}]", f"endpoints = [{eps}]", ""]
        return "\n".join(lines)

    def start_runtime(self) -> Proc:
        if not self.runtime_port:
            self.runtime_port = free_port()
        self.tmp.mkdir(parents=True, exist_ok=True)
        cfg = self.tmp / "runtime.toml"
        cfg.write_text(self.runtime_config(), encoding="utf-8")
        binary = support.build_binary("nano-runtime")
        env = self.base_env(NANO_RUNTIME_CONFIG=str(cfg), RUST_LOG="info")
        self.runtime = Proc(
            "runtime", [str(binary)], env, self.runtime_port, self.tmp / "logs" / "runtime.log", is_daemon=False
        ).start()
        return self.runtime

    def start_api(self, **env: str) -> Proc:
        """Start ``nano-api`` (HTTP gateway) in front of the runtime."""
        port = free_port()
        e = self.base_env(
            NANO_RUNTIME_ADDR=f"127.0.0.1:{self.runtime_port}",
            NANO_API_ADDR=f"127.0.0.1:{port}",
            NANO_LOG_LEVEL="info",
            **env,
        )
        self.api = Proc(
            "api", [sys.executable, "-m", "nano_orchestrator.api"], e, port,
            self.tmp / "logs" / "api.log", is_daemon=False, http=True,
        ).start()
        return self.api

    def client(self):
        from nano_orchestrator.runtime_client import RuntimeClient

        c = RuntimeClient(f"127.0.0.1:{self.runtime_port}")
        c.wait_ready(10)
        return c

    def stop(self) -> None:
        if self.api:
            self.api.kill()
        if self.runtime:
            self.runtime.kill()
        for procs in self.daemons.values():
            for p in procs:
                p.kill()

    def logs(self) -> str:
        out = []
        for log in sorted((self.tmp / "logs").glob("*.log")):
            out.append(f"===== {log.name}\n{log.read_text(errors='replace')[-4000:]}")
        return "\n".join(out)
