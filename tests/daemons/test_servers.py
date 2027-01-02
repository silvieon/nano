"""The servers daemon: the real ssh client against a real SSH server on loopback."""

from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import sys

import pytest
from nano_servers import daemon as servers
from nano_servers.registry import Registry, Server, program
from ssh_server import SH, SshServer, local_server, local_system

from nano_daemon.testing import running

pytestmark = pytest.mark.skipif(not program("ssh"), reason="no OpenSSH client")
IS_WIN = os.name == "nt"


@pytest.fixture
def box(tmp_path):
    """(registry, server, how the registry knows it), ready to use."""
    server = local_server()
    registry = Registry(tmp_path / "ssh dir")
    server.allow(registry.make_key())
    entry = Server("box", "127.0.0.1", "me", local_system(), server.port, note="test")
    registry.save({"box": entry})
    registry.trust(entry, [f"{entry.known_as} {server.key.get_name()} {server.key.get_base64()}"])
    yield registry, server, entry
    server.close()


def client(registry, tmp_path):
    return running(servers.build_daemon(registry.folder, state_dir=tmp_path / "state"))


async def test_reading_and_running(box, tmp_path):
    registry, server, _ = box
    async with client(registry, tmp_path) as c:
        assert (await c.ok("list"))["servers"] == [{"server": "box", "host": "127.0.0.1", "system": local_system(), "note": "test"}]
        found = await c.ok("status")
        assert found["unreachable"] == [] and re.search(r"disks\n.+", found["servers"][0]["status"]), found
        assert "host: " in found["servers"][0]["status"]
        assert len((await c.ok("look", {"server": "127.0.0.1", "what": "processes"}))["processes"].splitlines()) > 5
        assert (await c.ok("logs", {"server": "box", "lines": 3}))["log"]
        say = "Write-Output 'hé \"x\"'" if IS_WIN else "printf '%s' 'hé \"x\"'"
        ran = await c.ok("run", {"server": "BOX", "command": say})
        assert ran["stdout"] == 'hé "x"' and ran["exit_code"] == 0
        state, _, err, _ = await c.call("run", {"server": "box", "command": "echo before; exit 3"})
        assert state == "FAILED" and err.code == "COMMAND_FAILED" and "code 3" in err.message and "before" in err.message
        assert not err.retryable


async def test_only_listed_and_confirmed_servers(box, tmp_path):
    registry, server, entry = box
    async with client(registry, tmp_path) as c:
        for name in ("other", "-oProxyCommand=calc", "127.0.0.2"):
            _, _, err, _ = await c.call("run", {"server": name, "command": "hostname"})
            assert err.code == "UNKNOWN_SERVER" and "Known: box" in err.message
        server.allowed.clear()
        _, _, err, _ = await c.call("run", {"server": "box", "command": "hostname"})
        assert err.code == "SERVER_UNREACHABLE" and "nanoctl ssh check box" in err.message
        registry.trust(entry, [f"{entry.known_as} ssh-ed25519 {base64.b64encode(b'x' * 51).decode()}"])
        found = await c.ok("status", {"server": "box"})
        assert found["unreachable"] == ["box"] and "nanoctl ssh trust box" in found["servers"][0]["problem"], found
    assert server.commands == []


async def test_names_cannot_become_commands(box, tmp_path):
    registry, server, _ = box
    async with client(registry, tmp_path) as c:
        for service in ("x; reboot", "$(reboot)", "a'b", "-u", "x\nreboot", "`id`"):
            _, _, err, _ = await c.call("logs", {"server": "box", "service": service})
            assert err.code == "INVALID_INPUT", service
        state, *_ = await c.call("look", {"server": "box", "what": "status; reboot"})
        assert state == "FAILED"
    assert server.commands == []


async def test_a_command_that_takes_too_long(box, tmp_path, monkeypatch):
    registry, _, _ = box
    monkeypatch.setattr(servers, "execute", lambda argv, s, t, cancel, real=servers.execute: real(argv, s, 2, cancel))
    async with client(registry, tmp_path) as c:
        _, _, err, _ = await c.call("run", {"server": "box", "command": "sleep 6"})
        assert err.code == "COMMAND_UNFINISHED" and "Look at the server" in err.message and not err.retryable


def test_a_bad_list_is_refused(tmp_path):
    for name, host, user in (("a b", "h", "u"), ("a", "-oX", "u"), ("a", "h h", "u"), ("a", "h", "-l")):
        with pytest.raises(ValueError):
            Server(name, host, user, "linux")
    registry = Registry(tmp_path)
    registry.save({"a.b": Server("a.b", "10.0.0.1", "u", "linux", note='say "hi"')})
    assert registry.servers()["a.b"].note == 'say "hi"'
    registry.file.write_text('[servers.a]\nhost = "h"\nuser = "u"\nsystem = "linux"\nshell = "x"\n')
    with pytest.raises(ValueError, match="servers.toml"):
        registry.servers()


@pytest.mark.skipif(not SH, reason="no sh")
@pytest.mark.parametrize("what", ["status", *servers.DETAILS, "log", "log of nginx"])
def test_the_linux_scripts_are_valid(what):
    script = servers._HAVE + (servers.logs_script("linux", what.partition(" of ")[2], 5) if what.startswith("log ") or what == "log"
                              else servers.LINUX[what])
    assert subprocess.run([SH, "-n", "-c", script], capture_output=True).returncode == 0
    line = servers.remote_command("linux", script, 20)
    done = subprocess.run([SH, "-c", line], capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
    assert b"syntax error" not in done.stderr


@pytest.mark.skipif(not SH, reason="no sh")
def test_nanoctl_ssh(tmp_path):
    server = SshServer([SH, "-c"])
    env = {**os.environ, "NANO_SERVERS_DIR": str(tmp_path / "ssh"), "PYTHONIOENCODING": "utf-8"}

    def ctl(*args):
        done = subprocess.run([sys.executable, "tools/scripts/nanoctl.py", "ssh", *args], env=env, capture_output=True,
                              text=True, encoding="utf-8", stdin=subprocess.DEVNULL, timeout=60)
        return done.returncode, done.stdout + done.stderr

    try:
        target = ("web1", "admin@127.0.0.1", f"--port={server.port}")
        code, out = ctl("add", *target)
        assert code and "SHA256:" in out and "--fingerprint" in out and not (tmp_path / "ssh" / "servers.toml").exists()
        print_ = re.search(r"SHA256:\S+", out)[0]
        assert ctl("add", *target, "--fingerprint=SHA256:nope")[0] == 1
        code, out = ctl("add", *target, f"--fingerprint={print_}", "--note=the web server")
        assert code == 1 and "added web1 (linux)" in out and "authorized_keys" in out, out
        server.allow(re.search(r"^ssh-ed25519 .*$", out, re.M)[0])
        assert ctl("check", "web1") == (0, "web1: Nano can log in\n")
        assert f"admin@127.0.0.1:{server.port}  linux  the web server" in ctl("list")[1]
        assert ctl("remove", "web1")[0] == 0 and "none yet" in ctl("list")[1]
    finally:
        server.close()


def test_programs_are_the_systems_own():
    if IS_WIN:
        assert "system32" in program("ssh").lower()
    else:
        assert program("ssh") == shutil.which("ssh")
