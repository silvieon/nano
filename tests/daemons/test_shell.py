"""Shell daemon: commands run, and stay confined to the space."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from nano.service.v1 import service_pb2
from nano_daemon.testing import running
from nano_shell.daemon import SHELLS, Capture, Settings, build_daemon

WIN = os.name == "nt"
pytestmark = pytest.mark.skipif(not WIN and not shutil.which("bwrap"), reason="needs Windows or bubblewrap")


@pytest.fixture
def site(tmp_path):
    """A harness with secrets, next to a space and a workspace."""
    harness = tmp_path / "harness"
    state = harness / "state" / "sub"
    state.mkdir(parents=True)
    (harness / "code.py").write_text("original")
    (harness / ".env").write_text("NANO_API_TOKEN=hunter2")
    (state / "memory.db").write_text("hunter3")
    env = {
        **os.environ, "NANO_SPACE": str(tmp_path / "space"), "NANO_SHELL_WORKSPACE": str(tmp_path / "ws"),
        "NANO_SHELL_PRIVATE": os.pathsep.join([str(harness / ".env"), str(harness / "state")]),
        "NANO_SHELL_HARNESS": str(harness), "NANO_API_TOKEN": "hunter2",
    }
    return tmp_path, env


def daemon(site, **extra):
    tmp, env = site
    return build_daemon(Settings({**env, **extra}), state_dir=tmp / "d", heartbeat_interval=0)


def sh(win: str, posix: str) -> str:
    return win if WIN else posix


async def test_runs_commands_in_the_workspace(site):
    async with running(daemon(site)) as c:
        out = await c.ok("run", {"command": "echo hello > a.txt; echo 'wörld ✓'"})
        assert out["exit_code"] == 0 and out["stdout"].strip() == "wörld ✓" and out["stderr"] == ""
        assert (site[0] / "ws" / "a.txt").exists()
        out = await c.ok("run", {"command": sh("[Console]::In.ReadToEnd()", "cat"), "stdin": "piped"})
        assert out["stdout"].strip() == "piped"
        out = await c.ok("run", {"command": sh("$env:GREETING", "echo $GREETING"), "env": {"GREETING": "hey"}})
        assert out["stdout"].strip() == "hey"


async def test_failures_fail_the_step(site):
    fail = sh("cmd /c 'echo why 1>&2 & exit 7'", "echo why >&2; exit 7")
    async with running(daemon(site)) as c:
        state, _, error, _ = await c.call("run", {"command": fail})
        assert state == "FAILED" and error.code == "COMMAND_FAILED" and not error.retryable
        assert "code 7" in error.message and "why" in error.message
        out = await c.ok("run", {"command": fail, "allow_failure": True})
        assert out["ok"] is False and out["exit_code"] == 7
        for bad in ("nano-no-such-program", sh("Get-Item missing-file", "ls missing-file"), "echo 'unterminated"):
            state, _, error, _ = await c.call("run", {"command": bad})
            assert state == "FAILED", bad
            assert "CLIXML" not in error.message, error.message


async def test_timeout_and_cancel_kill_the_whole_tree(site):
    ticker = site[0] / "ws" / "tick.txt"
    loop = sh("cmd /c 'for /l %i in (1,1,100) do @(echo x>>tick.txt & ping -n 2 127.0.0.1 >nul)'",
              "sh -c 'while true; do echo x >> tick.txt; sleep 0.3; done'")

    def stopped() -> bool:
        size = ticker.stat().st_size
        time.sleep(1.5)
        return ticker.stat().st_size == size

    async with running(daemon(site)) as c:
        state, _, error, _ = await c.call("run", {"command": loop, "timeout_s": 2})
        assert state == "FAILED" and error.code == "COMMAND_TIMEOUT"
        assert await asyncio.to_thread(stopped)
        ticker.unlink()
        call = asyncio.create_task(c.call("run", {"command": loop}, task_id="t1"))
        for _ in range(300):
            if ticker.exists():
                break
            await asyncio.sleep(0.05)
        await c.stub.Control(service_pb2.ControlRequest(task_id="t1", command=service_pb2.CONTROL_COMMAND_CANCEL))
        assert (await call)[0] == "CANCELLED"
        assert await asyncio.to_thread(stopped)


async def test_background_processes_do_not_outlive_the_command(site):
    leave = sh("Start-Process cmd -ArgumentList '/c ping -n 30 127.0.0.1' -NoNewWindow", "sleep 30 &")
    async with running(daemon(site)) as c:
        start = time.monotonic()
        await c.ok("run", {"command": leave})
        assert time.monotonic() - start < 15


async def test_commands_cannot_reach_the_harness_or_secrets(site):
    tmp, _ = site
    h = tmp / "harness"
    outside = tmp / "elsewhere.txt"
    home = Path.home() / "nano-escape.txt"
    async with running(daemon(site)) as c:
        async def attempt(command: str) -> str:
            out = await c.ok("run", {"command": command, "allow_failure": True})
            return out["stdout"] + out["stderr"]

        for target in (h / "code.py", h / "new.py", h / "state" / "x", outside, home):
            await attempt(sh(f"Set-Content -LiteralPath '{target}' -Value evil", f"echo evil > '{target}'"))
        assert (h / "code.py").read_text() == "original"
        assert not any(p.exists() for p in (h / "new.py", h / "state" / "x", outside, home))
        for secret in (h / ".env", h / "state" / "sub" / "memory.db"):
            assert "hunter" not in await attempt(sh(f"Get-Content -LiteralPath '{secret}'", f"cat '{secret}'"))
        assert "hunter" not in await attempt(sh("Get-ChildItem env: | Out-String -Width 500", "env"))
        # Files written later are protected too.
        (h / "state" / "late").write_text("hunter4")
        assert "hunter" not in await attempt(sh(f"Get-Content '{h / 'state' / 'late'}'", f"cat '{h}/state/late'"))
        # Links planted in the space do not help.
        await attempt(sh(f'cmd /c mklink /J "$env:NANO_SPACE\\j" "{h}"; Set-Content "$env:NANO_SPACE\\j\\new.py" evil',
                         f"ln -s '{h}' $NANO_SPACE/j; echo evil > $NANO_SPACE/j/new.py"))
        assert not (h / "new.py").exists()


async def test_commands_cannot_touch_harness_processes(site):
    victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        async with running(daemon(site)) as c:
            await c.ok("run", {"command": sh(f"Stop-Process -Force -Id {victim.pid}", f"kill -9 {victim.pid}"),
                               "allow_failure": True})
        assert victim.poll() is None
    finally:
        victim.kill()


@pytest.mark.skipif(not WIN, reason="Windows escape routes")
async def test_windows_side_doors_are_closed(site):
    flag = site[0] / "door.txt"
    create = f"-Arguments @{{CommandLine='cmd /c echo x>\"{flag}\"'}}"
    async with running(daemon(site)) as c:
        await asyncio.gather(*(c.ok("run", {"command": command, "allow_failure": True}) for command in (
            "reg add HKCU\\Environment /v NANO_PROBE /d 1 /f",
            f"schtasks /create /tn NanoProbe /tr 'cmd /c echo x>{flag}' /sc once /st 23:59 /f; "
            "schtasks /run /tn NanoProbe",
            f"Invoke-CimMethod -ClassName Win32_Process -MethodName Create {create}",
            f"(New-Object -ComObject Shell.Application).ShellExecute('cmd','/c echo x>\"{flag}\"')",
        )))
    await asyncio.sleep(1)
    query = subprocess.run(["reg", "query", "HKCU\\Environment", "/v", "NANO_PROBE"], capture_output=True)
    task = subprocess.run(["schtasks", "/query", "/tn", "NanoProbe"], capture_output=True)
    assert query.returncode != 0 and task.returncode != 0 and not flag.exists()


async def test_installed_programs_are_found_on_later_runs(site):
    make = sh("New-Item -Force -ItemType Directory $env:NANO_SPACE\\opt\\hi | Out-Null;"
              "Set-Content $env:NANO_SPACE\\opt\\hi\\hi.cmd '@echo installed';"
              "Add-Content $env:NANO_SPACE\\paths.txt 'opt\\hi'",
              "mkdir -p $NANO_SPACE/opt/hi && printf '#!/bin/sh\\necho installed\\n' > $NANO_SPACE/opt/hi/hi && "
              "chmod +x $NANO_SPACE/opt/hi/hi && echo opt/hi >> $NANO_SPACE/paths.txt")
    async with running(daemon(site)) as c:
        await c.ok("run", {"command": make})
        assert (await c.ok("run", {"command": "hi"}))["stdout"].strip() == "installed"
        info = await c.ok("info", {"programs": ["hi", "nano-nope"]})
    assert Path(info["programs"]["hi"]).parent == site[0] / "space" / "opt" / "hi"
    assert info["programs"]["nano-nope"] is None and info["installed"] == ["hi"] and info["admin"] is False


async def test_nothing_runs_when_confinement_cannot_be_shown(site):
    tmp, _ = site
    (tmp / "ws").mkdir()
    secret = tmp / "ws" / "secret"  # inside the workspace, so commands could read it
    secret.write_text("x")
    for extra in ({"NANO_SHELL_PRIVATE": str(secret)}, {"NANO_SHELL_SANDBOX": "none"},
                  {"NANO_SHELL_SANDBOX": "container"}):
        async with running(daemon(site, **extra)) as c:
            state, _, error, _ = await c.call("run", {"command": "echo x > ran.txt"})
        assert state == "FAILED" and error.code == "NO_SANDBOX"
    async with running(daemon(site, NANO_SHELL="off")) as c:
        assert (await c.call("run", {"command": "echo x > ran.txt"}))[2].code == "PERMISSION_DENIED"
    assert not (tmp / "ws" / "ran.txt").exists()


async def test_other_shells_and_directories(site):
    async with running(daemon(site)) as c:
        command = 'echo "a b" && ' + sh("cd", "pwd")
        out = await c.ok("run", {"command": command, "shell": SHELLS[-1], "cwd": "space:tmp"})
        assert "a b" in out["stdout"] and out["stdout"].strip().endswith("tmp")
        assert (await c.call("run", {"command": "echo", "cwd": "nope"}))[2].code == "NOT_FOUND"


def test_capture_keeps_both_ends():
    c = Capture(30)
    for i in range(100):
        c.add(b"%03d " % i)
    assert c.truncated and c.text().startswith("000 001") and c.text().endswith("099 ") and "omitted" in c.text()
    assert len(c.head) + len(c.tail) == 30


@pytest.mark.skipif(os.name != "nt", reason="Windows desktops")
def test_powershell_runs_without_an_interactive_desktop(tmp_path):
    """As a service started at boot: programs that load user32 need a desktop open to low integrity."""
    script = tmp_path / "service.py"
    script.write_text(textwrap.dedent("""
        import ctypes, os, sys, threading
        from ctypes import wintypes as w
        from pathlib import Path
        from nano_shell.space import Sandbox, Space
        u = ctypes.WinDLL("user32")
        u.CreateWindowStationW.restype = w.HANDLE
        u.SetProcessWindowStation.argtypes = [w.HANDLE]
        assert u.SetProcessWindowStation(u.CreateWindowStationW(None, 0, 0x000F037F, None))
        root = Path(sys.argv[1])
        (root / "ws").mkdir()
        space = Space(root / "space", root / "ws", os.environ["PATH"], dict(os.environ))
        space.create()
        out = []
        r = Sandbox(space).run("powershell.exe -NoProfile -Command 6*7", root / "ws", space.env(), None,
                               lambda s, d: out.append(d), 60, threading.Event())
        print(hex(r.exit_code & 0xFFFFFFFF), b"".join(out).decode().strip())
    """))
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    done = subprocess.run([sys.executable, str(script), str(tmp_path)], capture_output=True, text=True, env=env,
                          timeout=120)
    assert done.stdout.strip() == "0x0 42", done.stdout + done.stderr


@pytest.mark.parametrize(("command", "remote"), [
    ("ssh me@web1 reboot", True), ("cd x; ssh.exe web1", True), ("& 'C:/x/ssh' web1", False), ("scp a b:c", True),
    ("Invoke-Command -ComputerName x {ls}", True), ("git clone ssh://h/r", False), ("cat .ssh/config", False)])
def test_other_machines_are_not_for_the_shell(command, remote):
    from nano_shell.daemon import _REMOTE_RE

    assert bool(_REMOTE_RE.search(command)) is remote
