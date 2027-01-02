"""Nano servers daemon: look at and act on the user's servers over SSH.

Operations
    list     the servers the user has listed; connects to none
    status   uptime, memory, disks, failed services of one server or all
    look     one kind of detail: services, processes, ports, containers, ...
    logs     the last lines of a service's or the system's log
    run      any command

The first four run fixed, read-only scripts: a caller chooses which one, and
fills in a name that is checked against a pattern. Anything else is ``run``,
which declares ``x-nano-effects: command``: the orchestrator shows the user the
exact command and server, every time, and runs it only after a yes. Whether a
command only reads cannot be told from its text, so ``run`` always asks.

Servers, host keys and the SSH key come from ``NANO_SERVERS_DIR`` (registry.py).
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import shlex
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from nano_daemon import InvalidInput, Permanent, TaskContext, ToolDaemon, Unavailable

from .registry import Registry, Server

log = logging.getLogger("nano.servers")
S = "string"
READ_TIMEOUT_S, RUN_TIMEOUT_S, MAX_RUN_TIMEOUT_S = 40, 120, 1800
MAX_OUTPUT = 20_000
MAX_COMMAND = 2_000  # Windows limits a command line to 8191 characters, and encoding makes it longer
UNIT_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_@:. -]{0,99}")
HOW_TO_ADD = "The user adds servers in a terminal: nanoctl ssh add NAME USER@HOST"

# -- what is read ------------------------------------------------------------------------

_HAVE = 'have() { command -v "$1" >/dev/null 2>&1; }\n'
LINUX = {
    "status": """echo "host: $(hostname)"; (. /etc/os-release && echo "system: $PRETTY_NAME") 2>/dev/null
echo "uptime: $(uptime)"
echo "-- memory (MB)"; free -m 2>/dev/null
echo "-- disks"; df -hP -x tmpfs -x devtmpfs -x overlay -x squashfs 2>/dev/null || df -hP
if have systemctl; then echo "-- failed services"; systemctl --failed --no-legend --plain --no-pager; fi
[ -e /var/run/reboot-required ] && echo "a restart is required"
true""",
    "services": "if have systemctl; then systemctl list-units --type=service --state=running,failed --no-legend --plain "
                "--no-pager; else service --status-all 2>&1; fi",
    "processes": "ps -eo pid,user,pcpu,pmem,etime,comm --sort=-pcpu | head -n 26",
    "ports": "if have ss; then ss -tuln; else netstat -tuln; fi",
    "containers": "if have docker; then docker ps -a --format 'table {{.Names}}\\t{{.Image}}\\t{{.Status}}\\t{{.Ports}}'; "
                  "elif have podman; then podman ps -a; else echo 'neither docker nor podman is installed'; fi",
    "updates": "if have apt; then apt list --upgradable 2>/dev/null; elif have dnf; then dnf -q --cacheonly list --upgrades; "
               "elif have pacman; then pacman -Qu; elif have apk; then apk list -u; else echo 'unknown package manager'; fi; true",
    "logins": "echo '-- now'; who; echo '-- last'; last -n 20",
}
WINDOWS = {
    "status": """$o = Get-CimInstance Win32_OperatingSystem
"host: $env:COMPUTERNAME"; "system: $($o.Caption) $($o.Version)"; "up since: $($o.LastBootUpTime.ToString('yyyy-MM-dd HH:mm'))"
"memory: {0:N1} of {1:N1} GB free" -f ($o.FreePhysicalMemory/1MB), ($o.TotalVisibleMemorySize/1MB)
"cpu load: $((Get-CimInstance Win32_Processor | Measure-Object LoadPercentage -Average).Average) %"
"-- disks"
Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3' | ForEach-Object { "{0} {1:N1} of {2:N1} GB free" -f $_.DeviceID, ($_.FreeSpace/1GB), ($_.Size/1GB) }
"-- automatic services that are not running"
Get-CimInstance Win32_Service -Filter "StartMode='Auto' AND State<>'Running' AND ExitCode<>0" | ForEach-Object { "$($_.Name): $($_.State), exit code $($_.ExitCode)" }""",
    "services": "Get-Service -ErrorAction SilentlyContinue | Where-Object Status -eq 'Running' | Sort-Object Name | ForEach-Object { \"$($_.Name): $($_.DisplayName)\" }",
    "processes": "Get-Process | Sort-Object WorkingSet64 -Descending | Select-Object -First 25 Id, ProcessName, "
                 "@{n='MB';e={[int]($_.WorkingSet64/1MB)}}, @{n='CPU_s';e={[int]$_.CPU}} | Format-Table -AutoSize | Out-String -Width 200",
    "ports": "Get-NetTCPConnection -State Listen | Sort-Object LocalPort -Unique | ForEach-Object { \"$($_.LocalAddress):$($_.LocalPort) "
             "$((Get-Process -Id $_.OwningProcess -ErrorAction SilentlyContinue).ProcessName)\" }",
    "containers": "if (Get-Command docker -ErrorAction SilentlyContinue) { docker ps -a } else { 'docker is not installed' }",
    "updates": "'installed last:'; Get-HotFix | Sort-Object InstalledOn -Descending | Select-Object -First 15 HotFixID, Description, InstalledOn | "
               "Format-Table -AutoSize | Out-String -Width 200",
    "logins": "quser 2>$null; exit 0",
}
DETAILS = tuple(k for k in LINUX if k != "status")


def logs_script(system: str, service: str, lines: int) -> str:
    if service and not UNIT_RE.fullmatch(service):
        raise InvalidInput(f"{service!r} is not the name of a service")
    if system == "windows":
        found = (f"Get-WinEvent -FilterHashtable @{{LogName='System','Application'; ProviderName='{service}'}} -MaxEvents {lines}"
                 if service else f"Get-WinEvent -FilterHashtable @{{LogName='System','Application'; Level=1,2,3}} -MaxEvents {lines}")
        return (f"try {{ $e = {found} -ErrorAction Stop }} catch {{ \"no log entries: $($_.Exception.Message)\"; exit 0 }}\n"
                "$e | ForEach-Object { \"$($_.TimeCreated.ToString('yyyy-MM-dd HH:mm:ss')) $($_.LevelDisplayName) "
                "$($_.ProviderName): $(($_.Message -split \"`n\")[0])\" }")
    if not service:
        return f"if have journalctl; then journalctl -n {lines} --no-pager -o short-iso; else tail -n {lines} /var/log/syslog /var/log/messages; fi"
    q = shlex.quote(service)
    return (f"if have systemctl && systemctl cat -- {q} >/dev/null 2>&1; then journalctl -n {lines} --no-pager -o short-iso -u {q}; "
            f"elif have docker && docker inspect --type container {q} >/dev/null 2>&1; then docker logs --tail {lines} {q} 2>&1; "
            f"else echo 'there is no service or container with that name, or this user may not see it'; fi")


# -- running it ----------------------------------------------------------------------------

_PS_BEFORE = ("$ProgressPreference='SilentlyContinue'\n[Console]::OutputEncoding=New-Object Text.UTF8Encoding $false\n"
              "$global:LASTEXITCODE=0\n")
_PS_AFTER = "\n$ok=$?; if ($LASTEXITCODE) { exit $LASTEXITCODE }; if (-not $ok) { exit 1 }; exit 0"


def remote_command(system: str, script: str, timeout_s: float) -> str:
    """One command line that runs ``script``, whatever the login shell is."""
    if system == "windows":
        encoded = base64.b64encode((_PS_BEFORE + script + _PS_AFTER).encode("utf-16-le")).decode()
        return f"powershell.exe -NoLogo -NoProfile -NonInteractive -OutputFormat Text -EncodedCommand {encoded}"
    # The server ends it too: closing the connection does not stop what runs there.
    return f"timeout -k 5 {int(timeout_s)} sh -c {shlex.quote(script)}"


class Ended(Exception):
    """The connection did not do it; ``started`` if the command may have run."""

    def __init__(self, message: str, started: bool = False) -> None:
        super().__init__(message)
        self.started = started


def _collect(stream: Any, into: dict[str, Any]) -> None:
    head, tail = b"", b""
    while chunk := stream.read1(65536):
        room = MAX_OUTPUT // 3 - len(head)
        head, chunk = head + chunk[:max(room, 0)], chunk[max(room, 0):]
        into["cut"] = into.get("cut", False) or len(tail) + len(chunk) > MAX_OUTPUT
        tail = (tail + chunk)[-MAX_OUTPUT:]
    gap = b"\n... (cut) ...\n" if into.get("cut") else b""
    into["text"] = (head + gap + tail).decode("utf-8", "replace").replace("\r\n", "\n").strip()


def connection_problem(server: Server, err: str) -> str:
    last = err.strip()[-300:]
    if "Host key verification failed" in err or "REMOTE HOST IDENTIFICATION HAS CHANGED" in err or "host key is known" in err:
        return (f"{server.name} did not identify itself with the key the user confirmed. That can mean it was reinstalled, or "
                f"that it is another machine. The user can check and confirm it with: nanoctl ssh trust {server.name}")
    if "bad permissions" in err or "Load key" in err:
        return f"the SSH key for {server.name} on this machine cannot be used: {last}"
    if "Permission denied" in err:
        return f"{server.name} did not accept the SSH key for {server.user}. Help for the user: nanoctl ssh check {server.name}"
    return f"could not connect to {server.name} ({server.host}): {last or 'no answer'}"


def execute(argv: list[str], server: Server, timeout_s: float, cancel: threading.Event) -> tuple[int, str, str, bool]:
    """(exit code, output, errors, whether output was cut). Blocks."""
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError as e:
        raise Ended(f"the ssh program does not start on this machine: {e}") from e
    out: dict[str, Any] = {}
    err: dict[str, Any] = {}
    readers = [threading.Thread(target=_collect, args=a, daemon=True) for a in ((proc.stdout, out), (proc.stderr, err))]
    for t in readers:
        t.start()
    deadline = time.monotonic() + timeout_s
    late = False
    while proc.poll() is None:
        late = time.monotonic() > deadline
        if late or cancel.wait(0.05):
            proc.kill()
            break
    proc.wait()
    for t in readers:
        t.join(5)
    if late or cancel.is_set():
        raise Ended(f"no result from {server.name} in {timeout_s:.0f}s; it may still be running there", started=True)
    text, errors = out.get("text", ""), err.get("text", "")
    if proc.returncode == 255 and not text and re.search(
            r"^(ssh:|kex_|Host key|Permission denied|Connection (closed|reset|timed)|Load key|Bad permissions|.*@.*: Permission denied|@@@|.*host key)", errors, re.M):
        raise Ended(connection_problem(server, errors), started="Connection closed" in errors or "Connection reset" in errors)
    return proc.returncode, text, errors, bool(out.get("cut"))


def build_daemon(folder: Path | None = None, *, connect: Callable[[Registry, Server], list[str]] = Registry.ssh,
                 **daemon_kwargs: Any) -> ToolDaemon:
    d = ToolDaemon("servers", version="0.1.0", **daemon_kwargs)
    registry = Registry(folder or Path(os.environ.get("NANO_SERVERS_DIR") or ".nano-state/ssh"))

    def known() -> dict[str, Server]:
        try:
            return registry.servers()
        except ValueError as e:
            raise Unavailable(str(e), code="BAD_CONFIG", retryable=False) from e

    def find(name: Any) -> Server:
        servers = known()
        wanted = str(name or "").strip().lower()
        found = next((s for s in servers.values() if wanted in (s.name.lower(), s.host.lower())), None)
        if found is None:
            raise InvalidInput(f"there is no server {name!r}. " + (f"Known: {', '.join(servers)}. " if servers else "")
                               + HOW_TO_ADD, code="UNKNOWN_SERVER")
        return found

    async def on(server: Server, script: str, timeout_s: float) -> tuple[int, str, str, bool]:
        argv = [*connect(registry, server), remote_command(server.system, script, timeout_s)]
        cancel = threading.Event()
        work = asyncio.ensure_future(asyncio.to_thread(execute, argv, server, timeout_s + 15, cancel))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            cancel.set()
            raise

    async def read(server: Server, script: str) -> str:
        try:
            code, out, err, _ = await on(server, (_HAVE if server.system == "linux" else "") + script, READ_TIMEOUT_S)
        except Ended as e:
            raise Unavailable(str(e), code="SERVER_UNREACHABLE", retryable=False) from e
        if code and not out:
            raise Permanent(f"{server.name}: {err[-1500:] or f'exit code {code}'}", code="COMMAND_FAILED")
        return out + (f"\n(errors: {err[-600:]})" if code and err else "")

    def about(s: Server) -> dict[str, Any]:
        return {"server": s.name, "host": s.host, "system": s.system, **({"note": s.note} if s.note else {})}

    server_arg = {"type": S, "description": "name from servers.list"}

    @d.operation("list", description="The user's servers (name, address, system) that Nano can reach over SSH.",
                 input_schema={"type": "object", "properties": {}})
    async def list_servers(ctx: TaskContext, args: dict) -> dict:
        servers = known()
        return {"servers": [about(s) for s in servers.values()], "count": len(servers),
                **({} if servers else {"hint": HOW_TO_ADD})}

    @d.operation(
        "status",
        description="Are the user's servers up, and how are they: uptime, load, memory, disk space, failed services. "
                    "Read-only. Without a server: all of them.",
        input_schema={"type": "object", "properties": {"server": server_arg}, "x-nano-timeout-ms": 90_000}, long_running=True)
    async def status(ctx: TaskContext, args: dict) -> dict:
        chosen = [find(args["server"])] if args.get("server") else list(known().values())
        if not chosen:
            raise InvalidInput(f"no servers are listed. {HOW_TO_ADD}", code="UNKNOWN_SERVER")
        gate = asyncio.Semaphore(8)

        async def one(s: Server) -> dict[str, Any]:
            async with gate:
                try:
                    return {**about(s), "up": True, "status": await read(s, (LINUX if s.system == "linux" else WINDOWS)["status"])}
                except (Unavailable, Permanent) as e:
                    return {**about(s), "up": e.code != "SERVER_UNREACHABLE", "problem": str(e)}

        found = await asyncio.gather(*(one(s) for s in chosen))
        return {"servers": found, "unreachable": [f["server"] for f in found if not f["up"]], "untrusted_content": True}

    @d.operation(
        "look",
        description=f"Look something up on a server, read-only: {', '.join(DETAILS)}. For logs use servers.logs, for "
                    "anything else servers.run.",
        input_schema={"type": "object", "required": ["server", "what"], "x-nano-timeout-ms": 90_000,
                      "properties": {"server": server_arg, "what": {"type": S, "enum": list(DETAILS)}}}, long_running=True)
    async def look(ctx: TaskContext, args: dict) -> dict:
        s = find(args["server"])
        if args["what"] not in DETAILS:
            raise InvalidInput(f"what must be one of {', '.join(DETAILS)}")
        return {**about(s), args["what"]: await read(s, (LINUX if s.system == "linux" else WINDOWS)[args["what"]]),
                "untrusted_content": True}

    @d.operation(
        "logs",
        description="The last lines of a log on a server, read-only: of a service or container, or of the whole system.",
        input_schema={"type": "object", "required": ["server"], "x-nano-timeout-ms": 90_000, "properties": {
            "server": server_arg, "service": {"type": S, "description": "e.g. nginx; omit for the system log"},
            "lines": {"type": "integer", "minimum": 1, "maximum": 500, "description": "default 50"}}}, long_running=True)
    async def logs(ctx: TaskContext, args: dict) -> dict:
        s = find(args["server"])
        lines = max(1, min(int(args.get("lines") or 50), 500))
        return {**about(s), "log": await read(s, logs_script(s.system, str(args.get("service") or "").strip(), lines)),
                "untrusted_content": True}

    @d.operation(
        "run",
        description="Run a command on one of the user's servers: restart, update, install, change or delete something, or read "
                    "what the other servers tools cannot. sh on Linux, PowerShell on Windows. Nano asks the user first, by "
                    "itself. Nobody can type a password, so on Linux use sudo -n for what needs root.",
        object_key_argument="server", exclusive=True, long_running=True,
        input_schema={"type": "object", "required": ["server", "command"], "x-nano-effects": "command",
                      "x-nano-timeout-ms": (MAX_RUN_TIMEOUT_S + 60) * 1000, "properties": {
                          "server": server_arg, "command": {"type": S, "maxLength": MAX_COMMAND},
                          "timeout_s": {"type": "number", "description": f"default {RUN_TIMEOUT_S}"}}})
    async def run(ctx: TaskContext, args: dict) -> dict:
        s, command = find(args["server"]), str(args["command"]).strip()
        if not command or "\0" in command or len(command) > MAX_COMMAND:
            raise InvalidInput(f"command must be text of at most {MAX_COMMAND} characters")
        timeout = max(1.0, min(float(args.get("timeout_s") or RUN_TIMEOUT_S), MAX_RUN_TIMEOUT_S))
        log.info("task=%s server=%s command=%r", ctx.task_id, s.name, command)
        try:
            code, out, err, cut = await on(s, command, timeout)
        except Ended as e:
            # Never retried: it may have been carried out.
            raise Permanent(str(e) + (". Look at the server before doing it again" if e.started else ""),
                            code="COMMAND_UNFINISHED" if e.started else "SERVER_UNREACHABLE") from e
        log.info("task=%s server=%s exit=%s", ctx.task_id, s.name, code)
        if code == 124 and s.system == "linux":
            raise Permanent(f"stopped on {s.name} after {timeout:.0f}s. Output:\n{(out or err)[-3000:]}", code="COMMAND_TIMEOUT")
        if code:
            raise Permanent(f"exit code {code} on {s.name}. Output:\n" + ("\n".join(t[-2500:] for t in (out, err) if t) or "(none)"),
                            code="COMMAND_FAILED", details={"exit_code": str(code)})
        return {**about(s), "exit_code": code, "stdout": out, "stderr": err, "truncated": cut, "untrusted_content": True}

    return d


def main() -> None:
    build_daemon().main()
