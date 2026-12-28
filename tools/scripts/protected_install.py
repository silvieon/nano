"""Builds the copy of Nano that ``nanoctl server install`` puts in an admin-owned directory.

A checkout belongs to the user, so any program the user runs can change it.
The installed copy is self-contained and owned by the administrator: the
Python interpreter with all packages, nano-runtime, nanoctl, the configuration
and ``.env``, and Chromium. Nothing it executes or reads as configuration can
be changed without elevation. What must be writable (state, workspace, the
space) is in the data directory that ``install.json`` names: one that belongs
to Nano's own account (service_account.py), or the checkout with ``--as-me``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

IS_WIN = os.name == "nt"
MARKER = "install.json"
# Development tools, and the links that point packages back at the checkout.
_SKIP = shutil.ignore_patterns("__pycache__", "__editable__*", "*.pth", "nano_*", "pip", "pip-*", "pytest*", "_pytest",
                               "ruff*", "grpc_tools", "grpcio_tools*")
_SKIP_BASE = shutil.ignore_patterns("__pycache__", "site-packages", "Doc", "Scripts", "test", "tests", "idlelib",
                                    "tcl", "include", "libs", "*.chm")


def default_prefix() -> Path:
    return Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Nano" if IS_WIN else Path("/opt/nano")


def interpreter(root: Path) -> Path:
    return root / "python" / ("python.exe" if IS_WIN else "bin/python")


def site_packages(python_home: Path) -> Path:
    if IS_WIN:
        return python_home / "Lib" / "site-packages"
    return python_home / "lib" / f"python{sys.version_info[0]}.{sys.version_info[1]}" / "site-packages"


def build(source: Path, dest: Path, *, packages: list[str], runtime: Path, runtime_toml: str,
          browsers: Path | None, info: dict) -> None:
    """Fill the empty directory ``dest`` from the checkout ``source``; ``info`` goes into install.json."""
    home = dest / "python"
    if IS_WIN:
        # The interpreter too: python.org and Store installs live in, or are updated from, user-writable places.
        shutil.copytree(sys.base_prefix, home, ignore=_SKIP_BASE)
    else:
        base = Path(sys.base_prefix)
        if base.stat().st_uid != 0:
            raise RuntimeError(f"the Python in {base} belongs to a user; create .venv from the system's python3")
        subprocess.run([str(base / "bin" / f"python{sys.version_info[0]}.{sys.version_info[1]}"), "-I", "-m", "venv",
                        "--without-pip", str(home)], check=True)
    site = site_packages(home)
    shutil.copytree(site_packages(source / ".venv"), site, ignore=_SKIP, dirs_exist_ok=True)
    for p in packages:
        for pkg in (source / p).iterdir():
            if pkg.is_dir() and not pkg.name.endswith(".egg-info") and pkg.name != "__pycache__":
                shutil.copytree(pkg, site / pkg.name, ignore=shutil.ignore_patterns("__pycache__"), dirs_exist_ok=True)
    release = dest / "target" / "release"
    release.mkdir(parents=True)
    shutil.copy2(runtime, release / runtime.name)
    scripts = dest / "tools" / "scripts"
    scripts.mkdir(parents=True)
    for name in ("nanoctl.py", "protected_install.py", "service_account.py"):
        shutil.copy2(source / "tools" / "scripts" / name, scripts / name)
    shutil.copytree(source / "config", dest / "config")
    (dest / "config" / "runtime.service.toml").write_text(runtime_toml, encoding="utf-8")
    if (source / ".env").exists():
        shutil.copy2(source / ".env", dest / ".env")
    if browsers is not None and browsers.is_dir():
        shutil.copytree(browsers, dest / "browsers")
    (dest / MARKER).write_text(json.dumps({**info, "source": str(source)}), encoding="utf-8")
    subprocess.run([str(interpreter(dest)), "-I", "-m", "compileall", "-q", str(site)], check=False,
                   stdout=subprocess.DEVNULL)


def _icacls(*args: str) -> None:
    subprocess.run(["icacls", *args], check=True, stdout=subprocess.DEVNULL)


def reserve(dest: Path) -> None:
    """Create ``dest`` with its final permissions, so nothing is ever writable while it fills."""
    dest.mkdir(parents=True)
    if IS_WIN:  # SYSTEM and Administrators: full; Users: read and execute
        _icacls(str(dest), "/inheritance:r", "/grant:r", "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F",
                "*S-1-5-32-545:(OI)(CI)RX")


def lock(dest: Path, user: str, set_private: Callable[[str], None] | None) -> None:
    """Give everything to the administrator, and ``.env`` to nobody but the service's user (read only)."""
    env = dest / ".env"
    if IS_WIN:
        _icacls(str(dest), "/setowner", "*S-1-5-32-544", "/T", "/C", "/Q")  # an owner can change permissions
        if env.exists():
            _icacls(str(env), "/inheritance:r", "/grant:r", "*S-1-5-18:F", "*S-1-5-32-544:F", f"{user}:R")
            if set_private is not None:
                set_private(str(env))
        return
    import pwd

    subprocess.run(["chown", "-R", "root:root", str(dest)], check=True)
    subprocess.run(["chmod", "-R", "u+rwX,go+rX,go-w", str(dest)], check=True)
    if env.exists():
        os.chown(env, 0, pwd.getpwnam(user).pw_gid)
        env.chmod(0o640)


def replace(new: Path, dest: Path) -> None:
    """Put ``new`` in place of ``dest`` (which must be an earlier install)."""
    old = dest.with_name(dest.name + ".old")
    if old.exists():
        shutil.rmtree(old)
    if dest.exists():
        dest.rename(old)
    new.rename(dest)
    shutil.rmtree(old, ignore_errors=True)


def writable(root: Path) -> list[str]:
    """What the current user could change below ``root`` (empty = the install is locked)."""
    found: list[str] = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        probe = Path(folder) / f".nano-probe-{os.getpid()}"
        try:
            probe.touch(exist_ok=False)
            probe.unlink()
            found.append(folder)
        except OSError:
            pass
        for name in files:
            if name.endswith((".exe", ".toml", ".env", ".json", ".dll")) or name == "nanoctl.py":
                try:
                    with open(Path(folder) / name, "r+b"):
                        found.append(str(Path(folder) / name))
                except OSError:
                    pass
        if len(found) > 5:
            break
    return found
