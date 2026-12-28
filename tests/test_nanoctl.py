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
    monkeypatch.setattr(nanoctl, "base_env", lambda: {"NANO_SHELL": "off"})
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


def test_boot_install_runs_the_admin_owned_copy():
    prefix = Path(r"C:\Program Files\Nano") if nanoctl.IS_WIN else Path("/opt/nano")
    argv = nanoctl.service_argv(prefix / "python" / "python", _args(), detached=False, root=prefix)
    assert argv[1] == "-I" and argv[2].startswith(str(prefix))
    xml = nanoctl.windows_task_xml(argv, r"HOST\me", "boot", prefix)
    sddl = ET.fromstring(xml.replace('encoding="UTF-16"', "")).find(
        "t:RegistrationInfo/t:SecurityDescriptor", NS).text
    assert sddl.startswith("O:BAG:BAD:P") and "(A;;GRGX;;;BU)" in sddl  # users: read and start only
    assert str(ROOT) not in xml and str(ROOT) not in nanoctl.systemd_unit(argv, "me", "boot", prefix)


def test_installed_copy_ignores_the_users_environment(monkeypatch, tmp_path):
    monkeypatch.setattr(nanoctl, "INSTALLED", {"data": str(tmp_path)})
    monkeypatch.setattr(nanoctl, "ROOT", tmp_path)
    (tmp_path / ".env").write_text("NANO_LLM_MODEL=m\n")
    for name in ("PYTHONPATH", "PYTHONSTARTUP", "OPENSSL_CONF", "LD_PRELOAD", "NANO_LLM_ADAPTER", "NANO_LLM_MODEL"):
        monkeypatch.setenv(name, "evil")
    monkeypatch.setenv("PATH", "evil")
    env = nanoctl.base_env()
    assert "evil" not in env.values() and env["NANO_LLM_MODEL"] == "m"


def test_generated_tokens_are_stable_and_optional(monkeypatch, tmp_path):
    monkeypatch.setattr(nanoctl, "RUN", tmp_path)
    monkeypatch.setattr(nanoctl, "base_env", lambda: {})
    env = nanoctl.local_env()
    assert len(env["NANO_API_TOKEN"]) > 20 and env["NANO_API_TOKEN"] != env["NANO_INTERNAL_TOKEN"]
    assert nanoctl.local_env() == env
    for off in ({"NANO_SHELL": "off"}, {"NANO_API_ALLOW_INSECURE": "1"}):
        monkeypatch.setattr(nanoctl, "base_env", lambda off=off: dict(off))
        assert "NANO_API_TOKEN" not in nanoctl.local_env() and nanoctl.local_env()["NANO_INTERNAL_TOKEN"]


def test_shell_daemon_gets_no_credentials(monkeypatch):
    env = nanoctl.shell_env({"NANO_LLM_API_KEY": "k", "NANO_API_TOKEN": "t", "NANO_BRAVE_API_KEY": "b",
                             "NANO_INTERNAL_TOKEN": "i", "NANO_SPACE": "s"})
    assert {"NANO_LLM_API_KEY", "NANO_API_TOKEN", "NANO_BRAVE_API_KEY"}.isdisjoint(env)
    assert env["NANO_INTERNAL_TOKEN"] == "i" and str(nanoctl.STATE) in env["NANO_SHELL_PRIVATE"]


def test_writable_probe_reports_an_unlocked_copy(tmp_path):
    (tmp_path / "config").mkdir()
    assert str(tmp_path / "config") in nanoctl._protected().writable(tmp_path)


def _install_args(**kw) -> argparse.Namespace:
    return _args(**{"at": "boot", "prefix": None, "as_me": False, "user": "nano", "data": None, **kw})


def test_boot_install_has_a_user_of_its_own_by_default():
    prefix, account, data = nanoctl._install_target(_install_args(), "me")
    assert account == "nano" and not data.is_relative_to(ROOT) and not data.is_relative_to(prefix)
    assert nanoctl._install_target(_install_args(as_me=True), "me") == (prefix, None, ROOT)
    assert nanoctl._install_target(_install_args(at="logon"), "me") == (None, None, ROOT)
    with pytest.raises(SystemExit):
        nanoctl._install_target(_install_args(user="Me"), "HOST\\me")

    unit = nanoctl.systemd_unit(["/opt/nano/python"], "nano", "boot", prefix, own_user=True)
    assert "User=nano" in unit and "ProtectHome=yes" in unit and "UMask=0007" in unit
    assert "ProtectHome" not in nanoctl.systemd_unit(["x"], "me", "boot", prefix)
    xml = nanoctl.windows_task_xml(["x"], r"HOST\nano", "boot", prefix, own_user=True)
    assert "<LogonType>Password</LogonType>" in xml and "<RunLevel>LeastPrivilege</RunLevel>" in xml


def test_runtime_config_points_at_the_data_directory(tmp_path):
    import tomllib

    text = nanoctl.render_runtime_config(ROOT / "config" / "runtime.local.toml", False, tmp_path)
    assert Path(tomllib.loads(text)["runtime"]["state_dir"]).is_relative_to(tmp_path)


@pytest.fixture
def account():
    return nanoctl._account()


def test_bring_over_copies_what_nano_knows_but_no_links(account, monkeypatch, tmp_path):
    source, data = tmp_path / "checkout", tmp_path / "data"
    for part in ("workspace/sub", ".nano-state/daemons/memory", ".nano-state/daemons/browser/profile"):
        (source / part).mkdir(parents=True)
    (source / "workspace" / "sub" / "a.txt").write_text("a")
    (source / ".nano-state" / "daemons" / "memory" / "m.db").write_text("m")
    (source / ".nano-state" / "daemons" / "browser" / "profile" / "Cookies").write_text("secret")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f").write_text("not for nano")
    link = source / "workspace" / "link"
    if nanoctl.IS_WIN:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True)
    else:
        link.symlink_to(outside)
        pytest.skip("needs root to hand the files over")
    assert account.bring_over(source, data, "nano") == [".nano-state/daemons/memory", "workspace"]
    copied = sorted(p.relative_to(data).as_posix() for p in data.rglob("*") if p.is_file())
    assert copied == [".nano-state/daemons/memory/m.db", "workspace/sub/a.txt"]


def test_data_directory_of_somebody_else_is_refused(account, tmp_path):
    """Anyone can create C:\\ProgramData\\Nano first, with a marker in it."""
    (tmp_path / account.MARKER).write_text('{"account": "nano"}')
    assert not account.ours(tmp_path)
    with pytest.raises(account.AccountError):
        account.prepare(tmp_path, "nano", "me")
    with pytest.raises(account.AccountError):
        account.delete_data(tmp_path)
    assert (tmp_path / account.MARKER).exists()
    for bad in ("", "a b", "x;y", "Nano$(1)", "-n", "a" * 30):
        with pytest.raises(account.AccountError):
            account.ensure(bad, tmp_path, "me")


@pytest.mark.skipif(not nanoctl.IS_WIN, reason="PowerShell")
def test_account_scripts_parse_and_values_are_not_code(account):
    parse = ("$e = $null; [void][Management.Automation.Language.Parser]::ParseInput($code, [ref]$null, [ref]$e); "
             "$e.Count")
    for script in (account._WIN_ENSURE, account._WIN_TASK, account._WIN_REMOVE):
        assert account._powershell(parse, code=script).strip() == "0"
    nasty = "a'; \"$(throw 1)\" `n"
    assert account._powershell("$x", x=nasty).rstrip("\r\n") == nasty
    with pytest.raises(account.AccountError):
        account._powershell("throw 'no'")


def test_commands_for_an_installed_service_go_to_its_copy(monkeypatch, tmp_path):
    monkeypatch.setattr(nanoctl, "service_info", lambda: {"account": "nano", "prefix": str(tmp_path), "data": "d"})
    monkeypatch.setattr(nanoctl, "running_groups", dict)
    monkeypatch.setattr(nanoctl, "_is_admin", lambda: True)
    monkeypatch.setattr(nanoctl, "need", lambda t: t)
    seen = []
    monkeypatch.setattr(nanoctl.subprocess, "run", lambda cmd, **kw: seen.append(cmd) or argparse.Namespace(returncode=0))
    assert nanoctl.cmd_logs(_args(target="local", component="api", lines=5, follow=False)) == 0
    assert seen[0][-4:] == ["logs", "api", "-n", "5"] and str(tmp_path / "tools" / "scripts" / "nanoctl.py") in seen[0]
    if nanoctl.IS_WIN:
        monkeypatch.setattr(nanoctl, "_is_admin", lambda: False)
        with pytest.raises(SystemExit):
            nanoctl.cmd_space(argparse.Namespace(space_cmd="reset"))


def test_kubernetes_gets_a_token_unless_it_has_one(monkeypatch):
    calls = []
    monkeypatch.setattr(nanoctl, "run", lambda cmd, **kw: 0)
    assert nanoctl.k8s_token("kubectl") is None
    monkeypatch.setattr(nanoctl, "run", lambda cmd, **kw: 1)
    monkeypatch.setattr(nanoctl, "load_dotenv", lambda p: {})
    monkeypatch.setattr(nanoctl.subprocess, "run",
                        lambda cmd, **kw: calls.append((cmd, kw["input"])) or argparse.Namespace(returncode=0))
    token = nanoctl.k8s_token("kubectl")
    assert len(token) > 20 and token in calls[0][1] and token not in " ".join(calls[0][0])
