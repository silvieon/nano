"""Nano shell daemon: terminal commands in a space Nano owns.

Operations::

    install(packages)  install programs by name (conda-forge; see packages.py)
    run(command)       run a command to completion, confined to the space and the workspace
    info([programs])   the machine: OS, shells, where to install, which programs exist

Commands have full control *inside* the space (``NANO_SPACE``: install tools,
change PATH, run anything) and none outside it: they cannot write anywhere
else, elevate, or read Nano's secrets. See :mod:`nano_shell.space`.

Configuration (environment):

    NANO_SHELL                 "off" disables command execution                      on
    NANO_SPACE                 the space                                             ./.nano-space
    NANO_SHELL_WORKSPACE       default working directory, writable by commands       ./workspace
    NANO_SHELL_PRIVATE         paths commands must not read (os.pathsep-separated)
    NANO_SHELL_HARNESS         paths commands must not write (os.pathsep-separated)
    NANO_SHELL_SANDBOX         auto, or "container": this container is the boundary  auto
    NANO_SHELL_TIMEOUT_S       default run time limit                                600
    NANO_SHELL_MAX_TIMEOUT_S   longest limit a plan may ask for                      3600
    NANO_SHELL_MAX_OUTPUT      bytes of each stream kept in the result               20000
    NANO_SHELL_HOST_ENV        JSON object: the environment commands start from      this process's
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import platform
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from nano_daemon import (
    InvalidInput,
    NotFound,
    Permanent,
    PermissionDenied,
    TaskContext,
    ToolDaemon,
    Unavailable,
)

from . import packages
from .space import IS_WIN, Sandbox, SandboxError, Space

log = logging.getLogger("nano_shell")
S = "string"
SHELLS = ("powershell", "cmd") if IS_WIN else ("bash", "sh")

# Runs the command, then reports the exit code of the last native program, or 1
# if the last statement failed.
_PS_BEFORE = (
    "$ProgressPreference='SilentlyContinue';"
    "[Console]::OutputEncoding=$OutputEncoding=New-Object Text.UTF8Encoding $false;"
    "$NANO_SPACE=$env:NANO_SPACE;$NANO_WORKSPACE=$env:NANO_WORKSPACE;"  # as in sh
    "$global:LASTEXITCODE=0;\n"
)
_PS_AFTER = "\n;$nanoOk=$?;if($LASTEXITCODE){exit $LASTEXITCODE};if(-not $nanoOk){exit 1};exit 0"


def _paths(value: str | None) -> list[Path]:
    return [Path(p) for p in (value or "").split(os.pathsep) if p]


class Settings:
    def __init__(self, env: dict[str, str] | None = None) -> None:
        env = dict(os.environ if env is None else env)
        self.enabled = env.get("NANO_SHELL", "on").strip().lower() not in ("off", "0", "false", "no")
        host_env = json.loads(env["NANO_SHELL_HOST_ENV"]) if env.get("NANO_SHELL_HOST_ENV") else env
        path = next((v for k, v in host_env.items() if k.upper() == "PATH"), "")
        self.space = Space(
            Path(env.get("NANO_SPACE") or ".nano-space").absolute(),
            Path(env.get("NANO_SHELL_WORKSPACE") or "workspace").absolute(), path, host_env,
        )
        self.sandbox = Sandbox(self.space, private=_paths(env.get("NANO_SHELL_PRIVATE")),
                               harness=_paths(env.get("NANO_SHELL_HARNESS")),
                               mode=env.get("NANO_SHELL_SANDBOX") or "auto")
        self.timeout_s = float(env.get("NANO_SHELL_TIMEOUT_S") or 600)
        self.max_timeout_s = float(env.get("NANO_SHELL_MAX_TIMEOUT_S") or 3600)
        self.max_output = int(env.get("NANO_SHELL_MAX_OUTPUT") or 20_000)


class Capture:
    """Keeps the start and the end of a stream in bounded memory."""

    def __init__(self, limit: int) -> None:
        self.head_limit, self.tail_limit = limit // 3, limit - limit // 3
        self.head, self.tail, self.total = b"", b"", 0

    def add(self, data: bytes) -> None:
        self.total += len(data)
        room = self.head_limit - len(self.head)
        if room > 0:
            self.head, data = self.head + data[:room], data[room:]
        if data:
            self.tail = (self.tail + data)[-self.tail_limit:]

    @property
    def truncated(self) -> bool:
        return self.total > len(self.head) + len(self.tail)

    def text(self) -> str:
        if not self.truncated:
            return _decode(self.head + self.tail)
        skipped = self.total - len(self.head) - len(self.tail)
        return f"{_decode(self.head)}\n… [{skipped} bytes omitted] …\n{_decode(self.tail)}"


def _decode(data: bytes) -> str:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as e:
        cut = e.start < 3 or e.start >= len(data) - 3  # a character split at the edge of a capture
        if IS_WIN and not cut:
            text = data.decode("oem", errors="replace")  # older console programs
        else:
            text = data.decode("utf-8", errors="replace")
    return text.replace("\r\n", "\n")


NOTES = [
    "shell.install installs most software by name. Try it before downloading anything yourself.",
    "Only the space and the workspace can be written; there is no admin access, so prefer portable or zip downloads.",
    "Programs in install_into are yours to change, including patching their scripts.",
    *(["Registry writes fail. TeX Live's tlmgr insists on one: in tlpkg/TeXLive/TLWinGoo.pm replace "
       "'return KEY_WRITE() | KEY_READ()' with 'return KEY_READ()', and install packages with "
       "`tlmgr install --force`, since its self-update fails.",
       "Git Bash and MSYS2 programs do not start here; use PowerShell or cmd."] if IS_WIN else []),
]

# By full path: neither PATH nor the current directory decides which program is the shell.
_SYSTEM32 = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32"


def and_then(command: str) -> str:
    """``a && b`` for PowerShell 5, which does not know it. Only plain chains; anything else stays as it is."""
    if "&&" not in command or "||" in command or "\n" in command or any(q in command for q in "@{"):
        return command
    parts, quote, start = [], "", 0
    for i, ch in enumerate(command):
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif command.startswith("&&", i) and i >= start:
            parts.append(command[start:i])
            start = i + 2
    parts.append(command[start:])
    if quote or not all(p.strip() for p in parts):
        return command
    return "\nif (-not $? -or $LASTEXITCODE) { if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 }\n".join(
        p.strip() for p in parts)


# They need admin rights, or (conda) belong to somebody else's installation that happens to be on PATH.
_MANAGER_RE = re.compile(r"\s*(?:&\s*)?(sudo|apt|apt-get|dnf|yum|pacman|brew|choco|winget|scoop|conda|mamba)(?:\.exe)?\s", re.I)
# They would act on another machine without the user seeing the command (servers.run shows it).
_REMOTE_RE = re.compile(r"(?:^|[\s;&|('\"/\\])(ssh|scp|sftp|plink|pscp|mosh|Enter-PSSession|Invoke-Command|New-PSSession)(?:\.exe)?(?=\s|$)", re.I)
_NOT_FOUND_RE = re.compile(r"is not recognized|command not found|: not found|No such file or directory: '[^/']+'")


def command_line(shell: str, command: str, tmp: Path) -> tuple[list[str] | str, Path | None]:
    """argv (or a raw Windows command line) for ``command``, and a script file to delete afterwards."""
    if shell == "powershell":
        # A file, not -EncodedCommand: no length limit, and errors arrive as text instead of XML.
        script = tmp / f"cmd-{uuid.uuid4().hex}.ps1"
        script.write_text(_PS_BEFORE + and_then(command) + _PS_AFTER, encoding="utf-8-sig")
        return [str(_SYSTEM32 / "WindowsPowerShell/v1.0/powershell.exe"), "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
                "-File", str(script)], script
    if shell == "cmd":
        return f'"{_SYSTEM32 / "cmd.exe"}" /d /s /c "{command}"', None
    return [shell, "-c", command], None


def build_daemon(settings: Settings | None = None, **daemon_kwargs: Any) -> ToolDaemon:
    st = settings or Settings()
    space = st.space
    d = ToolDaemon("shell", version="0.1.0", **daemon_kwargs)
    pkgs, installing = packages.Packages(space), asyncio.Lock()

    async def ready() -> None:
        if not st.enabled:
            raise PermissionDenied("running commands is turned off (NANO_SHELL=off)")
        try:
            await asyncio.to_thread(st.sandbox.ready)
        except SandboxError as e:
            raise Unavailable(f"commands cannot be confined, so none will run: {e}", code="NO_SANDBOX",
                              retryable=False) from e

    def resolve_cwd(raw: str | None) -> Path:
        raw = (raw or "").strip()
        base = space.workspace
        for prefix, root in (("workspace:", space.workspace), ("space:", space.root)):
            if raw.startswith(prefix):
                raw, base = raw[len(prefix):].lstrip("/\\"), root
        if raw in ("workspace", "space") and not (base / raw).exists():
            raw, base = "", space.workspace if raw == "workspace" else space.root  # the name of the root itself
        cwd = (base / raw).resolve()
        if not cwd.is_dir():
            raise NotFound(f"working directory does not exist: {cwd}")
        return cwd

    @d.operation(
        "run",
        description=(
            f"Run a terminal command ({SHELLS[0]} by default) on this {platform.system()} machine and return its "
            "output. Commands start in the workspace and can write only to the workspace and to $NANO_SPACE, where "
            "software is installed (no admin rights). A non-zero exit code fails the step unless allow_failure."
            + (" This is Windows, not Linux: use PowerShell commands, e.g. Get-PSDrive C (free disk space), "
               "Get-ChildItem, Get-Process, Get-ComputerInfo." if IS_WIN else "")
        ),
        long_running=True,
        input_schema={
            "type": "object",
            "required": ["command"],
            "x-nano-timeout-ms": int(st.max_timeout_s * 1000) + 30_000,  # timeout_s is the real limit
            "properties": {
                "command": {"type": S},
                "shell": {"type": S, "enum": list(SHELLS)},
                "cwd": {"type": S, "description": "default: the workspace; also space:<dir>"},
                "timeout_s": {"type": "number", "description": f"default {st.timeout_s:.0f}"},
                "stdin": {"type": S},
                "env": {"type": "object"},
                "allow_failure": {"type": "boolean"},
            },
        },
    )
    async def run(ctx: TaskContext, args: dict[str, Any]) -> dict[str, Any]:
        command = args["command"].strip()
        if not command or "\0" in command:
            raise InvalidInput("command must be non-empty text")
        if manager := _MANAGER_RE.match(command):
            raise InvalidInput(f"{manager[1]} does not work here (no admin rights). Use shell.install instead, with "
                               'the names of the programs, e.g. packages=["pandoc"].', code="USE_INSTALL")
        if remote := _REMOTE_RE.search(command):
            raise InvalidInput(f"{remote[1]} is not for shell.run. Use servers.status, servers.look, servers.logs or "
                               "servers.run for the user's servers.", code="USE_SERVERS")
        await ready()
        cwd = resolve_cwd(args.get("cwd"))
        shell = args.get("shell") or SHELLS[0]
        timeout = min(float(args.get("timeout_s") or st.timeout_s), st.max_timeout_s)
        env = space.env({str(k): str(v) for k, v in (args.get("env") or {}).items()})
        stdin = args["stdin"].encode() if args.get("stdin") else None
        result, out, err, truncated = await execute(ctx, shell, command, cwd, env, timeout, stdin)
        ok = result.exit_code == 0
        if result.timed_out or (not ok and not args.get("allow_failure")):
            raise failure(result, out, err, timeout)
        return {
            "ok": ok, "exit_code": result.exit_code, "stdout": out, "stderr": err, "truncated": truncated,
            "duration_s": round(result.duration_s, 2), "cwd": str(cwd), "shell": shell,
            "untrusted_content": True,
        }

    def failure(result: Any, out: str, err: str, timeout: float) -> Permanent:
        tail = "\n".join(t.strip()[-3000:] for t in (out, err) if t.strip()) or "(no output)"
        if result.timed_out:
            return Permanent(f"command did not finish in {timeout:.0f}s and was stopped. Output:\n{tail}",
                             code="COMMAND_TIMEOUT")
        if _NOT_FOUND_RE.search(err):
            tail += "\nIf a program is missing, install it with shell.install (not with a package manager)."
            if IS_WIN:
                tail += " Linux commands do not exist here; use the PowerShell ones (df: Get-PSDrive, grep: Select-String)."
        return Permanent(f"command exited with code {result.exit_code}. Output:\n{tail}", code="COMMAND_FAILED",
                         details={"exit_code": str(result.exit_code)})

    async def execute(ctx: TaskContext, shell: str, command: str | list[str], cwd: Path, env: dict[str, str],
                      timeout: float, stdin: bytes | None = None) -> tuple[Any, str, str, bool]:
        """Run ``command`` confined: a line for ``shell``, or the arguments of a program."""
        argv, script = (command, None) if isinstance(command, list) else command_line(
            shell, command, space.root / "tmp")
        captures = {"stdout": Capture(st.max_output), "stderr": Capture(st.max_output)}
        loop, last = asyncio.get_running_loop(), [time.monotonic()]

        def on_output(stream: str, data: bytes) -> None:  # called from reader threads
            captures[stream].add(data)
            now = time.monotonic()
            if now - last[0] >= 2:  # a sign of life for long installs, not a full transcript
                last[0] = now
                line = next((ln for ln in reversed(_decode(data[-2000:]).splitlines()) if ln.strip()), "")
                loop.call_soon_threadsafe(ctx.progress, 0.0, line.strip()[:200], "running")

        log.info("task=%s shell=%s cwd=%s command=%r", ctx.task_id, shell, cwd, command[:2000])
        cancel = threading.Event()
        work = asyncio.ensure_future(asyncio.to_thread(
            st.sandbox.run, argv, cwd, env, stdin, on_output, timeout, cancel))
        try:
            result = await asyncio.shield(work)
        except asyncio.CancelledError:
            cancel.set()  # kills the whole process tree
            with contextlib.suppress(Exception):
                await work
            raise
        except OSError as e:
            raise Permanent(f"could not start {shell}: {e}", code="START_FAILED") from e
        finally:
            if script is not None:
                script.unlink(missing_ok=True)
        out, err = captures["stdout"].text(), captures["stderr"].text()
        log.info("task=%s exit=%s timed_out=%s %.1fs", ctx.task_id, result.exit_code, result.timed_out,
                 result.duration_s)
        return result, out, err, any(c.truncated for c in captures.values())

    @d.operation(
        "install",
        description=(
            "Install software by name, for example: " + packages.EXAMPLES + ". Takes conda-forge package names; no "
            "admin rights needed. Afterwards the programs work in shell.run. Returns their names and how to use them."
        ),
        long_running=True,
        input_schema={
            "type": "object", "required": ["packages"], "x-nano-timeout-ms": int(st.max_timeout_s * 1000) + 30_000,
            "properties": {"packages": {"type": "array", "items": {"type": S}, "minItems": 1, "maxItems": 20}},
        },
    )
    async def install(ctx: TaskContext, args: dict[str, Any]) -> dict[str, Any]:
        try:
            specs = packages.names(args["packages"])
            bootstrap = pkgs.bootstrap()
        except ValueError as e:
            raise InvalidInput(str(e)) from e
        if not specs:
            raise InvalidInput("packages must not be empty")
        await ready()
        env, limit = space.env(pkgs.env()), st.max_timeout_s

        async def step(command: str | list[str], shell: str = "") -> tuple[Any, str, str, bool]:
            return await execute(ctx, shell, command, space.root, env, limit)

        async with installing:
            have = await asyncio.to_thread(pkgs.installed)
            new = [s for s in specs if s not in have]  # a spec with a version always goes through the solver
            if new:
                free = shutil.disk_usage(space.root).free / 1e9
                if free < packages.MIN_FREE_GB:
                    raise Unavailable(f"only {free:.1f} GB of disk space is left, so nothing was installed; the user has "
                                      f"to free some (at least {packages.MIN_FREE_GB} GB)", code="DISK_FULL", retryable=False)
                if not pkgs.exe.is_file():
                    ctx.progress(0.0, "downloading the package manager", "installing")
                    result, out, err, _ = await step(bootstrap[1], bootstrap[0])
                    if result.exit_code:
                        raise failure(result, out, err, limit)
                ctx.progress(0.1, f"installing {', '.join(new)}", "installing")
                result, out, err, _ = await step(pkgs.install(new))
                if result.exit_code or result.timed_out:
                    missing = packages.unknown(out + err)
                    if not missing:
                        raise failure(result, out, err, limit)
                    hints = []
                    for name in missing[:3]:
                        close = await asyncio.to_thread(packages.similar, name)
                        hints.append(f"there is no package {name!r}" + (f"; similar: {', '.join(close)}" if close else ""))
                    raise NotFound("nothing was installed: " + "; ".join(hints) + ". If none fits, look up online which "
                                   "conda-forge package has it, or how to install it another way with shell.run.")
                for shell, script in pkgs.shims(new):
                    await step(script, shell)
                await step([str(pkgs.exe), "clean", "--no-rc", "--all", "-y", "-q"])
                have = await asyncio.to_thread(pkgs.installed)
        found = {packages.bare(s): have.get(packages.bare(s), {}) for s in specs}
        return {
            "installed": {n: p.get("version", "") for n, p in found.items()}, "already_there": not new,
            "programs": {n: p.get("programs", [])[:40] for n, p in found.items()},
            "usage": {n: packages.USAGE[n] for n in found if n in packages.USAGE},
        }

    @d.operation(
        "info",
        description="Describe this machine: OS, shells, install location, disk space, and where given programs are.",
        input_schema={"type": "object", "properties": {
            "programs": {"type": "array", "items": {"type": S}, "description": 'e.g. ["pdflatex", "node"]'}}},
    )
    async def info(ctx: TaskContext, args: dict[str, Any]) -> dict[str, Any]:
        await ready()
        search = os.pathsep.join(space.search_path())
        names = [str(n) for n in args.get("programs") or ["python", "node", "npm", "git", "curl", "tar", "perl"]]
        found = await asyncio.to_thread(lambda: {n: shutil.which(n, path=search) for n in names})
        opt = space.root / "opt"
        return {
            "os": f"{platform.system()} {platform.release()}", "arch": platform.machine(),
            "shells": list(SHELLS), "admin": False, "confined_by": st.sandbox.kind,
            "space": str(space.root), "install_into": str(opt), "extra_path_file": str(space.paths_file),
            "installed": sorted(p.name for p in opt.iterdir() if p != pkgs.prefix),
            "packages": sorted(await asyncio.to_thread(pkgs.installed)) if pkgs.prefix.is_dir() else [], "workspace": str(space.workspace),
            "notes": NOTES, "programs": found, "free_disk_gb": round(shutil.disk_usage(space.root).free / 1e9, 1),
        }

    return d


def main() -> None:
    build_daemon().main()


if __name__ == "__main__":
    main()
