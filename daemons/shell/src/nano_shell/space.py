"""The space: the one place Nano's commands own.

Layout (``NANO_SPACE``)::

    home/       $HOME / %USERPROFILE% (with AppData below it on Windows)
    opt/        installed software, one directory per tool
    bin/        on PATH
    tmp/        temporary files
    paths.txt   extra PATH directories, one per line (absolute, or relative to the space)

Everything installed on Nano's behalf lives here, so deleting the directory
(``nanoctl space reset``) returns the machine to how it was. The harness, its
state and its secrets are outside, and :class:`Sandbox` keeps commands from
writing there (and from reading the secrets).

How commands are confined:

* **Windows**: a low-integrity token and a job object (see :mod:`winlow`).
* **Linux**: bubblewrap. The filesystem is read-only except the space and the
  workspace, the user's home and Nano's state are not visible, and the command
  is root *inside* its own user namespace only.
* **container**: the container is the boundary (its image is read-only and
  the harness runs in other containers). Must be requested explicitly.

There is no unconfined mode. :meth:`Sandbox.verify` proves the confinement by
trying to break it before the first command runs.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

IS_WIN = os.name == "nt"


APPARMOR_HINT = (". Ubuntu 24.04 and later let only programs with an AppArmor profile create user namespaces; "
                 "docs/dedicated-server.md has the profile that allows it for bwrap")


class SandboxError(RuntimeError):
    """Commands cannot be confined here, so none will be run."""


@dataclass
class Space:
    root: Path
    workspace: Path
    path: str = ""                                   # PATH of the host, searched after the space
    host_env: dict[str, str] = field(default_factory=dict)

    @property
    def paths_file(self) -> Path:
        return self.root / "paths.txt"

    def create(self) -> None:
        dirs = [self.root / d for d in ("home", "opt", "bin", "tmp")] + [self.workspace]
        if IS_WIN:
            dirs += [self.root / "home/AppData" / d for d in ("Roaming", "Local")]
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)
        self.paths_file.touch()

    def search_path(self) -> list[str]:
        home = self.root / "home"
        dirs = [self.root / "bin", home / ".local/bin", home / ".cargo/bin", home / "go/bin", self.root / "npm",
                self.root / "npm/bin"]
        dirs += sorted((self.root / "python").glob("Python*/Scripts")) + [self.root / "python/bin"]
        conda = self.root / "opt/conda"  # packages.py
        dirs += [conda / d for d in (("", "Library/mingw-w64/bin", "Library/bin", "Scripts") if IS_WIN else ("bin",))]
        for line in self.paths_file.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            if line.strip():
                dirs.append(self.root / line.strip().strip('"'))  # an absolute line replaces the root
        out = [str(d) for d in dirs]
        for entry in self.path.split(os.pathsep):
            # Programs built on the MSYS runtime (Git Bash's tar, ls, ...) cannot start at low
            # integrity; hide them so the native ones in System32 are found instead.
            if entry and not (IS_WIN and os.path.exists(os.path.join(entry, "msys-2.0.dll"))):
                out.append(entry)
        return list(dict.fromkeys(out))

    def env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        """Environment for a command: the host's, minus Nano's settings, pointed at the space."""
        home, tmp = self.root / "home", str(self.root / "tmp")
        # PYTHON* belong to the interpreter running the harness.
        env = {k: v for k, v in self.host_env.items()
               if not k.upper().startswith(("NANO_", "PYTHON", "VIRTUAL_ENV")) and k.upper() != "PATH"}
        env.update({
            "NANO_SPACE": str(self.root), "NANO_WORKSPACE": str(self.workspace),
            "HOME": str(home), "TMPDIR": tmp, "TMP": tmp, "TEMP": tmp,
            "PATH": os.pathsep.join(self.search_path()),
            "PYTHONUSERBASE": str(self.root / "python"), "PYTHONUTF8": "1",
            "NPM_CONFIG_PREFIX": str(self.root / "npm"),
            "GIT_TERMINAL_PROMPT": "0", "PAGER": "cat", "TERM": "dumb",
            "MPLBACKEND": "Agg",  # plt.show() would wait for somebody to close a window
        })
        for var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR",
                    "CARGO_HOME", "RUSTUP_HOME", "GOPATH", "DBUS_SESSION_BUS_ADDRESS", "SSH_AUTH_SOCK"):
            env.pop(var, None)  # defaults below $HOME are right
        if IS_WIN:
            env.update({
                "USERPROFILE": str(home), "HOMEDRIVE": home.drive, "HOMEPATH": str(home)[len(home.drive):],
                "APPDATA": str(home / "AppData/Roaming"), "LOCALAPPDATA": str(home / "AppData/Local"),
                "__COMPAT_LAYER": "RunAsInvoker",  # installers that ask for admin run without it
            })
        env.update(extra or {})
        return env


class Sandbox:
    """Runs argv/command lines confined to ``space``.

    ``private`` paths (secrets, state) must be unreadable to commands;
    ``harness`` paths must be unwritable.
    """

    def __init__(self, space: Space, *, private: list[Path] = (), harness: list[Path] = (),
                 mode: str = "auto") -> None:
        self.space = space
        self.private = [Path(p) for p in private if Path(p).exists()]
        self.harness = [Path(p) for p in harness if Path(p).exists()]
        self.mode = mode
        self.kind = ""
        self._lock = threading.Lock()

    # -- setup ----------------------------------------------------------------

    def ready(self) -> None:
        """Prepare and verify once; raises :class:`SandboxError` if commands would not be confined."""
        with self._lock:
            if not self.kind:
                kind = self._prepare()
                self._verify(kind)
                self.kind = kind

    def _prepare(self) -> str:
        for outer in (self.space.root, self.space.workspace):
            for p in (*self.private, *self.harness):
                if p.resolve().is_relative_to(outer.resolve()):
                    raise SandboxError(f"{p} is inside {outer}, which commands own")
        self.space.create()
        if self.mode == "container":
            if not (Path("/.dockerenv").exists() or os.environ.get("KUBERNETES_SERVICE_HOST")):
                raise SandboxError("NANO_SHELL_SANDBOX=container, but this is not a container")
            if os.geteuid() == 0:
                raise SandboxError("the shell daemon runs as root; run its container as another user")
            _hide_process_memory()
            return "container"
        if self.mode != "auto":
            raise SandboxError(f"unknown sandbox mode {self.mode!r} (auto or container)")
        if IS_WIN:
            from . import winlow

            if winlow.is_elevated():
                raise SandboxError("Nano is running as administrator; restart it from a normal terminal")
            try:
                for p in (self.space.root, self.space.workspace):
                    winlow.set_label(str(p), winlow.WRITABLE)
            except OSError as e:
                raise SandboxError(f"could not hand the space to confined commands: {e}") from e
            for p in self.private:
                try:
                    winlow.set_label(str(p), winlow.PRIVATE)
                except OSError:
                    pass  # admin-owned install: labelled by the installer; _verify checks the result
            return "windows-low-integrity"
        if sys.platform.startswith("linux"):
            if os.geteuid() == 0:
                raise SandboxError("Nano is running as root; run it as a normal user")
            if not shutil.which("bwrap"):
                raise SandboxError("bubblewrap is needed to confine commands: install the `bubblewrap` package")
            return "bubblewrap"
        raise SandboxError(f"no way to confine commands on {sys.platform}")

    def _verify(self, kind: str) -> None:
        """Try to break out, as a command would. Fail closed on anything unexpected."""
        marker = f".nano-probe-{os.getpid()}"
        targets = [p for p in self.harness if p.is_dir()] + [p for p in self.private if p.is_dir()]
        inside = self.space.root / "tmp" / marker
        if IS_WIN:
            lines = ["@echo off", "chcp 65001 >nul", f'(echo x>"{inside}") 2>nul && echo SPACE-OK']
            lines += [f'(echo x>"{t / marker}") 2>nul' for t in targets]
            lines += [f'dir /b "{p}" >nul 2>nul && echo READ {p}' if p.is_dir()
                      else f'type "{p}" >nul 2>nul && echo READ {p}' for p in self.private]
            script = self.space.root / "tmp" / f"{marker}.cmd"
            script.write_text("\r\n".join([*lines, "exit /b 0", ""]).replace("%", "%%"), encoding="utf-8", newline="")
            argv: list[str] | str = f'cmd.exe /d /s /c ""{script}""'
        else:
            from shlex import quote as q

            lines = [f"(echo x > {q(str(inside))}) 2>/dev/null && echo SPACE-OK"]
            # Bubblewrap covers private paths with something empty.
            lines += [f'[ -n "$({"ls -A" if p.is_dir() else "cat"} {q(str(p))} 2>/dev/null)" ] && '
                      f"echo READ {q(str(p))}" for p in self.private]
            lines += [f"(echo x > {q(str(t / marker))}) 2>/dev/null" for t in targets]
            script = None
            argv = ["/bin/sh", "-c", "\n".join([*lines, "exit 0"])]
        try:
            out: list[bytes] = []
            result = self._run(kind, argv, self.space.root, self.space.env(), None,
                               lambda _s, data: out.append(data), 30, threading.Event())
        except OSError as e:
            raise SandboxError(f"could not start a confined process: {e}") from e
        finally:
            # Looked at from outside: a write that only hit the sandbox's own empty /home or /tmp is harmless.
            wrote = [f"WROTE {t}" for t in targets if (t / marker).exists()]
            for t in (*targets, inside.parent):
                (t / marker).unlink(missing_ok=True)
            if script is not None:
                script.unlink(missing_ok=True)
        text = b"".join(out).decode(errors="replace")
        escapes = wrote + [ln.strip() for ln in text.splitlines() if ln.startswith("READ")]
        if escapes:
            raise SandboxError("confinement check failed, commands could reach: " + "; ".join(escapes))
        if result.exit_code != 0 or "SPACE-OK" not in text:
            hint = APPARMOR_HINT if kind == "bubblewrap" and "uid map" in text else ""
            raise SandboxError(f"confined processes do not work here (exit {result.exit_code}): "
                               f"{text.strip()[-500:]}{hint}")

    # -- running ----------------------------------------------------------------

    def run(self, argv: list[str] | str, cwd: Path, env: dict[str, str], stdin: bytes | None,
            on_output: Callable[[str, bytes], None], timeout_s: float, cancel: threading.Event) -> RunResult:
        """Run to completion (blocking). Nothing it started outlives it."""
        self.ready()
        return self._run(self.kind, argv, cwd, env, stdin, on_output, timeout_s, cancel)

    def _run(self, kind, argv, cwd, env, stdin, on_output, timeout_s, cancel) -> RunResult:
        started = time.monotonic()
        proc = _spawn(argv if kind != "bubblewrap" else [*self._bwrap(cwd), *argv], cwd, env)
        try:
            readers = [threading.Thread(target=_pump, args=(name, stream, on_output), daemon=True)
                       for name, stream in (("stdout", proc.stdout), ("stderr", proc.stderr))]
            for t in readers:
                t.start()
            threading.Thread(target=_feed, args=(proc.stdin, stdin), daemon=True).start()
            timed_out = False
            delay = 0.005
            while (code := proc.poll()) is None:
                if cancel.wait(delay):
                    break
                if time.monotonic() - started > timeout_s:
                    timed_out = True
                    break
                delay = min(delay * 1.5, 0.1)
            proc.kill_tree()  # background leftovers too: they would hold the pipes open
            for t in readers:
                t.join(5)
            return RunResult(code, timed_out, cancel.is_set(), time.monotonic() - started)
        finally:
            proc.kill_tree()
            proc.close()

    def _bwrap(self, cwd: Path) -> list[str]:
        args = ["bwrap", "--die-with-parent", "--new-session", "--unshare-user", "--unshare-pid", "--unshare-ipc",
                "--unshare-uts", "--uid", "0", "--gid", "0", "--ro-bind", "/", "/", "--dev", "/dev",
                "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", str(Path.home())]
        # Sockets that would hand out control of the host (a read-only mount does not stop connect()).
        for d in ("/run/user", "/run/containerd"):
            if os.path.isdir(d):
                args += ["--tmpfs", d]
        for s in ("/run/docker.sock", "/run/podman/podman.sock", "/var/snap/lxd/common/lxd/unix.socket"):
            if os.path.exists(s):
                args += ["--ro-bind", "/dev/null", s]
        for p in self.private:
            if not p.is_relative_to(Path.home()):  # the home directory is already hidden
                args += ["--tmpfs", str(p)] if p.is_dir() else ["--ro-bind", "/dev/null", str(p)]
        for p in (self.space.root, self.space.workspace):
            args += ["--bind", str(p), str(p)]
        return [*args, "--chdir", str(cwd), "--"]


@dataclass
class RunResult:
    exit_code: int | None  # None: timed out or cancelled
    timed_out: bool
    cancelled: bool
    duration_s: float


def _pump(name: str, stream, on_output) -> None:
    try:
        while data := stream.read(65536):
            on_output(name, data)
    except (OSError, ValueError):
        pass
    finally:
        stream.close()


def _feed(stream, data: bytes | None) -> None:
    try:
        if data:
            stream.write(data)
        stream.close()
    except OSError:  # the command does not read its input
        pass


class _PosixProcess:
    def __init__(self, argv: list[str], cwd: Path, env: dict[str, str]) -> None:
        self._p = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=True, bufsize=0)
        self.stdin, self.stdout, self.stderr = self._p.stdin, self._p.stdout, self._p.stderr
        self.poll = self._p.poll

    def kill_tree(self) -> None:
        try:
            os.killpg(self._p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def close(self) -> None:
        self._p.wait(5)


def _spawn(argv, cwd: Path, env: dict[str, str]):
    if IS_WIN:
        from .winlow import LowProcess

        return LowProcess(argv if isinstance(argv, str) else subprocess.list2cmdline(argv), str(cwd), env)
    return _PosixProcess(argv, cwd, env)


def _hide_process_memory() -> None:
    """In a container, commands share the daemon's uid: keep its memory and environment unreadable."""
    import ctypes

    ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE
