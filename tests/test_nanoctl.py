"""nanoctl: dedicated-server helpers (no services are installed by these tests)."""

from __future__ import annotations

import argparse
import importlib.util
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("nanoctl", ROOT / "tools" / "scripts" / "nanoctl.py")
nanoctl = importlib.util.module_from_spec(_spec)
sys.modules["nanoctl"] = nanoctl
_spec.loader.exec_module(nanoctl)

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


def _args(**kw) -> argparse.Namespace:
    return argparse.Namespace(**{"with_pronsole": False, "config": "config/runtime.local.toml", **kw})


def test_set_env_values_replaces_in_place_and_appends(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# header\nNANO_LLM_MODEL=mistral\nNANO_API_TOKEN=\n# NANO_API_BIND=127.0.0.1\nOTHER=1\n")
    nanoctl.set_env_values(env, {"NANO_API_TOKEN": "abc", "NANO_API_BIND": "0.0.0.0", "NANO_API_ADDR": "0.0.0.0:8080"})
    lines = env.read_text().splitlines()
    assert lines[:5] == ["# header", "NANO_LLM_MODEL=mistral", "NANO_API_TOKEN=abc", "NANO_API_BIND=0.0.0.0", "OTHER=1"]
    assert lines[-1] == "NANO_API_ADDR=0.0.0.0:8080"
    assert nanoctl.load_dotenv(env)["NANO_API_TOKEN"] == "abc"


def test_set_env_values_prefers_live_assignment_over_comment(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# NANO_API_TOKEN=old-example\nNANO_API_TOKEN=live\n")
    nanoctl.set_env_values(env, {"NANO_API_TOKEN": "new"})
    assert env.read_text() == "# NANO_API_TOKEN=old-example\nNANO_API_TOKEN=new\n"


@pytest.mark.parametrize(("env", "host", "bad"), [
    ({}, "127.0.0.1", False),
    ({}, "0.0.0.0", True),
    ({"NANO_API_TOKEN": "t"}, "0.0.0.0", False),
    ({"NANO_API_ALLOW_INSECURE": "1"}, "192.168.1.5", False),
    ({}, "", True),
])
def test_exposure_problem(env, host, bad):
    assert (nanoctl.exposure_problem(env, host) is not None) is bad


def test_up_refuses_lan_bind_without_token(monkeypatch):
    monkeypatch.setattr(nanoctl, "base_env", lambda: {})
    with pytest.raises(SystemExit):
        nanoctl.local_up("all", _args(api_addr="0.0.0.0:8080", detach=True, service=False))


def test_systemd_unit_runs_foreground_supervisor():
    argv = nanoctl.service_argv(Path("/opt/nano/.venv/bin/python"), _args(with_pronsole=True), detached=False)
    unit = nanoctl.systemd_unit(argv, "nano", "boot")
    assert "User=nano" in unit and "WantedBy=multi-user.target" in unit
    exec_start = next(line for line in unit.splitlines() if line.startswith("ExecStart="))
    assert exec_start.endswith("up all --service --with-pronsole")
    assert "KillMode=mixed" in unit and "Restart=on-failure" in unit
    user_unit = nanoctl.systemd_unit(argv, None, "logon")
    assert "User=" not in user_unit and "WantedBy=default.target" in user_unit


def test_systemd_unit_quotes_paths_with_spaces():
    unit = nanoctl.systemd_unit(["/home/a b/python", "x"], "u", "boot")
    assert 'ExecStart="/home/a b/python" x' in unit


@pytest.mark.parametrize("at", ["boot", "logon"])
def test_windows_task_xml(at):
    argv = nanoctl.service_argv(Path(r"C:\nano\.venv\Scripts\python.exe"), _args(), detached=at == "logon")
    xml = nanoctl.windows_task_xml(argv, r"HOST\me", at)
    root = ET.fromstring(xml.replace('encoding="UTF-16"', ""))
    settings = root.find("t:Settings", NS)
    assert settings.find("t:ExecutionTimeLimit", NS).text == "PT0S"  # never killed after 72h
    assert settings.find("t:DisallowStartIfOnBatteries", NS).text == "false"
    principal = root.find("t:Principals/t:Principal", NS)
    assert principal.find("t:UserId", NS).text == r"HOST\me"
    exe = root.find("t:Actions/t:Exec", NS)
    assert exe.find("t:Command", NS).text.endswith("python.exe")
    args = exe.find("t:Arguments", NS).text
    if at == "boot":
        assert root.find("t:Triggers/t:BootTrigger", NS) is not None
        assert principal.find("t:LogonType", NS).text == "S4U"
        assert args.endswith("up all --service")
    else:
        assert root.find("t:Triggers/t:LogonTrigger/t:UserId", NS).text == r"HOST\me"
        assert principal.find("t:LogonType", NS).text == "InteractiveToken"
        assert "up all -d" in args


def test_rotating_log(tmp_path):
    log = nanoctl.RotatingLog(tmp_path / "x.log", max_bytes=100, keep=2)
    for i in range(12):
        log.write(f"line {i:02d} ".encode() * 3)  # 24 bytes
    log.close()
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["x.log", "x.log.1", "x.log.2"]
    assert all(p.stat().st_size <= 100 for p in tmp_path.iterdir())
    assert b"line 11" in (tmp_path / "x.log").read_bytes()


def test_server_urls():
    assert nanoctl.server_urls({"NANO_API_ADDR": "127.0.0.1:8080"}) == ["http://127.0.0.1:8080/"]
    assert nanoctl.server_urls({"NANO_API_ADDR": "10.0.0.7:9000"}) == ["http://10.0.0.7:9000/"]
    urls = nanoctl.server_urls({"NANO_API_ADDR": "0.0.0.0:8080"})
    assert urls and all(u.startswith("http://") and u.endswith(":8080/") for u in urls)


def test_child_reaper_kills_children_when_supervisor_dies(tmp_path):
    """A supervisor killed outright (no cleanup) must not leave children behind."""
    script = tmp_path / "sup.py"
    pidfile = tmp_path / "child.pid"
    script.write_text(
        "import subprocess, sys, time, importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('nanoctl', r'{ROOT / 'tools' / 'scripts' / 'nanoctl.py'}')\n"
        "m = importlib.util.module_from_spec(spec); sys.modules['nanoctl'] = m; spec.loader.exec_module(m)\n"
        "r = m.ChildReaper()\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], preexec_fn=r.preexec())\n"
        "r.adopt(p)\n"
        f"open(r'{pidfile}', 'w').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    sup = subprocess.Popen([sys.executable, str(script)])
    try:
        deadline = time.monotonic() + 20
        while not pidfile.exists() or not pidfile.read_text():
            assert time.monotonic() < deadline, "supervisor did not start its child"
            time.sleep(0.1)
        child = int(pidfile.read_text())
        assert nanoctl.pid_alive(child)
        sup.kill()  # TerminateProcess / SIGKILL: no finally blocks run
        sup.wait(10)
        deadline = time.monotonic() + 10
        while nanoctl.pid_alive(child) and time.monotonic() < deadline:
            time.sleep(0.1)
        if not (nanoctl.IS_WIN or sys.platform.startswith("linux")):
            pytest.skip("no reaper on this platform")
        assert not nanoctl.pid_alive(child)
    finally:
        sup.kill()
