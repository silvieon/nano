"""nanoctl: one entry point to set up, run and use Nano.

    nanoctl setup                         create .venv, install packages, build the runtime, seed .env
    nanoctl up [all|model|tools] [-d]     start (foreground, or detached with -d)
    nanoctl down [all|model|tools]        stop
    nanoctl status                        what is running, health, deployed tools
    nanoctl logs [component] [-f]         show logs
    nanoctl chat ["message"]              chat with Nano through the HTTP API (REPL without a message)
    nanoctl check                         validate configuration
    nanoctl browser login [url]           open the agent's browser profile in a window to sign in to sites
    nanoctl server setup|info             dedicated server: listen on the LAN with a token
    nanoctl server install|uninstall      start Nano at boot (systemd / Windows Task Scheduler)
    nanoctl server start|stop|status      control the installed service

Component groups:

    model   the harnessed model: nano-runtime (scheduler, routing, event store)
            + nano-api (LLM planner, chat, HTTP/SSE API)
    tools   the tool daemons: filesystem, web-search, document, codegen, memory, network, printing, browser
            (+ pronsole with --with-pronsole)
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
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / ".nano-state"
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


def base_env() -> dict[str, str]:
    env = dict(os.environ)
    for k, v in load_dotenv(ROOT / ".env").items():
        env.setdefault(k, v)
    return env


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
        say(f"  started {self.name:<11} pid={self.popen.pid:<6} log={self.log.relative_to(ROOT)}")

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
    import tomllib

    source = ROOT / args.config
    cfg = tomllib.loads(source.read_text(encoding="utf-8"))
    services = cfg.get("services", {})
    if not getattr(args, "with_pronsole", False):
        services.pop("pronsole", None)
    lines = [f"# generated by nanoctl from {args.config}", "[runtime]"]
    lines += [f"{k} = {_toml_value(v)}" for k, v in cfg.get("runtime", {}).items()]
    for name, svc in services.items():
        lines += ["", f"[services.{name}]"] + [f"{k} = {_toml_value(v)}" for k, v in svc.items()]
    out = STATE / "runtime.generated.toml"
    STATE.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def python_for_children() -> str:
    py = venv_python()
    return str(py) if py.exists() else sys.executable


def build_children(group: str, args: argparse.Namespace) -> list[Child]:
    env = base_env()
    env["PYTHONPATH"] = os.pathsep.join(str(ROOT / p) for p in PYTHONPATH)
    env["PYTHONUNBUFFERED"] = "1"
    py = python_for_children()
    children: list[Child] = []

    if group in ("all", "tools"):
        workspace = ROOT / "workspace"
        workspace.mkdir(exist_ok=True)
        env.setdefault("NANO_FS_ROOTS", f"workspace={workspace}")
        env.setdefault("NANO_BROWSER_DOWNLOADS", str(workspace / "downloads"))  # visible to filesystem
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
            children.append(Child(name, [py, "-m", module], e, port))

    if group in ("all", "model"):
        e = dict(env)
        e["NANO_RUNTIME_CONFIG"] = str(runtime_config(args))
        e.setdefault("RUST_LOG", "info")
        children.append(Child("runtime", [str(runtime_binary(not args.debug))], e, RUNTIME_PORT))
        e = dict(env)
        e["NANO_RUNTIME_ADDR"] = f"127.0.0.1:{RUNTIME_PORT}"
        e["NANO_API_ADDR"] = args.api_addr or env.get("NANO_API_ADDR", API_ADDR_DEFAULT)
        api_port = int(e["NANO_API_ADDR"].rpartition(":")[2])
        children.append(Child("api", [py, "-m", "nano_orchestrator.api"], e, api_port))
    return children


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
        env = base_env()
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
    env = base_env()
    if args.api_addr:
        env["NANO_API_ADDR"] = args.api_addr
    if not wait_healthy(group, env, args.wait):
        if proc.poll() is not None:
            die(f"failed to start; see {(LOGS / f'nanoctl-{group}.log').relative_to(ROOT)}")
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
        (RUN / f"{g}.stop").write_text("stop")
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
        say(f"  runtime  127.0.0.1:{RUNTIME_PORT} (gRPC)")
        say("  try:     nanoctl chat \"what tools do you have?\"")
    if group in ("all", "tools"):
        say("  tools    " + ", ".join(f"{n}:{p}" for n, _, p in TOOLS))


# -- docker / k8s -------------------------------------------------------------------


def compose_services(group: str, with_pronsole: bool) -> list[str]:
    model, tools = ["runtime", "api"], [n for n, _, _ in TOOLS] + (["pronsole"] if with_pronsole else [])
    return {"all": model + tools, "model": model, "tools": tools}[group]


def docker_up(group: str, args: argparse.Namespace) -> int:
    docker = need("docker")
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
    base = [docker, "compose", "-f", str(COMPOSE), "--profile", "printer"]
    if group == "all":
        return run([*base, "down"])
    return run([*base, "stop", *compose_services(group, True)])


def k8s_up(group: str, args: argparse.Namespace) -> int:
    kubectl = need("kubectl")
    if group != "all":
        die("on Kubernetes the stack is applied as a whole; use `nanoctl up --target k8s`")
    if not args.no_build:
        docker = need("docker")
        for name in ("runtime", "daemons", "api", "browser"):
            if run([docker, "build", "-f", f"deploy/docker/{name}.Dockerfile", "-t", f"nano/{name}:{VERSION}", "."]):
                die(f"docker build nano/{name} failed")
        say("images built; make sure the cluster can pull them (push, or kind/minikube image load)")
    code = run([kubectl, "apply", "-k", str(KUSTOMIZE)])
    if code == 0 and args.detach is not False:
        run([kubectl, "-n", "nano", "rollout", "status", "statefulset/nano-runtime", "--timeout=180s"])
        run([kubectl, "-n", "nano", "rollout", "status", "deploy/nano-api", "--timeout=180s"])
        say("reach the API with:  kubectl -n nano port-forward svc/nano-api 8080:8080")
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
        return local_down(args.group)
    if args.target == "docker":
        return docker_down(args.group, args)
    return k8s_down(args.group, args)


def cmd_status(args: argparse.Namespace) -> int:
    env = base_env()
    if args.target == "docker":
        return run([need("docker"), "compose", "-f", str(COMPOSE), "--profile", "printer", "ps"])
    if args.target == "k8s":
        return run([need("kubectl"), "-n", "nano", "get", "pods,svc,pvc", "-o", "wide"])

    active = running_groups()
    say("supervisors: " + (", ".join(f"{g} (pid {p})" for g, p in active.items()) or "none (local)"))
    info = service_info()
    if info:
        say(f"service:    installed ({info['manager']}, starts at {info['at']})")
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
        cmd = [need("docker"), "compose", "-f", str(COMPOSE), "logs", "--tail", str(args.lines)]
        return run(cmd + (["-f"] if args.follow else []) + ([args.component] if args.component else []))
    if args.target == "k8s":
        name = args.component or "api"
        kind = "deploy" if name == "api" else "statefulset"
        cmd = [need("kubectl"), "-n", "nano", "logs", f"{kind}/nano-{name}", "--tail", str(args.lines)]
        return run(cmd + (["-f"] if args.follow else []))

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
        say(f"==> {f.relative_to(ROOT)} <==")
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
        url + "/v1/chat", data=json.dumps({"messages": history, "stream": True}).encode(),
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
    env = base_env()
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
    say(f"api auth    {'token set' if env.get('NANO_API_TOKEN') else 'no token (fine on loopback only)'}")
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
    say("restart Nano to apply (`nanoctl server start`, or `nanoctl down && nanoctl up -d`)\n")
    return cmd_server_info(args)


def cmd_server_info(_args: argparse.Namespace) -> int:
    env = load_dotenv(ROOT / ".env")
    env = {**env, **{k: v for k, v in os.environ.items() if k.startswith("NANO_API_")}}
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
    say(f"\nService: {'installed (' + info['manager'] + ', starts at ' + info['at'] + ')' if info else 'not installed'}")
    return 0


def service_info() -> dict | None:
    try:
        return json.loads(SERVICE_INFO.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def service_argv(python: Path, args: argparse.Namespace, detached: bool) -> list[str]:
    argv = [str(python), str(ROOT / "tools" / "scripts" / "nanoctl.py"), "up", "all"]
    argv += ["-d", "--wait", "300"] if detached else ["--service"]
    if args.with_pronsole:
        argv.append("--with-pronsole")
    if args.config != "config/runtime.local.toml":
        argv += ["--config", args.config]
    return argv


def systemd_unit(argv: list[str], user: str | None, at: str) -> str:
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
    lines += [
        f"WorkingDirectory={ROOT}",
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


def windows_task_xml(argv: list[str], user: str, at: str) -> str:
    """Task Scheduler definition. ``boot``: S4U at startup, runs without anyone
    logged in (needs admin to install). ``logon``: when ``user`` logs in."""
    from xml.sax.saxutils import escape

    command, arguments = argv[0], subprocess.list2cmdline(argv[1:])
    if at == "boot":
        trigger = "<BootTrigger><Enabled>true</Enabled><Delay>PT20S</Delay></BootTrigger>"
        logon_type = "S4U"
    else:
        trigger = f"<LogonTrigger><Enabled>true</Enabled><UserId>{escape(user)}</UserId><Delay>PT10S</Delay></LogonTrigger>"
        logon_type = "InteractiveToken"
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Nano agent server (runtime, API, tools). Generated by nanoctl server install.</Description>
    <URI>\\{TASK_NAME}</URI>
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
      <WorkingDirectory>{escape(str(ROOT))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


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
    env = base_env()
    problem = exposure_problem(env, env.get("NANO_API_ADDR", API_ADDR_DEFAULT).rpartition(":")[0])
    if problem:
        die(problem)
    runtime_binary(True)  # build now, not at first boot
    if not args.print and running_groups():
        say("stopping the running stack so the service can take over ...")
        local_down("all")


def cmd_server_install(args: argparse.Namespace) -> int:
    env = base_env()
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
    import getpass

    unit = systemd_unit(service_argv(venv_python(), args, detached=False),
                        None if user_unit else (os.environ.get("SUDO_USER") or getpass.getuser()), args.at)
    if args.print:
        print(unit, end="")
        return 0
    _preflight_service(args)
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
        sudo = [] if _is_admin() else [need("sudo")]
        ctl = [*sudo, "systemctl"]
        steps = [[*sudo, "install", "-m", "644", str(staged), f"/etc/systemd/system/{SERVICE_NAME}.service"],
                 [*ctl, "daemon-reload"], [*ctl, "enable", "--now", f"{SERVICE_NAME}.service"]]
        if args.no_sleep:
            steps.append([*ctl, "mask", "sleep.target", "suspend.target", "hibernate.target",
                          "hybrid-sleep.target"])
    for step in steps:
        if run(step):
            die("service install failed at: " + " ".join(step))
    SERVICE_INFO.write_text(json.dumps({"manager": "systemd-user" if user_unit else "systemd", "at": args.at}))
    if user_unit:
        say("note: run `loginctl enable-linger` so the user service starts at boot without a login")
    if exposed and shutil.which("ufw"):
        say(f"note: if ufw is active, allow the API: sudo ufw allow from <your LAN>/24 to any port {port} proto tcp")
    return _after_start()


def _install_windows(args: argparse.Namespace, port: int, exposed: bool) -> int:
    admin = _is_admin()
    if args.at == "boot" and not admin and not args.print:
        die("starting at boot (without a login) needs an elevated terminal: right-click PowerShell → "
            "Run as administrator, then rerun. Or use `--at logon` (no admin; starts when you log in).")
    py = venv_python()
    if args.at == "logon":
        pyw = py.with_name("pythonw.exe")  # no console window at login
        argv = service_argv(pyw if pyw.exists() else py, args, detached=True)
    else:
        argv = service_argv(py, args, detached=False)
    xml = windows_task_xml(argv, _windows_user(), args.at)
    if args.print:
        print(xml, end="")
        return 0
    _preflight_service(args)
    STATE.mkdir(parents=True, exist_ok=True)
    staged = STATE / "nano-task.xml"
    staged.write_text(xml, encoding="utf-16")
    if run(["schtasks", "/Create", "/TN", TASK_NAME, "/XML", str(staged), "/F"]):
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
    SERVICE_INFO.write_text(json.dumps({"manager": "task-scheduler", "at": args.at}))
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


def cmd_server_uninstall(args: argparse.Namespace) -> int:
    info = service_info() or {}
    if IS_WIN:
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
    SERVICE_INFO.unlink(missing_ok=True)
    say("service removed" if code == 0 else "service removal reported an error")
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
    say("")
    return cmd_status(argparse.Namespace(target="local"))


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
    profile = browser_profile()
    profile.mkdir(parents=True, exist_ok=True)
    script = (
        "import sys\n"
        "from playwright.sync_api import sync_playwright\n"
        "with sync_playwright() as p:\n"
        "    ctx = p.chromium.launch_persistent_context(sys.argv[1], headless=False, viewport=None)\n"
        "    page = ctx.pages[0] if ctx.pages else ctx.new_page()\n"
        "    page.goto(sys.argv[2])\n"
        "    print('Sign in, then close the browser window to save.', flush=True)\n"
        "    while ctx.pages:\n"
        "        ctx.pages[0].wait_for_event('close', timeout=0)\n"
        "    ctx.close()\n"
    )
    url = args.url if "://" in args.url else "https://" + args.url
    say(f"opening {url} with the agent's browser profile ({profile})")
    code = subprocess.run([py, "-c", script, str(profile), url], cwd=ROOT).returncode
    if code:
        say("could not open the profile. If the browser tool is using it, wait a few minutes "
            "(it closes when idle) or stop the tools (`nanoctl down tools`), then retry.")
    else:
        say("saved. Nano's browser tool now uses these logins.")
    return code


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
    q.add_argument("--print", action="store_true", help="print the unit/task definition instead of installing")
    q.add_argument("--no-firewall", action="store_true", help="Windows: do not add a firewall rule for the API")
    q.add_argument("--no-sleep", action="store_true", help="also stop the machine from sleeping on AC power")
    q.add_argument("--with-pronsole", action="store_true", help="include the PronsoleD printer adapter")
    q.add_argument("--config", default="config/runtime.local.toml")
    q.set_defaults(func=cmd_server_install)
    q = ss.add_parser("uninstall", help="remove the service (and its firewall rule)")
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
