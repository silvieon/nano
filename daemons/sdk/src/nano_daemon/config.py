"""Daemon configuration loading.

Each daemon reads an optional TOML file (``NANO_<SERVICE>_CONFIG`` or
``NANO_DAEMON_CONFIG``) and then applies ``NANO_<SERVICE>_*`` environment
overrides. In Kubernetes the TOML file is a mounted ConfigMap; secrets are
injected as environment variables and referenced by name from the TOML
(e.g. ``token_env = "NAS_TOKEN"``) so they never live in the ConfigMap.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any


def load_config(service: str, path: str | Path | None = None) -> dict[str, Any]:
    env_name = f"NANO_{service.upper().replace('-', '_')}_CONFIG"
    path = path or os.environ.get(env_name) or os.environ.get("NANO_DAEMON_CONFIG")
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"{env_name} points to missing file {p}")
    with p.open("rb") as f:
        return tomllib.load(f)


def env_flag(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}
