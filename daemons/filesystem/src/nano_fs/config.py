"""Filesystem daemon configuration.

TOML (``NANO_FILESYSTEM_CONFIG``)::

    [filesystem]
    roots = { workspace = "/data/workspace", archive = "/mnt/archive" }
    default_root = "workspace"
    read_only_roots = ["archive"]
    max_read_bytes = 1048576
    allow_delete = true

    # Local <-> remote movement is OFF unless explicitly enabled here.
    [transfer]
    allow_push = false        # local  -> remote
    allow_pull = false        # remote -> local
    allow_url_pull = false    # arbitrary http(s):// URLs as pull sources
    max_transfer_bytes = 0    # 0 = unlimited

    [remotes.nas]
    kind = "sftp"             # sftp | http | local
    host = "nas.lan"
    username = "nano"
    key_file = "/secrets/nas_key"
    root = "/srv/share"
    allow_push = true         # per-remote narrowing (both levels must allow)
    allow_pull = true

    [remotes.bucket]
    kind = "http"
    base_url = "https://files.example.com/upload"
    token_env = "BUCKET_TOKEN"   # secret read from the environment
    upload_method = "PUT"

    [remotes.share]
    kind = "local"            # mounted share, SMB/UNC path, NFS mount...
    root = "//fileserver/share"

Environment overrides: ``NANO_FS_ROOTS="workspace=/a;scratch=/b"``,
``NANO_FS_DEFAULT_ROOT``, ``NANO_FS_READ_ONLY_ROOTS="archive,..."``,
``NANO_FS_ALLOW_PUSH``, ``NANO_FS_ALLOW_PULL``, ``NANO_FS_ALLOW_URL_PULL``,
``NANO_FS_ALLOW_DELETE``, ``NANO_FS_MAX_READ_BYTES``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class RemoteConfig:
    name: str
    kind: str
    settings: dict[str, Any]
    allow_push: bool = True
    allow_pull: bool = True

    def public(self) -> dict[str, Any]:
        """Description safe to show the planner (no secrets)."""
        hidden = {"password", "password_env", "token", "token_env", "key_file", "headers"}
        return {
            "name": self.name,
            "kind": self.kind,
            "allow_push": self.allow_push,
            "allow_pull": self.allow_pull,
            **{k: v for k, v in self.settings.items() if k not in hidden},
        }


@dataclass
class FsConfig:
    roots: dict[str, Path]
    default_root: str
    read_only_roots: set[str] = field(default_factory=set)
    max_read_bytes: int = 1 << 20
    allow_delete: bool = True
    allow_push: bool = False
    allow_pull: bool = False
    allow_url_pull: bool = False
    max_transfer_bytes: int = 0
    remotes: dict[str, RemoteConfig] = field(default_factory=dict)

    @classmethod
    def load(cls, data: dict[str, Any] | None = None, env: dict[str, str] | None = None) -> FsConfig:
        data = data or {}
        env = dict(os.environ if env is None else env)
        fs = data.get("filesystem", {})
        tr = data.get("transfer", {})

        roots = {k: Path(v) for k, v in fs.get("roots", {}).items()}
        if env.get("NANO_FS_ROOTS"):
            roots = {}
            for item in env["NANO_FS_ROOTS"].split(";"):
                if "=" in item:
                    name, path = item.split("=", 1)
                    roots[name.strip()] = Path(path.strip())
        if not roots:
            roots = {"workspace": Path.cwd() / "workspace"}

        default_root = env.get("NANO_FS_DEFAULT_ROOT") or fs.get("default_root") or next(iter(roots))
        read_only = set(fs.get("read_only_roots", []))
        if env.get("NANO_FS_READ_ONLY_ROOTS"):
            read_only = {r.strip() for r in env["NANO_FS_READ_ONLY_ROOTS"].split(",") if r.strip()}

        def flag(name: str, key: str, section: dict, default: bool) -> bool:
            if name in env:
                return env[name].strip().lower() in {"1", "true", "yes", "on"}
            return bool(section.get(key, default))

        remotes = {}
        for name, r in data.get("remotes", {}).items():
            r = dict(r)
            kind = r.pop("kind", "local")
            remotes[name] = RemoteConfig(
                name=name,
                kind=kind,
                allow_push=bool(r.pop("allow_push", True)),
                allow_pull=bool(r.pop("allow_pull", True)),
                settings=r,
            )

        cfg = cls(
            roots=roots,
            default_root=default_root,
            read_only_roots=read_only,
            max_read_bytes=int(env.get("NANO_FS_MAX_READ_BYTES") or fs.get("max_read_bytes", 1 << 20)),
            allow_delete=flag("NANO_FS_ALLOW_DELETE", "allow_delete", fs, True),
            allow_push=flag("NANO_FS_ALLOW_PUSH", "allow_push", tr, False),
            allow_pull=flag("NANO_FS_ALLOW_PULL", "allow_pull", tr, False),
            allow_url_pull=flag("NANO_FS_ALLOW_URL_PULL", "allow_url_pull", tr, False),
            max_transfer_bytes=int(tr.get("max_transfer_bytes", 0)),
            remotes=remotes,
        )
        if cfg.default_root not in cfg.roots:
            raise ValueError(f"default_root {cfg.default_root!r} is not a configured root")
        return cfg
