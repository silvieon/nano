"""A real SSH server on loopback that runs commands on this machine, for tests with the real ``ssh`` client."""

from __future__ import annotations

import contextlib
import os
import shutil
import socket
import subprocess
import threading
from pathlib import Path

import pytest

paramiko = pytest.importorskip("paramiko")
IS_WIN = os.name == "nt"
GIT_BASH = Path(os.environ.get("ProgramFiles", "")) / "Git" / "bin" / "bash.exe"  # not System32's, which starts WSL
SH = (str(GIT_BASH) if GIT_BASH.exists() else None) if IS_WIN else shutil.which("sh")


class SshServer:
    def __init__(self, shell: list[str] | None = None) -> None:
        self.key = paramiko.ECDSAKey.generate()
        self.allowed: set[str] = set()   # base64 public keys
        self.commands: list[str] = []
        self.shell = shell               # None: cmd.exe
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def allow(self, authorized_keys_line: str) -> None:
        self.allowed.add(authorized_keys_line.split()[1])

    def _accept(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                conn, _ = self.sock.accept()
                threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        outer = self

        class Session(paramiko.ServerInterface):
            command: bytes | None = None
            asked = threading.Event()

            def get_allowed_auths(self, username):
                return "publickey"

            def check_auth_publickey(self, username, key):
                return paramiko.AUTH_SUCCESSFUL if key.get_base64() in outer.allowed else paramiko.AUTH_FAILED

            def check_channel_request(self, kind, chanid):
                return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

            def check_channel_env_request(self, channel, name, value):
                return False

            def check_channel_exec_request(self, channel, command):
                self.command = command
                self.asked.set()
                return True

        session = Session()
        session.asked = threading.Event()
        with contextlib.suppress(Exception), paramiko.Transport(conn) as transport:
            transport.local_version = "SSH-2.0-OpenSSH_for_Windows_9.5" if self.shell is None else "SSH-2.0-OpenSSH_9.6"
            transport.add_server_key(self.key)
            transport.start_server(server=session)
            channel = transport.accept(20)
            if channel is None or not session.asked.wait(10):
                return
            command = session.command.decode()
            self.commands.append(command)
            argv = [*self.shell, command] if self.shell else f'cmd.exe /d /s /c "{command}"'
            done = subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL, timeout=60)
            channel.sendall(done.stdout)
            channel.sendall_stderr(done.stderr)
            channel.send_exit_status(done.returncode)
            channel.shutdown_write()
            channel.close()
            transport.join(2)

    def close(self) -> None:
        self.sock.close()


def local_system() -> str:
    return "windows" if IS_WIN else "linux"


def local_server() -> SshServer:
    return SshServer(None if IS_WIN else [SH, "-c"])
