"""nanoctl: one entry point to set up, run and use Nano.

    nanoctl setup                         create .venv, install packages, build the runtime, seed .env
    nanoctl up [all|model|tools] [-d]     start (foreground, or detached with -d)
    nanoctl down [all|model|tools]        stop
    nanoctl status                        what is running, health, deployed tools
    nanoctl logs [component] [-f]         show logs
    nanoctl chat ["message"]              chat with Nano through the HTTP API (REPL without a message)
    nanoctl check                         validate configuration
    nanoctl browser login [url]           open the agent's browser profile in a window to sign in to sites
    nanoctl space path|size|reset         where Nano installs software for itself; reset deletes all of it
    nanoctl ssh add|list|check|trust|remove
                                          the servers Nano may look at and, after your yes, run commands on
    nanoctl server setup|info             dedicated server: listen on the LAN with a token
    nanoctl server install|uninstall      copy Nano to an admin-owned directory and start it at boot from there,
                                          as a user of its own (systemd / Windows Task Scheduler)
    nanoctl server start|stop|status      control the installed service

Component groups:

    model   the harnessed model: nano-runtime (scheduler, routing, event store)
            + nano-api (LLM planner, chat, HTTP/SSE API)
    tools   the tool daemons: filesystem, web-search, document, codegen, memory, network, printing, browser,
            shell, agents, schedule, servers (+ pronsole with --with-pronsole)
    all     both (default)

Targets (``--target``, default ``local``):

    local   child processes on this machine, supervised and restarted on crash
    docker  docker compose (deploy/docker/compose.yaml)
    k8s     kubectl + kustomize (deploy/kubernetes/base)

Everything runs headless. ``up -d`` returns once the stack is healthy and
leaves it running in the background; ``down`` stops it.

Endpoints: nano-api http://127.0.0.1:8080 (web console at /, docs at /docs), runtime gRPC 127.0.0.1:50050.
Use ``NANO_API_URL`` / ``NANO_API_TOKEN`` to point ``status`` and ``chat`` elsewhere.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _install_info() -> dict:
    """Set when this is the admin-owned copy made by ``server install`` (see protected_install.py)."""
    try:
        return json.loads((ROOT / "install.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


INSTALLED = _install_info()
DATA = Path(INSTALLED["data"]) if INSTALLED else ROOT  # what must stay writable
STATE = DATA / ".nano-state"
SERVERS = STATE / "ssh"   # which servers, their host keys, Nano's key; commands cannot reach it
SPACE = DATA / ".nano-space"
WORKSPACE = DATA / "workspace"
RUN = STATE / "run"
LOGS = STATE / "logs"
IS_WIN = os.name == "nt"
EXE = ".exe" if IS_WIN else ""
COMPOSE = ROOT / "deploy" / "docker" / "compose.yaml"
KUSTOMIZE = ROOT / "deploy" / "kubernetes" / "base"
VERSION = "0.2.0"

PYTHONPATH = [
    "proto/python",
    "orchestrator/src",
    "daemons/sdk/src",
    "daemons/filesystem/src",
    "daemons/web-search/src",
    "daemons/document/src",
    "daemons/codegen/src",
    "daemons/memory/src",
    "daemons/network/src",
    "daemons/printing/src",
    "daemons/browser/src",
    "daemons/shell/src",
    "daemons/agents/src",
    "daemons/schedule/src",
    "daemons/servers/src",
    "daemons/pronsole/src",
]

EDITABLE_PACKAGES = [
    "proto/python",
    "daemons/sdk",
    "orchestrator[api]",
    "daemons/filesystem[sftp]",
    "daemons/web-search",
    "daemons/document",
    "daemons/codegen",
    "daemons/pronsole",
    "daemons/memory",
    "daemons/network",
    "daemons/printing",
    "daemons/browser",
    "daemons/shell",
    "daemons/agents",
    "daemons/schedule",
    "daemons/servers",
]

# name, module, port. Ports match config/runtime.local.toml and compose.
TOOLS = [
    ("filesystem", "nano_fs", 50060),
    ("web-search", "nano_websearch", 50061),
    ("document", "nano_document", 50062),
    ("codegen", "nano_codegen", 50063),
    ("memory", "nano_memory", 50064),
    ("network", "nano_network", 50065),
    ("printing", "nano_printing", 50066),
    ("browser", "nano_browser", 50067),
    ("shell", "nano_shell", 50068),
    ("agents", "nano_agents", 50069),
    ("schedule", "nano_schedule", 50071),
    ("servers", "nano_servers", 50072),
]
PRONSOLE = ("pronsole", "nano_pronsole", 50070)
RUNTIME_PORT = 50050
API_ADDR_DEFAULT = "127.0.0.1:8080"
GROUPS = ("all", "model", "tools")
LOOPBACK = ("127.0.0.1", "localhost", "::1", "[::1]")
SERVICE_NAME = "nano"            # systemd unit nano.service
TASK_NAME = "Nano"               # Windows scheduled task
FIREWALL_RULE = "Nano API"
SERVICE_INFO = STATE / "service.json"
LOG_MAX_BYTES = int(float(os.environ.get("NANO_LOG_MAX_MB", "20")) * 1024 * 1024)
LOG_KEEP = 3
LOGINS = "browser-login.json"     # handed to an installed Nano by `browser login`


# -- small utilities ------------------------------------------------------------


_TEE: RotatingLog | None = None  # supervisor log in service mode


def say(msg: str = "") -> None:
    print(msg, flush=True)
    if _TEE is not None:
        _TEE.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n".encode())


def die(msg: str, code: int = 1) -> None:
    print(f"nanoctl: {msg}", file=sys.stderr, flush=True)
    if _TEE is not None:
        _TEE.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} error: {msg}\n".encode())
    raise SystemExit(code)


class RotatingLog:
    """An append-only log file that rotates at ``max_bytes`` (``name.log.1`` … ``.N``).

    The supervisor owns the file and children write to it through a pipe, so
    rotation also works on Windows, where an open file cannot be renamed.
    """

    def __init__(self, path: Path, max_bytes: int = LOG_MAX_BYTES, keep: int = LOG_KEEP) -> None:
        self.path, self.max_bytes, self.keep = path, max_bytes, keep
        self.lock = threading.Lock()
        self._open()

    def _open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = self.path.open("ab")
        self.size = self.fh.tell()

    def _rotate(self) -> None:
        self.fh.close()
        try:
            for i in range(self.keep - 1, 0, -1):
                src = self.path.with_name(f"{self.path.name}.{i}")
                if src.exists():
                    os.replace(src, self.path.with_name(f"{self.path.name}.{i + 1}"))
            os.replace(self.path, self.path.with_name(f"{self.path.name}.1"))
        except OSError:  # a reader holds it open (Windows): truncate instead
            self.path.open("wb").close()
        self._open()

    def write(self, data: bytes) -> None:
        with self.lock:
            if self.size and self.size + len(data) > self.max_bytes:
                self._rotate()
            self.fh.write(data)
            self.fh.flush()
            self.size += len(data)

    def close(self) -> None:
        with self.lock:
            self.fh.close()


class ChildReaper:
    """Makes children die with the supervisor, even if it is killed outright.

    Windows: a job object with KILL_ON_JOB_CLOSE (the handle closes when the
    supervisor exits, however it exits). Linux: PR_SET_PDEATHSIG. Elsewhere,
    best effort (graceful stop only).
    """

    def __init__(self) -> None:
        self.job = None
        if IS_WIN:
            try:
                self.job = self._create_job()
            except OSError:
                self.job = None

    @staticmethod
    def _create_job():
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        k32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)

        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", ctypes.c_ulonglong * 6),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        job = k32.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        info = Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):  # Extended info
            raise ctypes.WinError(ctypes.get_last_error())
        return (k32, job)

    def preexec(self):
        if not sys.platform.startswith("linux"):
            return None

        def set_pdeathsig() -> None:
            import ctypes

            ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG

        return set_pdeathsig

    def adopt(self, popen: subprocess.Popen) -> None:
        if self.job is not None:
            k32, job = self.job
            k32.AssignProcessToJobObject(job, int(popen._handle))  # noqa: SLF001


def load_dotenv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key] = value
    return out


# The installed copy takes nothing else from the user's environment: any program can change
# that without elevation (HKCU\Environment, ~/.profile), and variables can load code.
_SAFE_ENV = {"SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "PROGRAMFILES", "PROGRAMFILES(X86)",
             "PROGRAMDATA", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP",
             "USERNAME", "USERDOMAIN", "COMPUTERNAME", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
             "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TZ"}


def base_env() -> dict[str, str]:
    env = dict(os.environ)
    if INSTALLED:
        env = {k: v for k, v in env.items() if k.upper() in _SAFE_ENV}
        env["PATH"] = (os.path.join(env.get("SYSTEMROOT", r"C:\Windows"), "System32") if IS_WIN
                       else "/usr/local/bin:/usr/bin:/bin")
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(ROOT / "browsers")
    for k, v in load_dotenv(ROOT / ".env").items():
        env.setdefault(k, v)
    return env


def local_secret(name: str) -> str:
    """A random secret kept in the state directory, which sandboxed commands cannot read."""
    path = RUN / name
    try:
        return path.read_text(encoding="ascii").strip()
    except OSError:
        pass
    RUN.mkdir(parents=True, exist_ok=True)
    value = secrets.token_urlsafe(24)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as f:
        f.write(value)
    return value


def shell_enabled(env: dict[str, str]) -> bool:
    return env.get("NANO_SHELL", "on").strip().lower() not in ("off", "0", "false", "no")


def local_env() -> dict[str, str]:
    """``base_env`` plus the secrets that keep the commands Nano runs away from Nano's own ports."""
    env = base_env()
    if not env.get("NANO_INTERNAL_TOKEN"):
        env["NANO_INTERNAL_TOKEN"] = local_secret("internal.token")
    if not env.get("NANO_API_TOKEN") and shell_enabled(env) and env.get("NANO_API_ALLOW_INSECURE") != "1":
        env["NANO_API_TOKEN"] = local_secret("api.token")
    return env


def rel(path: Path) -> Path:
    return path.relative_to(DATA) if path.is_relative_to(DATA) else path


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if IS_WIN:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def run(cmd: list[str], **kw) -> int:
    say("$ " + " ".join(cmd))
    return subprocess.run(cmd, cwd=ROOT, **kw).returncode


def need(tool: str) -> str:
    path = shutil.which(tool)
    if not path:
        die(f"{tool} is not installed or not on PATH")
    return path


def api_url(env: dict[str, str]) -> str:
    url = env.get("NANO_API_URL")
    if url:
        return url.rstrip("/")
    return "http://" + env.get("NANO_API_ADDR", API_ADDR_DEFAULT).replace("0.0.0.0", "127.0.0.1")


def http_json(url: str, token: str | None, body: dict | None = None, timeout: float = 5):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"null")


# -- setup ------------------------------------------------------------------------


def venv_python() -> Path:
    return ROOT / ".venv" / ("Scripts/python.exe" if IS_WIN else "bin/python")


def cmd_setup(args: argparse.Namespace) -> int:
    if sys.version_info < (3, 12):  # noqa: UP036 - the script may run before .venv exists
        die(f"Python 3.12+ is required (this is {sys.version.split()[0]})")
    py = venv_python()
    if not py.exists():
        say("creating .venv ...")
        if run([sys.executable, "-m", "venv", str(ROOT / ".venv")]):
            die("could not create .venv")
    pip = [str(py), "-m", "pip", "install", "-q"]
    run([*pip, "--upgrade", "pip"])
    editable: list[str] = []
    for pkg in EDITABLE_PACKAGES:
        editable += ["-e", pkg]
    if run([*pip, *editable, "pytest", "pytest-asyncio", "pyyaml", "ruff"]):
        die("pip install failed")
    if not args.no_browser and run([str(py), "-m", "playwright", "install", "chromium"]):
        say("warning: Chromium download failed; the browser tool reports itself unavailable until "
            "`.venv/bin/python -m playwright install chromium` succeeds")
    if not args.no_rust:
        cargo = need("cargo")
        if run([cargo, "build", "--release", "-p", "nano-runtime", "--bin", "nano-runtime"]):
            die("cargo build failed")
    env_file, example = ROOT / ".env", ROOT / ".env.example"
    if not env_file.exists() and example.exists():
        shutil.copyfile(example, env_file)
        say("created .env from .env.example: set NANO_LLM_* (and NANO_API_TOKEN) before `nanoctl up`")
    say("\nsetup complete. Next: nanoctl check && nanoctl up -d")
    return 0


# -- local supervisor -------------------------------------------------------------


@dataclass
class Child:
    name: str
    argv: list[str]
    env: dict[str, str]
    port: int
    popen: subprocess.Popen | None = None
    started_at: float = 0.0
    backoff: float = field(default=0.5)
    reaper: ChildReaper | None = None
    sink: RotatingLog | None = None

    @property
    def log(self) -> Path:
        return LOGS / f"{self.name}.log"

    def start(self) -> None:
        if self.sink is None:
            self.sink = RotatingLog(self.log)
        reaper = self.reaper or ChildReaper()
        self.popen = subprocess.Popen(
            self.argv, env=self.env, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, preexec_fn=reaper.preexec(),
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if IS_WIN else 0,
        )
        reaper.adopt(self.popen)
        threading.Thread(target=self._pump, args=(self.popen,), name=f"log-{self.name}", daemon=True).start()
        self.started_at = time.monotonic()
        say(f"  started {self.name:<11} pid={self.popen.pid:<6} log={rel(self.log)}")

    def _pump(self, popen: subprocess.Popen) -> None:
        for chunk in iter(lambda: popen.stdout.read1(65536), b""):
            self.sink.write(chunk)

    def alive(self) -> bool:
        return self.popen is not None and self.popen.poll() is None

    def stop(self, timeout: float = 10) -> None:
        if not self.alive():
            return
        try:
            if IS_WIN:
                self.popen.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                self.popen.terminate()
            self.popen.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            self.popen.kill()
            self.popen.wait(timeout=5)


def runtime_binary(release: bool = True) -> Path:
    for profile in (["release", "debug"] if release else ["debug", "release"]):
        path = ROOT / "target" / profile / f"nano-runtime{EXE}"
        if path.exists():
            return path
    cargo = need("cargo")
    cmd = [cargo, "build", "-p", "nano-runtime", "--bin", "nano-runtime"] + (["--release"] if release else [])
    if run(cmd):
        die("cargo build failed")
    return runtime_binary(release)


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{k} = {_toml_value(x)}" for k, x in v.items()) + " }"
    return json.dumps(str(v))


def runtime_config(args: argparse.Namespace) -> Path:
    """The runtime config for this run: services not started here are left out.

    Without ``--with-pronsole`` the pronsole adapter is not registered, so the
    runtime does not wait on a daemon that will never answer.
    """

    if INSTALLED:  # generated at install time: a file in the state directory could be edited by anyone
        return ROOT / "config" / "runtime.service.toml"
    source = ROOT / args.config
    out = STATE / "runtime.generated.toml"
    STATE.mkdir(parents=True, exist_ok=True)
    out.write_text(render_runtime_config(source, getattr(args, "with_pronsole", False)), encoding="utf-8")
    return out


def render_runtime_config(source: Path, with_pronsole: bool, data: Path = DATA) -> str:
    import tomllib

    cfg = tomllib.loads(source.read_text(encoding="utf-8"))
    services = cfg.get("services", {})
    if not with_pronsole:
        services.pop("pronsole", None)
    cfg.setdefault("runtime", {})["state_dir"] = str(data / cfg["runtime"].get("state_dir", ".nano-state/runtime"))
    lines = [f"# generated by nanoctl from {source.name}", "[runtime]"]
    lines += [f"{k} = {_toml_value(v)}" for k, v in cfg.get("runtime", {}).items()]
    for name, svc in services.items():
        lines += ["", f"[services.{name}]"] + [f"{k} = {_toml_value(v)}" for k, v in svc.items()]
    return "\n".join(lines) + "\n"


def python_for_children() -> str:
    if INSTALLED:
        return sys.executable
    py = venv_python()
    return str(py) if py.exists() else sys.executable


def build_children(group: str, args: argparse.Namespace) -> list[Child]:
    env = local_env()
    env["PYTHONUNBUFFERED"] = "1"
    python = [python_for_children()]
    if INSTALLED:
        python += ["-I", "-u"]  # packages are installed; ignore PYTHON* and per-user site-packages
    else:
        env["PYTHONPATH"] = os.pathsep.join(str(ROOT / p) for p in PYTHONPATH)
    children: list[Child] = []

    if group in ("all", "tools"):
        WORKSPACE.mkdir(exist_ok=True)
        env.setdefault("NANO_SPACE", str(SPACE))
        env.setdefault("NANO_FS_ROOTS", f"workspace={WORKSPACE};space={env['NANO_SPACE']}")
        env.setdefault("NANO_BROWSER_DOWNLOADS", str(WORKSPACE / "downloads"))  # visible to filesystem
        if INSTALLED.get("account"):
            env.setdefault("NANO_BROWSER_LOGINS", str(DATA / "inbox" / LOGINS))
        tools = TOOLS + ([PRONSOLE] if args.with_pronsole else [])
        for name, module, port in tools:
            e = dict(env)
            e.update(
                NANO_DAEMON_ADDR=f"127.0.0.1:{port}",
                NANO_DAEMON_STATE_DIR=str(STATE / "daemons" / name),
                NANO_INSTANCE=f"{name}-0",
            )
            if args.register:
                # Tools on another machine than the model: announce to that runtime.
                e["NANO_RUNTIME_ADDR"] = args.register
                e["NANO_DAEMON_ADDR"] = f"0.0.0.0:{port}"
                if args.advertise_host:
                    e["NANO_ADVERTISE_ADDR"] = f"http://{args.advertise_host}:{port}"
            else:
                e.pop("NANO_RUNTIME_ADDR", None)  # registered statically by the runtime config
            if name == "shell":
                e = shell_env(e)
            elif name == "agents":
                e.setdefault("NANO_AGENTS_RUNTIME_ADDR", args.register or f"127.0.0.1:{RUNTIME_PORT}")
            elif name == "servers":
                e.setdefault("NANO_SERVERS_DIR", str(SERVERS))
            elif name == "schedule":
                e.setdefault("NANO_SCHEDULE_RUNTIME_ADDR", args.register or f"127.0.0.1:{RUNTIME_PORT}")
            children.append(Child(name, [*python, "-m", module], e, port))

    if group in ("all", "model"):
        e = dict(env)
        e["NANO_RUNTIME_CONFIG"] = str(runtime_config(args))
        e.setdefault("RUST_LOG", "info")
        children.append(Child("runtime", [str(runtime_binary(not args.debug))], e, RUNTIME_PORT))
        e = dict(env)
        e["NANO_RUNTIME_ADDR"] = f"127.0.0.1:{RUNTIME_PORT}"
        e["NANO_API_ADDR"] = args.api_addr or env.get("NANO_API_ADDR", API_ADDR_DEFAULT)
        api_port = int(e["NANO_API_ADDR"].rpartition(":")[2])
        children.append(Child("api", [*python, "-m", "nano_orchestrator.api"], e, api_port))
    return children


def shell_env(env: dict[str, str]) -> dict[str, str]:
    """The shell daemon gets what it needs to confine commands, and no credentials of other components."""
    out = {k: v for k, v in env.items()
           if not k.startswith("NANO_") or k.startswith(("NANO_SHELL", "NANO_DAEMON_", "NANO_INTERNAL_"))
           or k in ("NANO_SPACE", "NANO_INSTANCE", "NANO_LOG_LEVEL", "NANO_RUNTIME_ADDR", "NANO_ADVERTISE_ADDR")}
    private = [ROOT / ".env", DATA / ".env", STATE]
    out.setdefault("NANO_SHELL_WORKSPACE", str(WORKSPACE))
    out["NANO_SHELL_PRIVATE"] = os.pathsep.join(dict.fromkeys(str(p) for p in private))
    out["NANO_SHELL_HARNESS"] = os.pathsep.join(dict.fromkeys((str(ROOT), str(DATA))))
    out["NANO_SHELL_HOST_ENV"] = json.dumps(dict(os.environ))
    return out


def supervise(group: str, args: argparse.Namespace) -> int:
    """Run a component group in the foreground until stopped."""
    RUN.mkdir(parents=True, exist_ok=True)
    stop_file = RUN / f"{group}.stop"
    stop_file.unlink(missing_ok=True)
    (RUN / f"{group}.pid").write_text(str(os.getpid()))
    children = build_children(group, args)
    reaper = ChildReaper()
    for c in children:
        c.reaper = reaper
    busy = [c for c in children if port_open(c.port)]
    if busy:
        die("ports already in use: " + ", ".join(f"{c.name}:{c.port}" for c in busy)
            + " (is Nano already running? try `nanoctl status`)")

    stopping = False

    def on_signal(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, on_signal)

    say(f"nano [{group}] starting:")
    for c in children:
        c.start()
    try:
        while not stopping and not stop_file.exists():
            for c in children:
                if c.alive():
                    if time.monotonic() - c.started_at > 30:
                        c.backoff = 0.5
                    continue
                code = c.popen.returncode if c.popen else None
                say(f"  {c.name} exited (code {code}); restarting in {c.backoff:.1f}s")
                time.sleep(c.backoff)
                c.backoff = min(c.backoff * 2, 30)
                try:
                    c.start()
                except OSError as e:  # keep supervising the others; retry next round
                    say(f"  {c.name} failed to start: {e}")
            time.sleep(0.5)
    finally:
        say(f"nano [{group}] stopping ...")
        for c in reversed(children):  # api, runtime, then tools
            c.stop()
        for c in children:
            if c.sink is not None:
                c.sink.close()
        stop_file.unlink(missing_ok=True)
        (RUN / f"{group}.pid").unlink(missing_ok=True)
        say(f"nano [{group}] stopped")
    return 0


def running_groups() -> dict[str, int]:
    out = {}
    for g in GROUPS:
        pid_file = RUN / f"{g}.pid"
        if pid_file.exists():
            try:
                pid = int(pid_file.read_text().strip())
            except ValueError:
                continue
            if pid_alive(pid):
                out[g] = pid
            else:
                pid_file.unlink(missing_ok=True)
    return out


def own_user() -> dict | None:
    """The installed service, if it runs as a user of its own: its files are out of reach from here."""
    info = service_info()
    return info if info and info.get("account") and not INSTALLED else None


def as_installed(info: dict, *argv: str) -> int:
    """Run a nanoctl command from the installed copy, with access to its files."""
    prefix = Path(info["prefix"])
    cmd = [str(_protected().interpreter(prefix)), "-I", str(prefix / "tools" / "scripts" / "nanoctl.py"), *argv]
    if IS_WIN:
        if not _is_admin():
            die("the installed Nano has a user of its own, so this needs an elevated terminal")
    else:
        cmd = [need("sudo"), "-u", info["account"], *cmd]
    sys.stdout.flush()
    return subprocess.run(cmd, cwd=prefix).returncode


def wait_healthy(group: str, env: dict[str, str], timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    ports = []
    if group in ("all", "tools"):
        ports += [p for _, _, p in TOOLS]
    if group in ("all", "model"):
        ports.append(RUNTIME_PORT)
    while time.monotonic() < deadline:
        if all(port_open(p) for p in ports):
            if group == "tools":
                return True
            try:
                http_json(api_url(env) + "/readyz", None, timeout=2)
                return True
            except Exception:  # noqa: BLE001
                pass
        time.sleep(0.5)
    return False


def exposure_problem(env: dict[str, str], host: str) -> str | None:
    """Why serving the API on ``host`` would be unsafe, or None."""
    host = host.strip()
    if host in LOOPBACK or env.get("NANO_API_TOKEN") or env.get("NANO_API_ALLOW_INSECURE") == "1":
        return None
    return (f"nano-api would listen on {host or '0.0.0.0'} without NANO_API_TOKEN, so anyone on the "
            "network could drive your tools. Run `nanoctl server setup` to create a token "
            "(or set NANO_API_ALLOW_INSECURE=1 if you really mean it).")


def local_up(group: str, args: argparse.Namespace) -> int:
    if group in ("all", "model"):
        env = local_env()
        addr = args.api_addr or env.get("NANO_API_ADDR", API_ADDR_DEFAULT)
        problem = exposure_problem(env, addr.rpartition(":")[0])
        if problem:
            die(problem)
    if getattr(args, "service", False):
        return run_service(group, args)
    active = running_groups()
    overlap = [g for g in active if g == "all" or group == "all" or g == group]
    if overlap:
        die(f"already running: {', '.join(overlap)} (pid {active[overlap[0]]}); `nanoctl down` first")
    if not args.detach:
        return supervise(group, args)

    LOGS.mkdir(parents=True, exist_ok=True)
    out = (LOGS / f"nanoctl-{group}.log").open("ab")
    argv = [python_for_children(), str(Path(__file__).resolve()), "_supervise", group,
            "--config", args.config]
    for flag, on in (("--with-pronsole", args.with_pronsole), ("--debug", args.debug)):
        if on:
            argv.append(flag)
    if args.api_addr:
        argv += ["--api-addr", args.api_addr]
    if args.register:
        argv += ["--register", args.register]
    if args.advertise_host:
        argv += ["--advertise-host", args.advertise_host]
    if IS_WIN:
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        try:  # outlive a launcher that runs inside a job (e.g. a scheduled task)
            proc = subprocess.Popen(argv, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB)
        except OSError:
            proc = subprocess.Popen(argv, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, creationflags=flags)
    else:
        proc = subprocess.Popen(argv, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True)
    say(f"nano [{group}] starting in the background (pid {proc.pid}) ...")
    env = local_env()
    if args.api_addr:
        env["NANO_API_ADDR"] = args.api_addr
    if not wait_healthy(group, env, args.wait):
        if proc.poll() is not None:
            die(f"failed to start; see {rel(LOGS / f'nanoctl-{group}.log')}")
        say(f"warning: not healthy after {args.wait:.0f}s; check `nanoctl logs`")
        return 1
    say(f"nano [{group}] is up.")
    print_endpoints(group, env)
    return 0


def local_down(group: str, timeout: float = 30) -> int:
    active = running_groups()
    targets = list(active) if group == "all" else [g for g in active if g == group]
    if group != "all" and "all" in active and group not in active:
        die("the stack was started as `all`; stop it with `nanoctl down`")
    if not targets:
        say("nothing is running")
        return 0
    for g in targets:
        with contextlib.suppress(FileExistsError), (RUN / f"{g}.stop").open("x"):
            pass
    deadline = time.monotonic() + timeout
    for g in targets:
        while pid_alive(active[g]) and time.monotonic() < deadline:
            time.sleep(0.3)
        if pid_alive(active[g]):
            say(f"{g}: did not stop in {timeout:.0f}s")
            return 1
        say(f"nano [{g}] stopped")
    return 0


def print_endpoints(group: str, env: dict[str, str]) -> None:
    if group in ("all", "model"):
        say(f"  API      {api_url(env)}   (interactive docs: {api_url(env)}/docs)")
        if env.get("NANO_API_TOKEN"):
            say(f"  sign in  {api_url(env)}/#token={env['NANO_API_TOKEN']}   (keep this link private)")
        say(f"  runtime  127.0.0.1:{RUNTIME_PORT} (gRPC)")
        say("  try:     nanoctl chat \"what tools do you have?\"")
    if group in ("all", "tools"):
        say("  tools    " + ", ".join(f"{n}:{p}" for n, _, p in TOOLS))


# -- docker / k8s -------------------------------------------------------------------


def compose_services(group: str, with_pronsole: bool) -> list[str]:
    model, tools = ["runtime", "api"], [n for n, _, _ in TOOLS] + (["pronsole"] if with_pronsole else [])
    return {"all": model + tools, "model": model, "tools": tools}[group]


def compose_env() -> None:
    """compose.yaml requires the internal token; every compose command interpolates it."""
    os.environ.setdefault("NANO_INTERNAL_TOKEN", base_env().get("NANO_INTERNAL_TOKEN") or local_secret("internal.token"))


def docker_up(group: str, args: argparse.Namespace) -> int:
    docker = need("docker")
    compose_env()
    if group != "tools":
        env = base_env()
        problem = exposure_problem(env, env.get("NANO_API_BIND", "127.0.0.1"))
        if problem:
            die(problem.replace("NANO_API_ALLOW_INSECURE=1", "NANO_API_ALLOW_INSECURE=1 and NANO_API_BIND"))
    cmd = [docker, "compose", "-f", str(COMPOSE)]
    if args.with_pronsole:
        cmd += ["--profile", "printer"]
    cmd += ["up", "--build"] + (["-d"] if args.detach else []) + compose_services(group, args.with_pronsole)
    code = run(cmd)
    if code == 0 and args.detach:
        env = base_env()
        if group != "tools" and not wait_healthy("model", env, args.wait):
            say("warning: API not healthy yet; check `nanoctl logs --target docker`")
        print_endpoints(group, env)
    return code


def docker_down(group: str, args: argparse.Namespace) -> int:
    docker = need("docker")
    compose_env()
    base = [docker, "compose", "-f", str(COMPOSE), "--profile", "printer"]
    if group == "all":
        return run([*base, "down"])
    return run([*base, "stop", *compose_services(group, True)])


def k8s_token(kubectl: str) -> str | None:
    """Create the API token secret the manifests need, unless the cluster has one. Returns a new token."""
    if run([kubectl, "-n", "nano", "get", "secret", "nano-api"], stdout=subprocess.DEVNULL,
           stderr=subprocess.DEVNULL) == 0:
        return None
    token = load_dotenv(ROOT / ".env").get("NANO_API_TOKEN") or secrets.token_urlsafe(24)
    objects = [{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "nano"}},
               {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "nano-api", "namespace": "nano"},
                "stringData": {"token": token}}]
    # Through stdin: arguments are visible to every process.
    done = subprocess.run([kubectl, "apply", "-f", "-"], text=True,
                          input=json.dumps({"apiVersion": "v1", "kind": "List", "items": objects}))
    if done.returncode:
        die("could not create the secret nano-api with the API token")
    return token


def k8s_up(group: str, args: argparse.Namespace) -> int:
    kubectl = need("kubectl")
    if group != "all":
        die("on Kubernetes the stack is applied as a whole; use `nanoctl up --target k8s`")
    if not args.no_build:
        docker = need("docker")
        for name in ("runtime", "daemons", "api", "browser", "shell"):
            if run([docker, "build", "-f", f"deploy/docker/{name}.Dockerfile", "-t", f"nano/{name}:{VERSION}", "."]):
                die(f"docker build nano/{name} failed")
        say("images built; make sure the cluster can pull them (push, or kind/minikube image load)")
    token = k8s_token(kubectl)
    code = run([kubectl, "apply", "-k", str(KUSTOMIZE)])
    if code == 0 and args.detach is not False:
        run([kubectl, "-n", "nano", "rollout", "status", "statefulset/nano-runtime", "--timeout=180s"])
        run([kubectl, "-n", "nano", "rollout", "status", "deploy/nano-api", "--timeout=180s"])
        say("reach the API with:  kubectl -n nano port-forward svc/nano-api 8080:8080")
        if token:
            say(f"access token:         {token}")
        else:
            say("access token:         kubectl -n nano get secret nano-api -o jsonpath='{.data.token}' | base64 -d")
    return code


def k8s_down(group: str, args: argparse.Namespace) -> int:
    kubectl = need("kubectl")
    say("note: PersistentVolumeClaims (event store, journals) are kept; delete them with "
        "`kubectl -n nano delete pvc --all` if you want a clean slate")
    return run([kubectl, "delete", "-k", str(KUSTOMIZE), "--ignore-not-found"])


# -- commands -----------------------------------------------------------------------


def cmd_up(args: argparse.Namespace) -> int:
    if args.target == "local":
        return local_up(args.group, args)
    if args.target == "docker":
        return docker_up(args.group, args)
    return k8s_up(args.group, args)


def cmd_down(args: argparse.Namespace) -> int:
    if args.target == "local":
        if own_user() and not running_groups():
            say("Nano runs as an installed service")
            return cmd_server_stop(args)
        return local_down(args.group)
    if args.target == "docker":
        return docker_down(args.group, args)
    return k8s_down(args.group, args)


def cmd_status(args: argparse.Namespace) -> int:
    env = local_env()
    if args.target == "docker":
        compose_env()
        return run([need("docker"), "compose", "-f", str(COMPOSE), "--profile", "printer", "ps"])
    if args.target == "k8s":
        return run([need("kubectl"), "-n", "nano", "get", "pods,svc,pvc", "-o", "wide"])

    active = running_groups()
    say("supervisors: " + (", ".join(f"{g} (pid {p})" for g, p in active.items()) or "none (local)"))
    info = service_info()
    if info:
        account = f", runs as {info['account']}" if info.get("account") else ""
        say(f"service:    installed ({info['manager']}, starts at {info['at']}{account})")
    rows = [(n, p) for n, _, p in TOOLS + [PRONSOLE]] + [("runtime", RUNTIME_PORT)]
    for name, port in rows:
        say(f"  {name:<11} :{port:<6} {'up' if port_open(port) else 'down'}")
    url = api_url(env)
    token = env.get("NANO_API_TOKEN") or None
    try:
        http_json(url + "/readyz", None, timeout=3)
        say(f"  {'api':<11} {url}  ready")
    except urllib.error.HTTPError as e:
        say(f"  {'api':<11} {url}  not ready ({e.code}: runtime unreachable)")
        return 1
    except Exception:  # noqa: BLE001
        say(f"  {'api':<11} {url}  down")
        return 1
    try:
        services = http_json(url + "/v1/services", token)["services"]
    except urllib.error.HTTPError as e:
        say(f"  /v1/services: HTTP {e.code} (set NANO_API_TOKEN?)")
        return 1
    say("tools registered with the runtime:")
    for s in services:
        ops = ", ".join(op["name"] for op in s["operations"]) or "(not reachable)"
        say(f"  {s['service']:<11} {ops}")
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    if args.target == "docker":
        compose_env()
        cmd = [need("docker"), "compose", "-f", str(COMPOSE), "logs", "--tail", str(args.lines)]
        return run(cmd + (["-f"] if args.follow else []) + ([args.component] if args.component else []))
    if args.target == "k8s":
        name = args.component or "api"
        kind = "deploy" if name == "api" else "statefulset"
        cmd = [need("kubectl"), "-n", "nano", "logs", f"{kind}/nano-{name}", "--tail", str(args.lines)]
        return run(cmd + (["-f"] if args.follow else []))

    if (info := own_user()) and not running_groups():
        return as_installed(info, "logs", *([args.component] if args.component else []), "-n", str(args.lines),
                            *(["-f"] if args.follow else []))
    files = sorted(LOGS.glob("*.log")) if LOGS.exists() else []
    if args.component:
        files = [f for f in files if f.stem == args.component]
        if not files:
            die(f"no log for {args.component!r}; available: {', '.join(f.stem for f in sorted(LOGS.glob('*.log')))}")
    if not files:
        say("no logs yet")
        return 0
    for f in files:
        lines = f.read_text(encoding="utf-8", errors="replace").splitlines()[-args.lines:]
        say(f"==> {rel(f)} <==")
        for line in lines:
            say(line)
    if args.follow:
        positions = {f: f.stat().st_size for f in files}
        try:
            while True:
                for f in files:
                    size = f.stat().st_size
                    if size < positions[f]:  # rotated
                        positions[f] = 0
                    if size > positions[f]:
                        with f.open("rb") as fh:
                            fh.seek(positions[f])
                            chunk = fh.read().decode("utf-8", errors="replace")
                        positions[f] = size
                        for line in chunk.splitlines():
                            say(f"[{f.stem}] {line}" if len(files) > 1 else line)
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
    return 0


def _chat_turn(url: str, token: str | None, history: list[dict[str, str]], show_tasks: bool) -> str | None:
    """Stream one turn from /v1/chat; print the reply as it arrives."""
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        url + "/v1/chat", data=json.dumps({"messages": history, "stream": True, "timeout_s": 3500}).encode(),
        headers=headers, method="POST",
    )
    reply: list[str] = []
    kind = None
    dim, reset = ("\033[2m", "\033[0m") if sys.stdout.isatty() else ("", "")
    try:
        with urllib.request.urlopen(req, timeout=3600) as r:
            for raw in r:
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if line.startswith("event: "):
                    kind = line[7:]
                    continue
                if not line.startswith("data: "):
                    continue
                data = json.loads(line[6:])
                if kind == "plan" and show_tasks:
                    steps = ", ".join(f"{t['service']}.{t['operation']}" for t in data["tasks"])
                    steps += "".join(f"\n  $ {t['arguments'].get('command', '')}" for t in data["tasks"]
                                     if t["service"] == "shell" and t["operation"] == "run")
                    print(f"{dim}[plan {data['plan_id'][:8]}: {steps}]{reset}", flush=True)
                elif kind == "task" and show_tasks and data.get("type") == "task_state":
                    st = data["task_state"]["state"]
                    if st in ("RUNNING", "SUCCEEDED", "FAILED", "SKIPPED", "CANCELLED"):
                        print(f"{dim}  {data['task_id']}: {st.lower()}{reset}", flush=True)
                elif kind == "delta":
                    if not reply:
                        print("nano> ", end="", flush=True)
                    reply.append(data["content"])
                    print(data["content"], end="", flush=True)
                elif kind == "error" and show_tasks:
                    print(f"{dim}[{data.get('code')}: {data.get('message', '')[:200]}]{reset}", flush=True)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        print(f"nanoctl: API error {e.code}: {detail}", file=sys.stderr)
        return None
    except urllib.error.URLError as e:
        print(f"nanoctl: cannot reach {url} ({e.reason}); is Nano running? (`nanoctl up -d`)", file=sys.stderr)
        return None
    print(flush=True)
    return "".join(reply)


def cmd_chat(args: argparse.Namespace) -> int:
    env = local_env()
    url = (args.api or api_url(env)).rstrip("/")
    token = args.token or env.get("NANO_API_TOKEN") or None
    history: list[dict[str, str]] = []
    if args.message:
        history.append({"role": "user", "content": " ".join(args.message)})
        return 0 if _chat_turn(url, token, history, not args.quiet) is not None else 1
    say(f"chatting with {url} (Ctrl-D, Ctrl-C or /exit to quit, /reset to clear history)")
    while True:
        try:
            text = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            say()
            return 0
        if not text:
            continue
        if text in ("/exit", "/quit"):
            return 0
        if text == "/reset":
            history.clear()
            say("(history cleared)")
            continue
        history.append({"role": "user", "content": text})
        reply = _chat_turn(url, token, history, not args.quiet)
        if reply is None:
            history.pop()
        else:
            history.append({"role": "assistant", "content": reply})


MIN_CONTEXT = 16384


def ollama_context(env: dict[str, str]) -> int | None:
    """Context length of the planner's model if a local Ollama has it loaded."""
    base = env.get("NANO_LLM_BASE_URL", "")
    if "11434" not in base:
        return None
    try:
        loaded = http_json(base.split("/v1")[0] + "/api/ps", None, timeout=2)["models"]
    except Exception:  # noqa: BLE001 - not running, or not Ollama
        return None
    name = env.get("NANO_LLM_MODEL", "")
    return next((m.get("context_length") for m in loaded if m["name"].split(":")[0] == name.split(":")[0]), None)


def cmd_check(args: argparse.Namespace) -> int:
    env = base_env()
    ok = True
    say(f"python      {sys.version.split()[0]} ({'ok' if sys.version_info >= (3, 12) else 'need 3.12+'})")
    ok &= sys.version_info >= (3, 12)
    say(f".venv       {'present' if venv_python().exists() else 'missing (run `nanoctl setup`)'}")
    say(f".env        {'present' if (ROOT / '.env').exists() else 'missing (copy .env.example)'}")
    provider = env.get("NANO_LLM_PROVIDER", "openai-compatible")
    missing = [k for k in ("NANO_LLM_MODEL",) if provider == "openai-compatible" and not env.get(k)]
    say(f"planner     provider={provider}" + (f"; missing {', '.join(missing)}" if missing else "; configured"))
    ok &= not missing
    context = ollama_context(env)
    if context and context < MIN_CONTEXT:
        say(f"            WARNING: Ollama runs the model with a {context}-token context and silently cuts off longer "
            f"prompts. Restart it with OLLAMA_CONTEXT_LENGTH={MIN_CONTEXT}")
    generated = "nanoctl generates a token" if shell_enabled(env) else "no token (fine on loopback only)"
    say(f"api auth    {'token set' if env.get('NANO_API_TOKEN') else generated}")
    addr = env.get("NANO_API_ADDR", API_ADDR_DEFAULT)
    problem = exposure_problem(env, addr.rpartition(":")[0])
    say(f"api listen  {addr}" + (f"  PROBLEM: {problem}" if problem else ""))
    ok &= problem is None
    for tool in ("cargo", "docker", "kubectl"):
        say(f"{tool:<11} {'found' if shutil.which(tool) else 'not found'}")
    binary = next((p for p in (ROOT / "target" / d / f"nano-runtime{EXE}" for d in ("release", "debug"))
                   if p.exists()), None)
    if binary:
        e = dict(env, NANO_RUNTIME_CONFIG=str(ROOT / args.config))
        res = subprocess.run([str(binary), "--check-config"], env=e, cwd=ROOT, capture_output=True, text=True)
        say(f"runtime cfg {args.config}: {'ok' if res.returncode == 0 else 'INVALID'}")
        if res.returncode:
            say(res.stderr.strip()[-800:])
            ok = False
    else:
        say("runtime     not built yet (`nanoctl setup` or it builds on first `up`)")
    return 0 if ok else 1


# -- dedicated server ----------------------------------------------------------------


def run_service(group: str, args: argparse.Namespace) -> int:
    """Foreground supervisor for a service manager: also logs to nanoctl-<group>.log."""
    global _TEE
    _TEE = RotatingLog(LOGS / f"nanoctl-{group}.log")
    say(f"nano [{group}] service starting (nanoctl {VERSION})")
    try:
        return supervise(group, args)
    finally:
        _TEE.close()
        _TEE = None


def set_env_values(path: Path, values: dict[str, str]) -> None:
    """Set ``KEY=value`` lines in a dotenv file, keeping everything else.

    An existing assignment is replaced in place; otherwise a commented-out one
    (``# KEY=...``) is; otherwise the line is appended.
    """
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    pending = dict(values)
    for commented in (False, True):
        for i, line in enumerate(lines):
            m = re.match(r"\s*(#\s*)?(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
            if m and bool(m.group(1)) == commented and m.group(2) in pending:
                key = m.group(2)
                lines[i] = f"{key}={pending.pop(key)}"
    if pending:
        if lines and lines[-1].strip():
            lines.append("")
        lines += [f"{k}={v}" for k, v in pending.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def lan_addresses() -> list[str]:
    ips: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # no packet is sent; picks the outbound interface
            ips.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


def server_urls(env: dict[str, str]) -> list[str]:
    host, _, port = env.get("NANO_API_ADDR", API_ADDR_DEFAULT).rpartition(":")
    if host in LOOPBACK:
        return [f"http://127.0.0.1:{port}/"]
    if host not in ("0.0.0.0", "::", "[::]", ""):
        return [f"http://{host}:{port}/"]
    names = [*lan_addresses(), socket.gethostname()]
    return [f"http://{n}:{port}/" for n in names]


def cmd_server_setup(args: argparse.Namespace) -> int:
    env_file, example = ROOT / ".env", ROOT / ".env.example"
    if not env_file.exists() and example.exists():
        shutil.copyfile(example, env_file)
    current = load_dotenv(env_file)
    token = current.get("NANO_API_TOKEN") or ""
    if args.rotate_token or not token:
        token = secrets.token_urlsafe(24)
    set_env_values(env_file, {
        "NANO_API_ADDR": f"{args.host}:{args.port}",   # local target
        "NANO_API_BIND": args.host,                    # docker target (published port)
        "NANO_API_TOKEN": token,
    })
    say(f"updated .env: the API listens on {args.host}:{args.port} and requires a token")
    if (service_info() or {}).get("prefix"):
        say("the installed service has its own copy of .env: rerun `nanoctl server install` elevated to apply\n")
    else:
        say("restart Nano to apply (`nanoctl server start`, or `nanoctl down && nanoctl up -d`)\n")
    return cmd_server_info(args)


def cmd_server_info(_args: argparse.Namespace) -> int:
    env = local_env()
    urls = server_urls(env)
    token = env.get("NANO_API_TOKEN", "")
    say("Web console / API:")
    for u in urls:
        say(f"  {u}")
    if token:
        say(f"\nToken:  {token}")
        say(f"Link that signs a browser in (keep it private):\n  {urls[0]}#token={token}")
        say(f"\nAPI clients send:  Authorization: Bearer {token}")
        say(f"OpenAI-compatible: base_url={urls[0]}v1  api_key=<token>  model=nano")
    else:
        say("\nNo token set: the API is only safe on loopback. Run `nanoctl server setup`.")
    info = service_info()
    if info and info.get("prefix"):
        say(f"\nInstalled copy: {info['prefix']} (changing it needs elevation)")
        if info.get("account"):
            say(f"Runs as:        {info['account']}, a user of its own that cannot read your files")
            say(f"Workspace:      {Path(info['data']) / 'workspace'} (put files for Nano here)")
    say(f"\nService: {'installed (' + info['manager'] + ', starts at ' + info['at'] + ')' if info else 'not installed'}")
    return 0


def service_info() -> dict | None:
    try:
        return json.loads(SERVICE_INFO.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def service_argv(python: Path, args: argparse.Namespace, detached: bool, root: Path | None = None) -> list[str]:
    """``root``: the installed copy, run with ``-I`` so neither the environment nor the user's packages count."""
    argv = [str(python), *(["-I"] if root else []), str((root or ROOT) / "tools" / "scripts" / "nanoctl.py"),
            "up", "all"]
    argv += ["-d", "--wait", "300"] if detached else ["--service"]
    if args.with_pronsole:
        argv.append("--with-pronsole")
    if args.config != "config/runtime.local.toml":
        argv += ["--config", args.config]
    return argv


def systemd_unit(argv: list[str], user: str | None, at: str, root: Path | None = None, own_user: bool = False) -> str:
    """A systemd unit running the foreground supervisor. ``user`` None = a user unit."""
    def q(a: str) -> str:
        return '"' + a.replace("\\", "\\\\").replace('"', '\\"') + '"' if re.search(r"\s|\"", a) else a

    lines = [
        "# generated by nanoctl server install",
        "[Unit]",
        "Description=Nano agent server (runtime, API, tools)",
        "Wants=network-online.target",
        "After=network-online.target",
        "",
        "[Service]",
        "Type=simple",
    ]
    if user:
        lines.append(f"User={user}")
    if own_user:
        # New files in the workspace are writable for its group. Nothing in the home directories is
        # Nano's business. (ProtectKernel*/ProtectProc would break the sandbox for commands.)
        lines += ["UMask=0007", "ProtectHome=yes", "ProtectSystem=full", "PrivateTmp=yes"]
    lines += [
        f"WorkingDirectory={root or ROOT}",
        "Environment=PYTHONUNBUFFERED=1",
        "ExecStart=" + " ".join(q(a) for a in argv),
        # SIGTERM to the supervisor only: it stops the children in order; then SIGKILL leftovers.
        "KillMode=mixed",
        "TimeoutStopSec=60",
        "Restart=on-failure",
        "RestartSec=5",
        "",
        "[Install]",
        f"WantedBy={'multi-user.target' if user else 'default.target'}",
    ]
    return "\n".join(lines) + "\n"


# Only administrators may change the task of an installed copy; other users may read and start it.
TASK_SDDL = "O:BAG:BAD:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;GRGX;;;BU)"


def windows_task_xml(argv: list[str], user: str, at: str, root: Path | None = None, own_user: bool = False) -> str:
    """Task Scheduler definition. ``boot``: at startup, without anyone logged in
    (needs admin to install), as ``user`` with a stored password (``own_user``)
    or without one (S4U). ``logon``: when ``user`` logs in.

    ``root``: the installed copy."""
    from xml.sax.saxutils import escape

    command, arguments = argv[0], subprocess.list2cmdline(argv[1:])
    if at == "boot":
        trigger = "<BootTrigger><Enabled>true</Enabled><Delay>PT20S</Delay></BootTrigger>"
        logon_type = "Password" if own_user else "S4U"
    else:
        trigger = f"<LogonTrigger><Enabled>true</Enabled><UserId>{escape(user)}</UserId><Delay>PT10S</Delay></LogonTrigger>"
        logon_type = "InteractiveToken"
    descriptor = f"\n    <SecurityDescriptor>{TASK_SDDL}</SecurityDescriptor>" if root else ""
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Nano agent server (runtime, API, tools). Generated by nanoctl server install.</Description>
    <URI>\\{TASK_NAME}</URI>{descriptor}
  </RegistrationInfo>
  <Triggers>{trigger}</Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(user)}</UserId>
      <LogonType>{logon_type}</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(command)}</Command>
      <Arguments>{escape(arguments)}</Arguments>
      <WorkingDirectory>{escape(str(root or ROOT))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


UNPROTECTED_NOTE = ("note: with --at logon the harness runs from this checkout, which your own programs can change. "
                    "Commands Nano runs still cannot; for a copy that only an administrator can change, "
                    "use --at boot")


def _is_admin() -> bool:
    if IS_WIN:
        import ctypes

        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except OSError:
            return False
    return os.geteuid() == 0


def _windows_user() -> str:
    domain = os.environ.get("USERDOMAIN", "")
    user = os.environ.get("USERNAME", "")
    return f"{domain}\\{user}" if domain else user


def _preflight_service(args: argparse.Namespace) -> None:
    if not venv_python().exists():
        die("run `nanoctl setup` first (the service uses .venv)")
    env = local_env()
    problem = exposure_problem(env, env.get("NANO_API_ADDR", API_ADDR_DEFAULT).rpartition(":")[0])
    if problem:
        die(problem)
    runtime_binary(True)  # build now, not at first boot
    if not args.print and running_groups():
        say("stopping the running stack so the service can take over ...")
        local_down("all")


def _protected():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import protected_install

    return protected_install


def _account():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import service_account

    return service_account


def _service_user() -> str:
    import getpass

    return _windows_user() if IS_WIN else (os.environ.get("SUDO_USER") or getpass.getuser())


def _browsers(user: str) -> Path:
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        return Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"])
    if IS_WIN:
        return Path(os.environ["LOCALAPPDATA"]) / "ms-playwright"
    return Path(f"~{user}").expanduser() / ".cache" / "ms-playwright"


def install_copy(args: argparse.Namespace, prefix: Path, user: str, account: str | None, data: Path,
                 **info: str) -> None:
    """Put a self-contained copy of Nano in ``prefix`` that only an administrator can change.

    It will run as ``account`` (None: as ``user``) and keep what it writes in ``data``."""
    pi = _protected()
    if prefix.is_relative_to(Path(f"~{user.rpartition(chr(92))[2]}").expanduser()):
        die(f"{prefix} is inside a home directory, whose owner could swap the whole copy; choose another --prefix")
    if prefix.exists() and not (prefix / pi.MARKER).exists():
        die(f"{prefix} exists and is not a Nano install; not replacing it")
    new = prefix.with_name(prefix.name + ".new")
    if new.exists():
        shutil.rmtree(new)
    say(f"copying Nano to {prefix} (a few minutes) ...")
    token = local_env().get("NANO_API_TOKEN")
    pi.reserve(new)
    try:
        pi.build(ROOT, new, packages=PYTHONPATH, runtime=runtime_binary(True), browsers=_browsers(user),
                 runtime_toml=render_runtime_config(ROOT / args.config, args.with_pronsole, data),
                 info={"data": str(data), "account": account, **info})
        if account and token:  # the token this checkout and its browsers already use
            set_env_values(new / ".env", {"NANO_API_TOKEN": token})
        set_private = None
        if IS_WIN:
            sys.path.insert(0, str(ROOT / "daemons" / "shell" / "src"))
            from nano_shell.winlow import PRIVATE, set_label

            def set_private(path: str) -> None:
                set_label(path, PRIVATE)
        pi.lock(new, _account().qualified(account) if account else user, set_private)
        pi.replace(new, prefix)
    except (OSError, RuntimeError, subprocess.CalledProcessError, shutil.Error) as e:
        shutil.rmtree(new, ignore_errors=True)
        die(f"could not install to {prefix}: {e}")


def set_up_account(account: str, data: Path, user: str) -> None:
    """Nano's own user and its data directory, filled from this checkout the first time."""
    acc = _account()
    try:
        acc.ensure(account, data, user)
        if acc.prepare(data, account, user):
            say(f"Nano has a user of its own, {account!r}, with its files in {data}")
            copied = acc.bring_over(ROOT, data, account)
            if copied:
                say(f"copied from this checkout: {', '.join(copied)} (the originals stay)")
    except (acc.AccountError, OSError) as e:
        die(f"could not set up the user {account!r}: {e}")
    env = load_dotenv(ROOT / ".env")
    for key in ("NANO_FS_ROOTS", "NANO_SPACE", "NANO_SHELL_WORKSPACE", "NANO_BROWSER_PROFILE",
                "NANO_BROWSER_DOWNLOADS"):
        if env.get(key):
            say(f"note: .env sets {key}={env[key]}; {account!r} needs permission for that path")


def _install_target(args: argparse.Namespace, user: str) -> tuple[Path | None, str | None, Path]:
    """(prefix, account, data): where the installed copy goes, whom it runs as, where it writes."""
    if args.at == "logon":
        return None, None, ROOT
    prefix = (args.prefix or _protected().default_prefix()).absolute()
    if args.as_me:
        return prefix, None, ROOT
    if user.rpartition("\\")[2].lower() == args.user.lower():
        die(f"{user} is you; pick another --user, or --as-me to run Nano as yourself")
    return prefix, args.user, (args.data or _account().default_data()).absolute()


def cmd_server_install(args: argparse.Namespace) -> int:
    if INSTALLED:
        die(f"run this from the checkout: {INSTALLED.get('source', DATA)}")
    env = local_env()
    port = int(env.get("NANO_API_ADDR", API_ADDR_DEFAULT).rpartition(":")[2])
    exposed = env.get("NANO_API_ADDR", API_ADDR_DEFAULT).rpartition(":")[0] not in LOOPBACK
    if IS_WIN:
        return _install_windows(args, port, exposed)
    if sys.platform.startswith("linux"):
        return _install_systemd(args, port, exposed)
    die("automatic install supports Linux (systemd) and Windows; elsewhere run `nanoctl up -d` at boot")
    return 1


def _install_systemd(args: argparse.Namespace, port: int, exposed: bool) -> int:
    user_unit = args.at == "logon"
    user = _service_user()
    prefix, account, data = _install_target(args, user)
    python = _protected().interpreter(prefix) if prefix else venv_python()
    unit = systemd_unit(service_argv(python, args, detached=False, root=prefix),
                        None if user_unit else account or user, args.at, prefix, own_user=bool(account))
    if args.print:
        print(unit, end="")
        return 0
    if prefix and user == "root":
        die("run this as the user who owns this checkout (it asks for sudo itself), not as root")
    if not (prefix and _is_admin()):  # with sudo, this already ran as the user
        _preflight_service(args)
    if prefix and not _is_admin():
        return run([need("sudo"), str(venv_python()), str(Path(__file__).resolve()), *sys.argv[1:]])
    if prefix:
        run(["systemctl", "stop", f"{SERVICE_NAME}.service"], stderr=subprocess.DEVNULL)
        if account:
            set_up_account(account, data, user)
        install_copy(args, prefix, user, account, data)
    else:
        say(UNPROTECTED_NOTE)
    STATE.mkdir(parents=True, exist_ok=True)
    staged = STATE / f"{SERVICE_NAME}.service"
    staged.write_text(unit, encoding="utf-8")
    if user_unit:
        dest = Path.home() / ".config" / "systemd" / "user" / f"{SERVICE_NAME}.service"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(staged, dest)
        ctl = ["systemctl", "--user"]
        steps = [[*ctl, "daemon-reload"], [*ctl, "enable", "--now", f"{SERVICE_NAME}.service"]]
    else:
        ctl = ["systemctl"]
        Path(f"/etc/systemd/system/{SERVICE_NAME}.service").write_text(unit, encoding="utf-8")
        steps = [[*ctl, "daemon-reload"], [*ctl, "enable", "--now", f"{SERVICE_NAME}.service"]]
        if args.no_sleep:
            steps.append([*ctl, "mask", "sleep.target", "suspend.target", "hibernate.target",
                          "hybrid-sleep.target"])
    for step in steps:
        if run(step):
            die("service install failed at: " + " ".join(step))
    SERVICE_INFO.write_text(json.dumps({"manager": "systemd-user" if user_unit else "systemd", "at": args.at,
                                        "prefix": str(prefix) if prefix else None, "account": account,
                                        "data": str(data)}))
    if prefix:  # written as root into the user's directory
        shutil.chown(SERVICE_INFO, user)
        shutil.chown(staged, user)
    if user_unit:
        say("note: run `loginctl enable-linger` so the user service starts at boot without a login")
    if exposed and shutil.which("ufw"):
        say(f"note: if ufw is active, allow the API: sudo ufw allow from <your LAN>/24 to any port {port} proto tcp")
    if account:
        say(f"note: log out and in again to get access to {data / 'workspace'} (group {_account().FILES_GROUP})")
    return _after_start()


def _installed_at(prefix: Path) -> dict:
    """install.json of the copy in ``prefix``: written by, and only writable for, an administrator."""
    try:
        return json.loads((prefix / _protected().MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def stop_installed_task(info: dict, prefix: Path) -> None:
    """Stop the service on Windows, first by asking its supervisor to."""
    if info.get("account"):
        as_installed({**info, "prefix": prefix}, "down")
    run(["schtasks", "/End", "/TN", TASK_NAME], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _install_windows(args: argparse.Namespace, port: int, exposed: bool) -> int:
    admin = _is_admin()
    if args.at == "boot" and not admin and not args.print:
        die("starting at boot (without a login) needs an elevated terminal: right-click PowerShell → "
            "Run as administrator, then rerun. Or use `--at logon` (no admin; starts when you log in, "
            "but the harness stays in this checkout, where your programs can change it).")
    user = _windows_user()
    prefix, account, data = _install_target(args, user)
    py = _protected().interpreter(prefix) if prefix else venv_python()
    if args.at == "logon":
        pyw = py.with_name("pythonw.exe")  # no console window at login
        argv = service_argv(pyw if pyw.exists() else py, args, detached=True)
    else:
        argv = service_argv(py, args, detached=False, root=prefix)
    xml = windows_task_xml(argv, _account().qualified(account) if account else user, args.at, prefix,
                           own_user=bool(account))
    if args.print:
        print(xml, end="")
        return 0
    _preflight_service(args)
    STATE.mkdir(parents=True, exist_ok=True)
    registered = False
    if prefix:
        fingerprint = hashlib.sha256(xml.encode()).hexdigest()
        before = _installed_at(prefix)
        if before:
            stop_installed_task(before, prefix)
        if account:
            set_up_account(account, data, user)
            # Registering needs a new password, and that costs the account its saved website logins.
            registered = before.get("task") == fingerprint and not run(
                ["schtasks", "/Query", "/TN", TASK_NAME], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        install_copy(args, prefix, user, account, data, task=fingerprint)
    else:
        say(UNPROTECTED_NOTE)
    # Read by an elevated process, so staged where only an administrator can touch it.
    staged = (prefix or STATE) / "nano-task.xml"
    staged.write_text(xml, encoding="utf-16")
    if account and not registered:
        try:
            _account().register_task(account, TASK_NAME, staged, TASK_SDDL)
        except _account().AccountError as e:
            die(f"could not register the scheduled task: {e}")
    elif not account and run(["schtasks", "/Create", "/TN", TASK_NAME, "/XML", str(staged), "/F"]):
        die("could not register the scheduled task")
    if exposed and admin and not args.no_firewall:
        run(["netsh", "advfirewall", "firewall", "delete", "rule", f"name={FIREWALL_RULE}"],
            stdout=subprocess.DEVNULL)
        run(["netsh", "advfirewall", "firewall", "add", "rule", f"name={FIREWALL_RULE}", "dir=in",
             "action=allow", "protocol=TCP", f"localport={port}", "profile=private,domain"])
    elif exposed and not args.no_firewall:
        say(f"note: to reach the API from other machines, allow TCP {port} in Windows Defender Firewall "
            "(rerun from an elevated terminal to add the rule automatically)")
    if args.no_sleep:
        for setting in ("standby-timeout-ac", "hibernate-timeout-ac"):
            run(["powercfg", "/change", setting, "0"])
    SERVICE_INFO.write_text(json.dumps({"manager": "task-scheduler", "at": args.at,
                                        "prefix": str(prefix) if prefix else None, "account": account,
                                        "data": str(data)}))
    if run(["schtasks", "/Run", "/TN", TASK_NAME]):
        die("registered, but could not start the task; see `nanoctl server status`")
    return _after_start()


def _after_start() -> int:
    env = base_env()
    say("waiting for Nano to become healthy ...")
    if not wait_healthy("all", env, 180):
        say("warning: not healthy after 180s; check `nanoctl server status` and `nanoctl logs`")
        return 1
    say("Nano is running as a service.\n")
    return cmd_server_info(argparse.Namespace())


def remove_copy(prefix: Path) -> None:
    pi = _protected()
    if not (prefix / pi.MARKER).exists():
        say(f"note: {prefix} is not a Nano install; left alone")
        return
    if IS_WIN:
        shutil.rmtree(prefix)
    else:
        run([*([] if _is_admin() else [need("sudo")]), "rm", "-rf", "--", str(prefix)])
    say(f"removed {prefix}")


def cmd_server_uninstall(args: argparse.Namespace) -> int:
    if INSTALLED:
        die(f"run this from the checkout: {INSTALLED.get('source', DATA)}")
    info = service_info() or {}
    prefix = info.get("prefix")
    if IS_WIN and (prefix or args.purge) and not _is_admin():
        die("removing the installed copy needs an elevated terminal")
    if args.purge and not IS_WIN and not _is_admin():
        return run([need("sudo"), str(venv_python()), str(Path(__file__).resolve()), *sys.argv[1:]])
    # What to delete comes from the installed copy, not from a file in this checkout.
    installed = _installed_at(Path(prefix)) if prefix else {}
    if IS_WIN:
        if installed:
            stop_installed_task(installed, Path(prefix))
        else:
            run(["schtasks", "/End", "/TN", TASK_NAME], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        local_down("all")
        code = run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"])
        if _is_admin():
            run(["netsh", "advfirewall", "firewall", "delete", "rule", f"name={FIREWALL_RULE}"],
                stdout=subprocess.DEVNULL)
    elif info.get("manager") == "systemd-user":
        run(["systemctl", "--user", "disable", "--now", f"{SERVICE_NAME}.service"])
        (Path.home() / ".config" / "systemd" / "user" / f"{SERVICE_NAME}.service").unlink(missing_ok=True)
        code = run(["systemctl", "--user", "daemon-reload"])
    else:
        sudo = [] if _is_admin() else [need("sudo")]
        run([*sudo, "systemctl", "disable", "--now", f"{SERVICE_NAME}.service"])
        run([*sudo, "rm", "-f", f"/etc/systemd/system/{SERVICE_NAME}.service"])
        code = run([*sudo, "systemctl", "daemon-reload"])
    if prefix and code == 0:
        remove_copy(Path(prefix))
    SERVICE_INFO.unlink(missing_ok=True)
    say("service removed" if code == 0 else "service removal reported an error")
    account = installed.get("account") or (None if installed else args.user)
    data = Path(installed["data"]) if installed.get("account") else args.data or _account().default_data()
    if args.purge and account:
        try:
            if data.exists():
                _account().delete_data(data)
                say(f"deleted {data}")
            _account().remove(account)
            say(f"deleted the user {account!r}")
        except (_account().AccountError, OSError) as e:
            die(f"could not delete everything: {e}")
    elif account and data.exists():
        say(f"kept: the user {account!r} and {data} (memory, workspace, installed software); "
            "`nanoctl server uninstall --purge` deletes both")
    return code


def _systemctl(info: dict) -> list[str]:
    if info.get("manager") == "systemd-user":
        return ["systemctl", "--user"]
    return ([] if _is_admin() else [need("sudo")]) + ["systemctl"]


def cmd_server_start(_args: argparse.Namespace) -> int:
    info = service_info()
    if not info:
        die("no service installed; `nanoctl server install` (or `nanoctl up -d` for a one-off)")
    if IS_WIN:
        code = run(["schtasks", "/Run", "/TN", TASK_NAME])
    else:
        code = run([*_systemctl(info), "start", f"{SERVICE_NAME}.service"])
    return code or _after_start()


def cmd_server_stop(_args: argparse.Namespace) -> int:
    info = service_info()
    if not info:
        die("no service installed; for a stack started with `nanoctl up`, use `nanoctl down`")
    if IS_WIN:
        if own_user():
            return as_installed(info, "down")
        return local_down("all", timeout=60)  # graceful; the task stays registered
    return run([*_systemctl(info), "stop", f"{SERVICE_NAME}.service"])


def cmd_server_status(args: argparse.Namespace) -> int:
    info = service_info()
    if not info:
        say("service: not installed")
    elif IS_WIN:
        res = subprocess.run(["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "LIST", "/V"],
                             capture_output=True, text=True, errors="replace")
        keep = ("Status:", "Last Run Time:", "Last Result:", "Next Run Time:", "Run As User:")
        say(f"service: task-scheduler, starts at {info['at']}")
        for line in res.stdout.splitlines():
            if line.strip().startswith(keep):
                say("  " + line.strip())
    else:
        run([*_systemctl(info), "--no-pager", "--lines", "5", "status", f"{SERVICE_NAME}.service"])
    if info and info.get("prefix"):
        if _is_admin():
            say(f"installed copy: {info['prefix']} (run this without elevation to check that it is locked)")
        else:
            found = _protected().writable(Path(info["prefix"]))
            say(f"installed copy: {info['prefix']}: " + (
                "WRITABLE WITHOUT ELEVATION: " + ", ".join(found[:5]) if found else "locked (changes need elevation)"))
    say("")
    return cmd_status(argparse.Namespace(target="local"))


def cmd_space(args: argparse.Namespace) -> int:
    if info := own_user():
        return as_installed(info, "space", args.space_cmd)
    space = Path(base_env().get("NANO_SPACE") or SPACE)
    if args.space_cmd == "path":
        say(str(space))
        return 0
    if not space.exists():
        say(f"{space}: empty")
        return 0
    installed = sorted(p.name for p in (space / "opt").glob("*"))
    size = sum(f.stat(follow_symlinks=False).st_size for f in space.rglob("*") if f.is_file())
    say(f"{space}: {size / 1e6:.0f} MB; installed: {', '.join(installed) or 'nothing'}")
    if args.space_cmd == "reset":
        if not (space / "paths.txt").exists():
            die(f"{space} does not look like a Nano space; not deleting it")
        if port_open(next(p for n, _, p in TOOLS if n == "shell")):
            die("the shell tool is running; `nanoctl down` first")
        shutil.rmtree(space)  # does not follow links out of the space
        say("deleted. Procedures in memory may mention software that is gone; Nano reinstalls it when needed.")
    return 0


# -- servers reached over SSH -----------------------------------------------------


def _registry():
    if not INSTALLED:
        sys.path.insert(0, str(ROOT / "daemons" / "servers" / "src"))
    from nano_servers import registry

    return registry


def _resolve_ssh(target: str, port: int | None) -> tuple[str, str, int]:
    """(user, host, port) of ``user@host`` or of an alias in the user's own SSH configuration."""
    reg = _registry()
    ssh = reg.program("ssh") or die("OpenSSH is not installed (ssh was not found)")
    if target.startswith("-"):
        die(f"{target!r} is not a server")
    done = subprocess.run([ssh, "-G", *(["-p", str(port)] if port else []), "--", target], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)
    if done.returncode:
        die(f"{target}: {done.stderr.strip()}")
    found = dict(ln.split(" ", 1) for ln in done.stdout.splitlines() if " " in ln)
    if any(found.get(k, "none") != "none" for k in ("proxyjump", "proxycommand")):
        die(f"{target} is reached through another machine (ProxyJump or ProxyCommand), which Nano does not support")
    return found["user"], found["hostname"], int(found["port"])


def _host_keys(server) -> tuple[list[str], str, list[str]]:
    """(known_hosts lines, SSH version, fingerprints) as the server presents them now."""
    reg = _registry()
    done = subprocess.run([reg.program("ssh-keyscan") or "ssh-keyscan", "-T", "10", "-p", str(server.port), server.host],
                          capture_output=True, text=True, stdin=subprocess.DEVNULL)
    lines = [ln.strip() for ln in done.stdout.splitlines() if ln.strip() and not ln.startswith("#")]
    banner = re.search(r"SSH-[\d.]+-(\S+)", done.stdout + done.stderr)
    if not lines:
        die(f"no SSH server answers at {server.host} port {server.port}. {done.stderr.strip()[-300:]}")
    shown = subprocess.run([reg.program("ssh-keygen") or "ssh-keygen", "-lf", "-"], input="\n".join(lines) + "\n",
                           capture_output=True, text=True).stdout.splitlines()
    return lines, banner[1] if banner else "", [f"{p[1]} {p[-1]}" for ln in shown if len(p := ln.split()) >= 4]


def _confirm_host(server, prints: list[str], given: str | None) -> None:
    if given:
        if not any(given in p.split() for p in prints):
            die(f"{server.host} has other keys than {given}: {', '.join(prints)}")
        return
    say(f"{server.host} identifies itself with:")
    for p in prints:
        say(f"  {p}")
    say("Compare one of them with what `ssh-keygen -lf` says about /etc/ssh/ssh_host_*_key.pub (Linux) or\n"
        "C:\\ProgramData\\ssh\\ssh_host_*_key.pub (Windows) on the server itself.")
    try:
        answer = input("Is it the right server? [yes/no] ")
    except (EOFError, RuntimeError):  # RuntimeError: no stdin at all
        die("confirm it with --fingerprint SHA256:... when there is no terminal to ask in")
    if answer.strip().lower() != "yes":
        die("nothing was changed")


def _login(registry, server) -> str:
    """"" if Nano can log in, else what to do."""
    from nano_servers.registry import Registry

    done = subprocess.run([*Registry.ssh(registry, server), "exit 0"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if done.returncode == 0:
        return ""
    error = done.stderr.strip()[-400:]
    if "Permission denied" not in error or "Load key" in error or server.key:
        return error or f"ssh ended with code {done.returncode}"
    line = registry.make_key()
    if server.system == "windows":
        where = ("  %USERPROFILE%\\.ssh\\authorized_keys, or if the user is an administrator to\n"
                 "  C:\\ProgramData\\ssh\\administrators_authorized_keys")
    else:
        where = "  ~/.ssh/authorized_keys"
    return (f"it does not accept Nano's key yet. Add this line on {server.name}, as {server.user}, to\n{where}\n\n{line}\n\n"
            f"then run: nanoctl ssh check {server.name}")


def cmd_ssh(args: argparse.Namespace) -> int:
    reg, do = _registry(), args.ssh_cmd
    if do == "add":  # an alias means something only in this user's SSH configuration
        args.user, args.host, args.port = _resolve_ssh(args.target, args.port)
        if args.key:
            args.key = str(Path(args.key).expanduser().absolute())
    if info := own_user():
        if do == "add":
            if args.key:
                die("the installed Nano has a user of its own, which cannot read your keys; leave out --key to use Nano's own")
            extra = [f"--{k}={v}" for k in ("system", "note", "fingerprint") if (v := getattr(args, k))]
            return as_installed(info, "ssh", "add", args.name, f"{args.user}@{args.host}", f"--port={args.port}", *extra)
        extra = [f"--fingerprint={args.fingerprint}"] if getattr(args, "fingerprint", None) else []
        return as_installed(info, "ssh", do, *([args.name] if getattr(args, "name", None) else []), *extra)
    registry = reg.Registry(Path(base_env().get("NANO_SERVERS_DIR") or SERVERS))
    try:
        servers = registry.servers()
    except ValueError as e:
        die(str(e))
    if do == "list":
        for s in servers.values():
            say(f"{s.name:<16} {s.user}@{s.host}:{s.port}  {s.system}" + (f"  {s.note}" if s.note else ""))
        if not servers:
            say("none yet: nanoctl ssh add NAME USER@HOST")
        return 0
    if do == "add":
        if args.key and not Path(args.key).is_file():
            die(f"there is no key {args.key}")
        try:
            server = reg.Server(name=args.name, host=args.host, user=args.user, port=args.port, key=args.key or "",
                                system=args.system or "linux", note=args.note or "")
        except ValueError as e:
            die(str(e))
        lines, version, prints = _host_keys(server)
        if not args.system and "windows" in version.lower():
            server = reg.Server(**{**server.__dict__, "system": "windows"})
        _confirm_host(server, prints, args.fingerprint)
        registry.trust(server, lines)
        if not server.key:
            registry.make_key(_account().qualified(INSTALLED["account"]) if IS_WIN and INSTALLED.get("account") else "")
        registry.save({**servers, server.name: server})
        say(f"added {server.name} ({server.system})")
    elif args.name not in servers:
        die(f"there is no server {args.name!r}; see `nanoctl ssh list`")
    else:
        server = servers[args.name]
        if do == "remove":
            registry.save({k: v for k, v in servers.items() if k != args.name})
            say(f"removed {args.name}. Its authorized_keys still has the key; delete that line there too.")
            return 0
        if do == "trust":
            lines, _, prints = _host_keys(server)
            _confirm_host(server, prints, args.fingerprint)
            registry.trust(server, lines)
    problem = _login(registry, server)
    say(f"{server.name}: " + (problem or "Nano can log in"))
    return 1 if problem else 0


def browser_profile() -> Path:
    env = base_env()
    return Path(env.get("NANO_BROWSER_PROFILE") or STATE / "daemons" / "browser" / "profile")


def cmd_browser_login(args: argparse.Namespace) -> int:
    """Open the browser daemon's profile in a visible window so the user can sign in.

    Logins (cookies) stay in the profile, so ``browser.read`` and ``download``
    can use those sites afterwards. The daemon closes its own browser when idle,
    which releases the profile; if it is busy, try again in a few minutes.
    """
    py = python_for_children()
    info = own_user()
    # Nano's own user has the profile; sign in with an empty one here and hand over the cookies.
    temporary = tempfile.mkdtemp(prefix="nano-login-") if info else None
    profile = Path(temporary) / "profile" if temporary else browser_profile()
    profile.mkdir(parents=True, exist_ok=True)
    cookies = str(Path(temporary) / LOGINS) if temporary else ""
    script = (
        "import json, os, sys\n"
        "from playwright.sync_api import Error, sync_playwright\n"
        "with sync_playwright() as p:\n"
        "    ctx = p.chromium.launch_persistent_context(sys.argv[1], headless=False, viewport=None)\n"
        "    page = ctx.pages[0] if ctx.pages else ctx.new_page()\n"
        "    page.goto(sys.argv[2])\n"
        "    print('Sign in, then close the browser window to save.', flush=True)\n"
        "    cookies = []\n"
        "    while ctx.pages:\n"
        "        try:\n"
        "            if sys.argv[3]:\n"
        "                cookies = ctx.cookies()\n"
        "            ctx.pages[0].wait_for_event('close', timeout=1000 if sys.argv[3] else 0)\n"
        "        except Error:\n"
        "            pass\n"
        "    if sys.argv[3]:\n"
        "        with os.fdopen(os.open(sys.argv[3], os.O_WRONLY | os.O_CREAT, 0o600), 'w') as f:\n"
        "            json.dump(cookies, f)\n"
        "    else:\n"
        "        ctx.close()\n"
    )
    url = args.url if "://" in args.url else "https://" + args.url
    say(f"opening {url}" + ("" if info else f" with the agent's browser profile ({profile})"))
    try:
        code = subprocess.run([py, "-c", script, str(profile), url, cookies], cwd=ROOT).returncode
        if code == 0 and info:
            code = hand_over_logins(Path(cookies), info)
    finally:
        if temporary:
            shutil.rmtree(temporary, ignore_errors=True)
    if code:
        say("could not save the logins." if info else
            "could not open the profile. If the browser tool is using it, wait a few minutes "
            "(it closes when idle) or stop the tools (`nanoctl down tools`), then retry.")
    else:
        say("saved. Nano's browser tool now uses these logins.")
    return code


def hand_over_logins(cookies: Path, info: dict) -> int:
    """Put exported cookies where the browser tool of the installed Nano picks them up (and deletes them)."""
    dest = Path(info["data"]) / "inbox" / LOGINS
    if IS_WIN:
        shutil.copyfile(cookies, dest)
        return 0
    with cookies.open("rb") as f:
        return subprocess.run([need("sudo"), "-u", info["account"], "sh", "-c", 'umask 077; cat > "$1"', "sh",
                               str(dest)], stdin=f, cwd="/").returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nanoctl", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)

    def targets(p: argparse.ArgumentParser) -> None:
        p.add_argument("--target", choices=("local", "docker", "k8s"), default=os.environ.get("NANO_TARGET", "local"))

    def stack_opts(p: argparse.ArgumentParser) -> None:
        p.add_argument("--with-pronsole", action="store_true", help="include the PronsoleD printer adapter")
        p.add_argument("--config", default="config/runtime.local.toml", help="runtime config (local target)")
        p.add_argument("--api-addr", default=None, help="nano-api listen address (default 127.0.0.1:8080)")
        p.add_argument("--debug", action="store_true", help="prefer the debug build of nano-runtime")
        p.add_argument("--register", metavar="RUNTIME_ADDR", default=None,
                       help="tools only: self-register with a runtime on another machine (host:50050)")
        p.add_argument("--advertise-host", default=None,
                       help="with --register: hostname/IP the remote runtime should use to reach these tools")

    p = sub.add_parser("setup", help="create .venv, install packages, build the runtime")
    p.add_argument("--no-rust", action="store_true", help="skip building nano-runtime")
    p.add_argument("--no-browser", action="store_true", help="skip downloading Chromium for the browser tool")
    p.set_defaults(func=cmd_setup)

    p = sub.add_parser("up", help="start the stack (or one group)")
    p.add_argument("group", nargs="?", choices=GROUPS, default="all")
    p.add_argument("-d", "--detach", action="store_true", help="run in the background")
    p.add_argument("--wait", type=float, default=120, help="seconds to wait for health with -d")
    p.add_argument("--no-build", action="store_true", help="k8s: skip docker builds")
    p.add_argument("--service", action="store_true", help=argparse.SUPPRESS)  # run by systemd / Task Scheduler
    targets(p)
    stack_opts(p)
    p.set_defaults(func=cmd_up)

    p = sub.add_parser("down", help="stop the stack (or one group)")
    p.add_argument("group", nargs="?", choices=GROUPS, default="all")
    targets(p)
    p.set_defaults(func=cmd_down)

    p = sub.add_parser("status", help="show what is running and which tools are registered")
    targets(p)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("logs", help="show logs")
    p.add_argument("component", nargs="?", help="api, runtime, filesystem, web-search, ...")
    p.add_argument("-f", "--follow", action="store_true")
    p.add_argument("-n", "--lines", type=int, default=40)
    targets(p)
    p.set_defaults(func=cmd_logs)

    p = sub.add_parser("chat", help="chat with Nano through the HTTP API")
    p.add_argument("message", nargs="*", help="one message; omit for an interactive session")
    p.add_argument("--api", default=None, help="API base URL (default NANO_API_URL or http://127.0.0.1:8080)")
    p.add_argument("--token", default=None, help="API token (default NANO_API_TOKEN)")
    p.add_argument("-q", "--quiet", action="store_true", help="print only the reply, not plan/task progress")
    p.set_defaults(func=cmd_chat)

    p = sub.add_parser("check", help="validate configuration")
    p.add_argument("--config", default="config/runtime.local.toml")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("browser", help="the agent's browser profile")
    bs = p.add_subparsers(dest="browser_cmd", required=True)
    q = bs.add_parser("login", help="open the profile in a window to sign in to sites (needs a display)")
    q.add_argument("url", nargs="?", default="about:blank")
    q.set_defaults(func=cmd_browser_login)

    p = sub.add_parser("space", help="the directory where Nano installs software for itself")
    ps = p.add_subparsers(dest="space_cmd", required=True)
    for name, text in (("path", "print its path"), ("size", "what is installed and how big it is"),
                       ("reset", "delete everything Nano installed")):
        ps.add_parser(name, help=text).set_defaults(func=cmd_space)

    p = sub.add_parser("ssh", help="the servers Nano may look at and act on")
    rs = p.add_subparsers(dest="ssh_cmd", required=True)
    q = rs.add_parser("add", help="add a server, or change it")
    q.add_argument("name", help="what you call it")
    q.add_argument("target", metavar="USER@HOST", help="or an alias from your own SSH configuration")
    q.add_argument("--port", type=int, default=None)
    q.add_argument("--system", choices=("linux", "windows"), help="default: what its SSH server says")
    q.add_argument("--key", help="a private key file without a passphrase; default: a key of Nano's own")
    q.add_argument("--note", help="what it is for; Nano reads this")
    q.add_argument("--fingerprint", help="the server's key fingerprint, instead of being asked")
    rs.add_parser("list", help="the servers Nano knows")
    for name, text in (("check", "can Nano log in? If not, what to do"), ("trust", "confirm a new host key"),
                       ("remove", "forget a server")):
        q = rs.add_parser(name, help=text)
        q.add_argument("name")
        if name == "trust":
            q.add_argument("--fingerprint", help="the server's key fingerprint, instead of being asked")
    p.set_defaults(func=cmd_ssh)

    p = sub.add_parser("server", help="run Nano as a dedicated server (LAN access, start at boot)",
                       description="Run Nano as the dedicated server of an agent PC.")
    ss = p.add_subparsers(dest="server_cmd", required=True)
    q = ss.add_parser("setup", help="listen on the LAN and require a token (writes .env)")
    q.add_argument("--host", default="0.0.0.0", help="listen address (default all interfaces)")
    q.add_argument("--port", type=int, default=8080)
    q.add_argument("--rotate-token", action="store_true", help="replace an existing NANO_API_TOKEN")
    q.set_defaults(func=cmd_server_setup)
    q = ss.add_parser("info", help="URLs and the access token for clients")
    q.set_defaults(func=cmd_server_info)
    q = ss.add_parser("install", help="start Nano automatically (systemd / Task Scheduler)")
    q.add_argument("--at", choices=("boot", "logon"), default="boot",
                   help="boot: without anyone logged in (needs admin/sudo); logon: when you log in")
    q.add_argument("--prefix", type=Path, help="where the admin-owned copy goes with --at boot "
                   "(default: Program Files\\Nano, /opt/nano)")
    q.add_argument("--user", default="nano", help="the user to create for Nano with --at boot (default: nano)")
    q.add_argument("--data", type=Path, help="where that user keeps memory, workspace and installed software "
                   "(default: ProgramData\\Nano, /var/lib/nano)")
    q.add_argument("--as-me", action="store_true", help="with --at boot, run as you instead: Nano then writes to "
                   "this checkout, and commands it runs can read your files")
    q.add_argument("--print", action="store_true", help="print the unit/task definition instead of installing")
    q.add_argument("--no-firewall", action="store_true", help="Windows: do not add a firewall rule for the API")
    q.add_argument("--no-sleep", action="store_true", help="also stop the machine from sleeping on AC power")
    q.add_argument("--with-pronsole", action="store_true", help="include the PronsoleD printer adapter")
    q.add_argument("--config", default="config/runtime.local.toml")
    q.set_defaults(func=cmd_server_install)
    q = ss.add_parser("uninstall", help="remove the service (and its firewall rule)")
    q.add_argument("--purge", action="store_true", help="also delete Nano's own user and everything it stored")
    q.add_argument("--user", default="nano", help=argparse.SUPPRESS)
    q.add_argument("--data", type=Path, help=argparse.SUPPRESS)
    q.set_defaults(func=cmd_server_uninstall)
    q = ss.add_parser("start", help="start the installed service")
    q.set_defaults(func=cmd_server_start)
    q = ss.add_parser("stop", help="stop the installed service")
    q.set_defaults(func=cmd_server_stop)
    q = ss.add_parser("status", help="service state and health")
    q.set_defaults(func=cmd_server_status)

    p = sub.add_parser("_supervise", help=argparse.SUPPRESS)
    p.add_argument("group", choices=GROUPS)
    stack_opts(p)
    p.set_defaults(func=lambda a: supervise(a.group, a))

    if sys.stdout is None or sys.stderr is None:  # pythonw.exe
        LOGS.mkdir(parents=True, exist_ok=True)
        sink = (LOGS / "nanoctl-launcher.log").open("a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or sink
        sys.stderr = sys.stderr or sink
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
