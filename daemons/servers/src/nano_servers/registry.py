"""The servers Nano may reach, their host keys and Nano's own SSH key.

All of it is in one directory (``NANO_SERVERS_DIR``) that the commands Nano
runs can neither read nor change. ``nanoctl ssh`` fills it; the daemon only reads.

    servers.toml   name, host, user, port, system, key
    known_hosts    host keys the user has confirmed; no other server is talked to
    id_ed25519     Nano's own key, unless a server names another one
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path

NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.:_-]{0,252}")  # never starts with "-", so it is never an option
USER_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._@\\$-]{0,100}")
SYSTEMS = ("linux", "windows")
IS_WIN = os.name == "nt"


@dataclass(frozen=True)
class Server:
    name: str
    host: str
    user: str
    system: str
    port: int = 22
    key: str = ""   # a private key file; "" is Nano's own
    note: str = ""

    def __post_init__(self) -> None:
        for value, pattern, what in ((self.name, NAME_RE, "name"), (self.host, HOST_RE, "host"), (self.user, USER_RE, "user")):
            if not isinstance(value, str) or not pattern.fullmatch(value):
                raise ValueError(f"{value!r} is not a valid {what}")
        if self.system not in SYSTEMS:
            raise ValueError(f"{self.name}: system must be linux or windows, not {self.system!r}")
        if not isinstance(self.port, int) or not 0 < self.port < 65536:
            raise ValueError(f"{self.name}: bad port {self.port!r}")

    @property
    def known_as(self) -> str:
        return self.host if self.port == 22 else f"[{self.host}]:{self.port}"


def program(name: str) -> str | None:
    """OpenSSH's own program; on Windows the system's, whatever else is on PATH."""
    if IS_WIN:
        path = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "OpenSSH" / f"{name}.exe"
        if path.exists():
            return str(path)
    return shutil.which(name)


class Registry:
    def __init__(self, folder: Path) -> None:
        self.folder = Path(folder).absolute()
        self.file, self.known_hosts = self.folder / "servers.toml", self.folder / "known_hosts"
        self.own_key = self.folder / "id_ed25519"

    def servers(self) -> dict[str, Server]:
        if not self.file.exists():
            return {}
        try:
            data = tomllib.loads(self.file.read_text(encoding="utf-8")).get("servers", {})
            return {name: Server(name=name, **entry) for name, entry in data.items()}
        except (tomllib.TOMLDecodeError, TypeError, AttributeError, ValueError) as e:
            raise ValueError(f"{self.file}: {e}") from e

    def save(self, servers: dict[str, Server]) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        lines = ["# Written by `nanoctl ssh`."]
        for name, s in sorted(servers.items()):
            fields = {k: v for k, v in asdict(s).items() if k != "name" and v != ""}
            # JSON strings are valid TOML strings.
            lines += ["", f"[servers.{json.dumps(name)}]", *(f"{k} = {json.dumps(v)}" for k, v in fields.items())]
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, self.file)

    def make_key(self, reader: str = "") -> str:
        """Nano's own key, created on first use; returns the line for authorized_keys.

        ``reader``: the Windows account that Nano runs as, if it is not the one running this."""
        if not self.own_key.exists():
            self.folder.mkdir(parents=True, exist_ok=True)
            subprocess.run([program("ssh-keygen") or "ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "nano",
                            "-f", str(self.own_key)], check=True, stdin=subprocess.DEVNULL)
            if IS_WIN and reader:  # ssh refuses a key that anyone else can read
                subprocess.run(["icacls", str(self.own_key), "/inheritance:r", "/grant:r", "*S-1-5-18:F",
                                "*S-1-5-32-544:F", f"{reader}:R"], check=True, stdout=subprocess.DEVNULL)
                subprocess.run(["icacls", str(self.own_key), "/setowner", "*S-1-5-32-544"], check=True,
                               stdout=subprocess.DEVNULL)
        return self.own_key.with_suffix(".pub").read_text(encoding="ascii").strip()

    def trust(self, server: Server, lines: list[str]) -> None:
        """Replace the host keys of ``server``."""
        self.folder.mkdir(parents=True, exist_ok=True)
        old = self.known_hosts.read_text(encoding="utf-8").splitlines() if self.known_hosts.exists() else []
        kept = [ln for ln in old if ln.split(" ", 1)[0] != server.known_as]
        self.known_hosts.write_text("\n".join([*kept, *lines]) + "\n", encoding="utf-8", newline="\n")

    def ssh(self, server: Server) -> list[str]:
        """The ssh command up to where the remote command goes."""
        def quoted(path: Path | str) -> str:  # ssh splits these option values at spaces and expands %
            return '"' + str(path).replace("\\", "/").replace("%", "%%") + '"'

        options = {
            "BatchMode": "yes", "StrictHostKeyChecking": "yes", "UserKnownHostsFile": quoted(self.known_hosts),
            "GlobalKnownHostsFile": "none", "UpdateHostKeys": "no", "IdentityFile": quoted(server.key or self.own_key),
            "IdentitiesOnly": "yes", "IdentityAgent": "none", "PreferredAuthentications": "publickey",
            "ForwardAgent": "no", "ForwardX11": "no", "ClearAllForwardings": "yes", "PermitLocalCommand": "no",
            "ConnectTimeout": "10", "ServerAliveInterval": "15", "ServerAliveCountMax": "4", "LogLevel": "ERROR",
        }
        return [program("ssh") or "ssh", "-F", "none", "-n", "-T", *(f"-o{k}={v}" for k, v in options.items()),
                "-p", str(server.port), "-l", server.user, "--", server.host]
