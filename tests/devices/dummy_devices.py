"""Dummy network devices ("dummy loads") for discovery → identify → use tests.

Each device listens on its own loopback address, so it looks like a separate
host on a LAN:

    DummyIPPPrinter   IPP printer (Get-Printer-Attributes, Print-Job) + web UI
    DummyRawPrinter   JetDirect/raw printer answering PJL INFO ID
    DummyMoonraker    Klipper/Moonraker 3D printer (/printer/info)
    DummyRouter       router web UI (OpenWrt)

Printed jobs are recorded on the device object (``.jobs``) so tests can check
exactly what reached the "paper".

Run a demo LAN by hand (then point nano's network daemon at it):

    python tests/devices/dummy_devices.py            # 127.0.77.2-5, see output for env settings
"""

from __future__ import annotations

import http.server
import socketserver
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_ROOT / "daemons" / "sdk" / "src"), str(_ROOT / "proto" / "python")]
from nano_daemon.protocols import ipp  # noqa: E402
from nano_daemon.protocols.pjl import UEL  # noqa: E402

IPP_PORT = 8631
RAW_PORT = 9100
MOONRAKER_PORT = 7125
ROUTER_PORT = 8080


@dataclass
class Job:
    name: str
    document_format: str
    data: bytes
    at: float = field(default_factory=time.time)

    @property
    def text(self) -> str:
        return self.data.decode("utf-8", errors="replace")


class _ThreadingHTTP(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _Device:
    host: str
    port: int
    server: socketserver.BaseServer

    def start(self) -> _Device:
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()


class DummyIPPPrinter(_Device):
    def __init__(self, host: str, port: int = IPP_PORT, name: str = "Office LaserJet",
                 make_model: str = "HP LaserJet Pro M404", path: str = "/ipp/print") -> None:
        self.host, self.name, self.make_model, self.path = host, name, make_model, path
        self.jobs: list[Job] = []
        self.requests: list[int] = []
        device = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):  # quiet
                pass

            def do_GET(self):
                body = f"<html><head><title>{device.name} - Printer Web Interface</title></head></html>".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Server", "HP HTTP Server; HP LaserJet")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if self.headers.get("Content-Type") != "application/ipp" or self.path != device.path:
                    self.send_response(404)
                    self.end_headers()
                    return
                req = ipp.decode(raw)
                device.requests.append(req.code)
                charset = [("attributes-charset", ipp.CHARSET, ["utf-8"]),
                           ("attributes-natural-language", ipp.NATURAL_LANGUAGE, ["en"])]
                if req.code == ipp.GET_PRINTER_ATTRIBUTES:
                    groups = [(ipp.OPERATION_ATTRS, charset), (ipp.PRINTER_ATTRS, [
                        ("printer-name", ipp.NAME, [device.name]),
                        ("printer-make-and-model", ipp.TEXT, [device.make_model]),
                        ("printer-state", ipp.ENUM, [3]),
                        ("printer-is-accepting-jobs", ipp.BOOLEAN, [True]),
                        ("printer-location", ipp.TEXT, ["2nd floor"]),
                        ("printer-uri-supported", ipp.URI, [f"ipp://{device.host}:{device.port}{device.path}"]),
                        ("document-format-supported", ipp.MIME_TYPE,
                         ["text/plain", "application/pdf", "application/octet-stream"]),
                    ])]
                    resp = ipp.Message(code=0, request_id=req.request_id, groups=groups)
                elif req.code == ipp.PRINT_JOB:
                    op = req.group(ipp.OPERATION_ATTRS)
                    device.jobs.append(Job(op.get("job-name", ""), op.get("document-format", ""), req.data))
                    job_id = len(device.jobs)
                    resp = ipp.Message(code=0, request_id=req.request_id, groups=[
                        (ipp.OPERATION_ATTRS, charset),
                        (ipp.JOB_ATTRS, [("job-id", ipp.INTEGER, [job_id]),
                                         ("job-uri", ipp.URI, [f"ipp://{device.host}:{device.port}/jobs/{job_id}"]),
                                         ("job-state", ipp.ENUM, [9])]),
                    ])
                else:
                    resp = ipp.Message(code=0x0501, request_id=req.request_id, groups=[(ipp.OPERATION_ATTRS, charset)])
                body = ipp.encode(resp)
                self.send_response(200)
                self.send_header("Content-Type", "application/ipp")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = _ThreadingHTTP((host, port), Handler)
        self.port = self.server.server_address[1]

    @property
    def uri(self) -> str:
        return f"ipp://{self.host}:{self.port}{self.path}"


class DummyRawPrinter(_Device):
    def __init__(self, host: str, port: int = RAW_PORT, model: str = "Brother HL-L2350DW") -> None:
        self.host, self.model = host, model
        self.jobs: list[Job] = []
        device = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                buf = b""
                self.request.settimeout(5)
                while True:
                    try:
                        chunk = self.request.recv(65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    if b"@PJL INFO" in buf and buf.rstrip().endswith(UEL):
                        cmd = buf.split(b"@PJL INFO", 1)[1].split(b"\r\n", 1)[0].strip().decode()
                        reply = f'"{device.model}"' if cmd == "ID" else "CODE=10001\r\nDISPLAY=\"Ready\""
                        self.request.sendall(f"@PJL INFO {cmd}\r\n{reply}\r\n\x0c".encode())
                        return
                if buf and b"@PJL INFO" not in buf:
                    body = buf
                    name = ""
                    if b'@PJL JOB NAME="' in body:
                        name = body.split(b'@PJL JOB NAME="', 1)[1].split(b'"', 1)[0].decode()
                        body = body.split(b"\r\n", 1)[1] if b"\r\n" in body else body
                    if b"@PJL EOJ" in body:
                        body = body.rsplit(UEL + b"@PJL EOJ", 1)[0]
                    device.jobs.append(Job(name, "application/octet-stream", body))

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.server = Server((host, port), Handler)
        self.port = self.server.server_address[1]

    @property
    def uri(self) -> str:
        return f"socket://{self.host}:{self.port}"


class _JsonHTTPDevice(_Device):
    routes: dict[str, tuple[int, str, str]]  # path -> (status, content type, body)
    server_header = "nginx"

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        device = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                status, ctype, body = device.routes.get(self.path, (404, "text/plain", "not found"))
                data = body.encode()
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Server", device.server_header)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = _ThreadingHTTP((host, port), Handler)
        self.port = self.server.server_address[1]


class DummyMoonraker(_JsonHTTPDevice):
    def __init__(self, host: str, port: int = MOONRAKER_PORT, hostname: str = "voron-2") -> None:
        self.routes = {
            "/": (200, "text/html", "<html><head><title>Mainsail</title></head></html>"),
            "/printer/info": (200, "application/json",
                              f'{{"result": {{"state": "ready", "hostname": "{hostname}", '
                              f'"software_version": "v0.12.0"}}}}'),
        }
        super().__init__(host, port)


class DummyRouter(_JsonHTTPDevice):
    server_header = "uhttpd"

    def __init__(self, host: str, port: int = ROUTER_PORT) -> None:
        self.routes = {"/": (200, "text/html", "<html><head><title>OpenWrt - LuCI</title></head></html>")}
        super().__init__(host, port)


def network_env(base: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Settings that let the network daemon scan a dummy LAN at ``base``.0/29."""
    return {
        "NANO_NET_ALLOWED": f"{base}.0/29",
        "NANO_NET_PORTS": f"{IPP_PORT},{RAW_PORT},{MOONRAKER_PORT},{ROUTER_PORT}",
        "NANO_NET_IPP_PORTS": str(IPP_PORT),
        "NANO_NET_RAW_PRINT_PORTS": str(RAW_PORT),
        "NANO_NET_TIMEOUT": "0.4",
        **(extra or {}),
    }


def start_lan(base: str, *, ipp_printer: bool = True, raw_printer: bool = False,
              moonraker: bool = True, router: bool = True) -> dict[str, Any]:
    """Start a dummy LAN: .2 IPP printer, .3 raw printer, .4 Klipper, .5 router."""
    devices: dict[str, Any] = {}
    if ipp_printer:
        devices["ipp"] = DummyIPPPrinter(f"{base}.2").start()
    if raw_printer:
        devices["raw"] = DummyRawPrinter(f"{base}.3").start()
    if moonraker:
        devices["moonraker"] = DummyMoonraker(f"{base}.4").start()
    if router:
        devices["router"] = DummyRouter(f"{base}.5").start()
    return devices


if __name__ == "__main__":
    base = sys.argv[1] if len(sys.argv) > 1 else "127.0.77"
    lan = start_lan(base, raw_printer=True)
    print(f"dummy LAN on {base}.0/29:")
    for name, dev in lan.items():
        print(f"  {name:<10} {dev.host}:{dev.port}")
    print("\nstart nano with these network settings (e.g. in .env):")
    for k, v in network_env(base).items():
        print(f"  {k}={v}")
    print(f"  NANO_PRINT_ALLOWED={base}.0/29")
    print("\nCtrl-C to stop; printed jobs are shown here.")
    seen: dict[str, int] = {}
    try:
        while True:
            for name, dev in lan.items():
                for job in getattr(dev, "jobs", [])[seen.get(name, 0):]:
                    print(f"[{name}] printed job {job.name!r} ({len(job.data)} bytes): {job.text[:200]!r}")
                seen[name] = len(getattr(dev, "jobs", []))
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
