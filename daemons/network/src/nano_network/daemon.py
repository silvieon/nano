"""Nano network daemon: discover, identify and query devices on local networks.

Operations
    interfaces   this host's addresses and the networks Nano may scan
    discover     scan: live hosts with their names, hardware addresses and open
                 ports (TCP connect probes, the neighbour table, DNS, mDNS,
                 NetBIOS, SSDP)
    identify     work out what each host is (printer, 3D printer, camera, NAS,
                 router, computer) by talking to it: IPP, PJL, HTTP, Moonraker,
                 OctoPrint, SSH banners, UPnP descriptions. Output entries are
                 ready for ``memory.remember_many(category="devices")``.
    query        one low-level, read-only query: http GET, tcp banner, dns,
                 ipp attributes, pjl info, ssdp search

Safety: every target must be inside an allowed network. By default that is
loopback plus the private (RFC 1918) /24 this host is on; public addresses
are refused unless listed explicitly in ``NANO_NET_ALLOWED``. All probes are
read-only (connect, GET, IPP Get-Printer-Attributes, PJL INFO) and rate
limited.

Configuration (environment):

    NANO_NET_ALLOWED          CIDRs, comma-separated; "auto" (default) = loopback + local private /24
    NANO_NET_PORTS            TCP ports probed by discover (default: common device ports)
    NANO_NET_EXTRA_PORTS      ports added to the default list
    NANO_NET_IPP_PORTS        ports tried with IPP (default 631)
    NANO_NET_RAW_PRINT_PORTS  ports tried with PJL / raw printing (default 9100-9102)
    NANO_NET_TIMEOUT          per-probe timeout in seconds (default 0.5)
    NANO_NET_CONCURRENCY      parallel probes (default 256)
    NANO_NET_MAX_HOSTS        largest scan (default 1024 addresses)
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any
from xml.etree import ElementTree

from nano_daemon import InvalidInput, PermissionDenied, TaskContext, ToolDaemon
from nano_daemon.protocols import ipp, pjl

from . import names

S = "string"
DEFAULT_PORTS = [22, 80, 443, 445, 515, 554, 631, 1883, 5000, 7125, 8080, 8443, 9100]
HTTP_PORTS = {80, 443, 5000, 7125, 8080, 8443}
TLS_PORTS = {443, 8443}
IPP_PATHS = ["/ipp/print", "/ipp", "/printers/default", "/"]
SSDP_ADDR = ("239.255.255.250", 1900)

KEYWORDS = [  # (kind, words) checked against HTTP titles, server headers, UPnP descriptions
    ("printer", ["printer", "laserjet", "officejet", "deskjet", "epson", "brother", "canon", "kyocera",
                 "xerox", "lexmark", "cups", "ipp"]),
    ("3d_printer", ["moonraker", "mainsail", "fluidd", "octoprint", "klipper", "prusa", "bambu"]),
    ("camera", ["camera", "ipcam", "hikvision", "dahua", "axis", "rtsp", "webcam"]),
    ("nas", ["synology", "qnap", "diskstation", "truenas", "nas", "unraid"]),
    ("router", ["router", "gateway", "openwrt", "mikrotik", "ubiquiti", "unifi", "tp-link", "netgear",
                "asus", "pfsense", "opnsense", "fritz"]),
    ("media", ["chromecast", "roku", "sonos", "plex", "kodi", "jellyfin"]),
]
KIND_PRIORITY = ["printer", "3d_printer", "camera", "nas", "router", "media", "computer", "network_service"]


def _ports(spec: str | None, default: list[int]) -> list[int]:
    if not spec:
        return list(default)
    out: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return sorted(set(out))


def primary_ipv4() -> str | None:
    """Local address used for outbound traffic (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return None


def local_ipv4s() -> list[str]:
    addrs = set()
    ip = primary_ipv4()
    if ip:
        addrs.add(ip)
    try:
        for a in socket.gethostbyname_ex(socket.gethostname())[2]:
            addrs.add(a)
    except OSError:
        pass
    return sorted(a for a in addrs if not a.startswith("127."))


@dataclass
class Settings:
    allowed: list[ipaddress.IPv4Network] = field(default_factory=list)
    ports: list[int] = field(default_factory=lambda: list(DEFAULT_PORTS))
    ipp_ports: set[int] = field(default_factory=lambda: {631})
    raw_ports: set[int] = field(default_factory=lambda: {9100, 9101, 9102})
    timeout: float = 0.5
    concurrency: int = 256
    max_hosts: int = 1024
    netbios_port: int = names.NETBIOS_PORT
    mdns_port: int = names.MDNS_PORT

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        env = dict(os.environ if env is None else env)
        spec = env.get("NANO_NET_ALLOWED", "auto").strip() or "auto"
        allowed: list[ipaddress.IPv4Network] = []
        for part in spec.split(","):
            part = part.strip()
            if part == "auto":
                allowed.append(ipaddress.ip_network("127.0.0.0/8"))
                for a in local_ipv4s():
                    net = ipaddress.ip_network(f"{a}/24", strict=False)
                    if net.is_private:
                        allowed.append(net)
            elif part:
                allowed.append(ipaddress.ip_network(part, strict=False))
        ports = _ports(env.get("NANO_NET_PORTS"), DEFAULT_PORTS)
        ports = sorted(set(ports) | set(_ports(env.get("NANO_NET_EXTRA_PORTS"), [])))
        return cls(
            allowed=allowed,
            ports=ports,
            ipp_ports=set(_ports(env.get("NANO_NET_IPP_PORTS"), [631])),
            raw_ports=set(_ports(env.get("NANO_NET_RAW_PRINT_PORTS"), [9100, 9101, 9102])),
            timeout=float(env.get("NANO_NET_TIMEOUT", "0.5")),
            concurrency=int(env.get("NANO_NET_CONCURRENCY", "256")),
            max_hosts=int(env.get("NANO_NET_MAX_HOSTS", "1024")),
        )

    def default_targets(self) -> list[ipaddress.IPv4Network]:
        lan = [n for n in self.allowed if not n.is_loopback]
        return lan or self.allowed

    def check(self, address: str) -> ipaddress.IPv4Address:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError as e:
            raise InvalidInput(f"not an IPv4 address: {address!r}") from e
        if not any(ip in n for n in self.allowed):
            raise PermissionDenied(
                f"{ip} is outside the allowed networks {[str(n) for n in self.allowed]} (set NANO_NET_ALLOWED)"
            )
        return ip


def expand_targets(settings: Settings, targets: list[str] | None) -> list[str]:
    nets: list[ipaddress.IPv4Network] = []
    if not targets:
        nets = settings.default_targets()
    else:
        for t in targets:
            t = str(t).strip()
            try:
                net = ipaddress.ip_network(t, strict=False)
            except ValueError:
                try:
                    net = ipaddress.ip_network(socket.gethostbyname(t) + "/32")
                except OSError as e:
                    raise InvalidInput(f"cannot resolve target {t!r}") from e
            nets.append(net)
    hosts: list[str] = []
    for net in nets:
        if not any(net.subnet_of(a) for a in settings.allowed if a.version == net.version):
            raise PermissionDenied(f"{net} is outside the allowed networks {[str(n) for n in settings.allowed]}")
        count = net.num_addresses
        if len(hosts) + count > settings.max_hosts:
            raise InvalidInput(f"scan of {net} exceeds NANO_NET_MAX_HOSTS={settings.max_hosts}")
        hosts.extend(str(h) for h in (net.hosts() if count > 2 else net))
    return sorted(set(hosts), key=lambda a: tuple(int(x) for x in a.split(".")))


async def tcp_open(host: str, port: int, timeout: float) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (TimeoutError, OSError):
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except (ConnectionError, OSError):
        pass
    return True


async def tcp_banner(host: str, port: int, timeout: float, send: bytes = b"") -> str:
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (TimeoutError, OSError):
        return ""
    try:
        if send:
            writer.write(send)
            await writer.drain()
        data = await asyncio.wait_for(reader.read(512), timeout)
        return data.decode("latin-1", errors="replace").strip()
    except (TimeoutError, OSError):
        return ""
    finally:
        writer.close()


def _http_get(url: str, timeout: float, limit: int = 65536) -> dict[str, Any]:
    import ssl

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # devices use self-signed certificates; read-only GET
    req = urllib.request.Request(url, headers={"User-Agent": "nano-network/0.2", "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            body = r.read(limit)
            return {"status": r.status, "headers": dict(r.headers), "body": body.decode("utf-8", errors="replace")}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "headers": dict(e.headers or {}), "body": (e.read(limit) or b"").decode(
            "utf-8", errors="replace")}


async def http_get(url: str, timeout: float) -> dict[str, Any] | None:
    try:
        return await asyncio.to_thread(_http_get, url, timeout)
    except Exception:  # noqa: BLE001 - not an HTTP service / unreachable
        return None


def _title(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    return " ".join(m.group(1).split())[:120] if m else ""


def _keyword_kind(*texts: str) -> str | None:
    blob = " ".join(t.lower() for t in texts if t)
    for kind, words in KEYWORDS:
        if any(re.search(rf"\b{re.escape(w)}\b", blob) for w in words):
            return kind
    return None


async def ssdp_search(settings: Settings, timeout: float, st: str = "ssdp:all") -> list[dict[str, Any]]:
    """UPnP M-SEARCH; returns responders inside the allowed networks."""
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\n"
           f"MX: 1\r\nST: {st}\r\n\r\n").encode()

    def run() -> list[dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as s:
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            s.settimeout(0.2)
            try:
                s.sendto(msg, SSDP_ADDR)
            except OSError:
                return []
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    data, (addr, _) = s.recvfrom(4096)
                except TimeoutError:
                    continue
                except OSError:
                    break
                headers = {}
                for line in data.decode("latin-1").split("\r\n")[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip().lower()] = v.strip()
                found.setdefault(addr, {"address": addr, "responses": []})["responses"].append(headers)
        return list(found.values())

    results = await asyncio.to_thread(run)
    out = []
    for r in results:
        try:
            settings.check(r["address"])
        except Exception:  # noqa: BLE001
            continue
        out.append(r)
    return out


async def upnp_description(url: str, timeout: float) -> dict[str, str]:
    resp = await http_get(url, timeout)
    if not resp or resp["status"] != 200:
        return {}
    try:
        root = ElementTree.fromstring(resp["body"])
    except ElementTree.ParseError:
        return {}
    out = {}
    for el in root.iter():
        tag = el.tag.split("}")[-1]
        if tag in ("deviceType", "friendlyName", "manufacturer", "modelName", "modelNumber", "serialNumber") \
                and el.text and tag not in out:
            out[tag] = el.text.strip()
    return out


# -- identification --------------------------------------------------------------


@dataclass
class Finding:
    kind: str | None = None
    confidence: float = 0.0
    name: str = ""
    manufacturer: str = ""
    model: str = ""
    protocols: list[dict[str, Any]] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


def _split_make_model(make_model: str) -> tuple[str, str]:
    parts = make_model.split(None, 1)
    return (parts[0], parts[1]) if len(parts) == 2 else (make_model, "")


async def probe_ipp(host: str, port: int, timeout: float) -> Finding | None:
    for path in IPP_PATHS:
        uri = f"ipp://{host}:{port}{path}"
        try:
            attrs = await ipp.get_printer_attributes(uri, timeout=max(timeout, 1.0))
        except Exception:  # noqa: BLE001
            continue
        make_model = str(attrs.get("printer-make-and-model", ""))
        manufacturer, model = _split_make_model(make_model)
        formats = attrs.get("document-format-supported", [])
        state = attrs.get("printer-state")
        return Finding(
            kind="printer", confidence=0.95,
            name=str(attrs.get("printer-name") or attrs.get("printer-info") or make_model or f"IPP printer {host}"),
            manufacturer=manufacturer, model=model,
            protocols=[{"protocol": "ipp", "uri": uri, "port": port}],
            evidence=[f"IPP Get-Printer-Attributes on {uri}"],
            details={
                "state": ipp.PRINTER_STATES.get(state, state),
                "formats": formats if isinstance(formats, list) else [formats],
                "location": attrs.get("printer-location", ""),
            },
        )
    return None


async def probe_pjl(host: str, port: int, timeout: float) -> Finding | None:
    try:
        reply = await pjl.query(host, port, "INFO ID", timeout=max(timeout, 1.0))
    except (TimeoutError, OSError):
        return None
    if not reply:
        if await tcp_open(host, port, timeout):
            return Finding(kind="printer", confidence=0.6, name=f"Raw printer {host}",
                           protocols=[{"protocol": "raw", "uri": f"socket://{host}:{port}", "port": port}],
                           evidence=[f"port {port} open (JetDirect), no PJL reply"])
        return None
    manufacturer, model = _split_make_model(reply.splitlines()[0])
    return Finding(kind="printer", confidence=0.9, name=reply.splitlines()[0], manufacturer=manufacturer,
                   model=model, protocols=[{"protocol": "raw", "uri": f"socket://{host}:{port}", "port": port}],
                   evidence=[f"PJL INFO ID on port {port}: {reply.splitlines()[0]!r}"])


async def probe_http(host: str, port: int, timeout: float) -> Finding | None:
    scheme = "https" if port in TLS_PORTS else "http"
    base = f"{scheme}://{host}:{port}"
    root = await http_get(base + "/", max(timeout, 1.0))
    if root is None:
        return None
    f = Finding(protocols=[{"protocol": scheme, "uri": base + "/", "port": port}])
    server = root["headers"].get("Server", "") or root["headers"].get("server", "")
    title = _title(root["body"])
    f.evidence.append(f"HTTP {root['status']} on {base}/ server={server!r} title={title!r}")
    f.details.update({"http_server": server, "http_title": title})

    # Klipper/Moonraker and OctoPrint expose JSON APIs that identify them precisely.
    info = await http_get(base + "/printer/info", timeout)
    if info and info["status"] == 200:
        try:
            result = json.loads(info["body"]).get("result", {})
        except ValueError:
            result = {}
        if result:
            f.kind, f.confidence = "3d_printer", 0.95
            f.name = result.get("hostname") or f"Klipper printer {host}"
            f.model = result.get("software_version", "")
            f.manufacturer = "Klipper"
            f.protocols.append({"protocol": "moonraker", "uri": base, "port": port})
            f.details["state"] = result.get("state")
            f.evidence.append("Moonraker /printer/info")
            return f
    ver = await http_get(base + "/api/version", timeout)
    if ver and ver["status"] in (200, 401, 403):
        try:
            v = json.loads(ver["body"])
        except ValueError:
            v = {}
        if "octoprint" in json.dumps(v).lower() or ("api" in v and "server" in v):
            f.kind, f.confidence = "3d_printer", 0.9
            f.name = v.get("text") or f"OctoPrint {host}"
            f.manufacturer = "OctoPrint"
            f.protocols.append({"protocol": "octoprint", "uri": base, "port": port})
            f.evidence.append("OctoPrint /api/version")
            return f

    kind = _keyword_kind(title, server, root["body"][:4000])
    if kind:
        f.kind, f.confidence = kind, 0.6
        f.name = title or server
        f.evidence.append(f"keywords suggest {kind}")
    else:
        f.kind, f.confidence = "network_service", 0.3
        f.name = title or server or f"web service {host}:{port}"
    return f


async def identify_host(settings: Settings, host: str, open_ports: list[int] | None,
                        ssdp: list[dict[str, str]] | None = None, hostname: str = "") -> dict[str, Any]:
    t = settings.timeout
    ports = open_ports
    if ports is None:
        checks = await asyncio.gather(*(tcp_open(host, p, t) for p in settings.ports))
        ports = [p for p, ok in zip(settings.ports, checks, strict=True) if ok]
    findings: list[Finding] = []
    for port in ports:
        if port in settings.ipp_ports:
            f = await probe_ipp(host, port, t)
            if f:
                findings.append(f)
                continue
        if port in settings.raw_ports:
            f = await probe_pjl(host, port, t)
            if f:
                findings.append(f)
                continue
        if port == 22:
            banner = await tcp_banner(host, port, t)
            if banner.startswith("SSH-"):
                findings.append(Finding(kind="computer", confidence=0.5, name=f"SSH host {host}",
                                        protocols=[{"protocol": "ssh", "uri": f"ssh://{host}:22", "port": 22}],
                                        evidence=[f"SSH banner {banner[:60]!r}"]))
            continue
        if port == 554:
            findings.append(Finding(kind="camera", confidence=0.5, name=f"RTSP device {host}",
                                    protocols=[{"protocol": "rtsp", "uri": f"rtsp://{host}:554/", "port": 554}],
                                    evidence=["RTSP port 554 open"]))
            continue
        if port == 445:
            findings.append(Finding(kind="computer", confidence=0.4, name=f"SMB host {host}",
                                    protocols=[{"protocol": "smb", "uri": f"smb://{host}/", "port": 445}],
                                    evidence=["SMB port 445 open"]))
            continue
        if port == 1883:
            findings.append(Finding(kind="network_service", confidence=0.4, name=f"MQTT broker {host}",
                                    protocols=[{"protocol": "mqtt", "uri": f"mqtt://{host}:1883", "port": 1883}],
                                    evidence=["MQTT port 1883 open"]))
            continue
        f = await probe_http(host, port, t)
        if f:
            findings.append(f)
    for resp in ssdp or []:
        loc = resp.get("location")
        if loc:
            try:  # only follow description URLs that stay inside the allowed networks
                settings.check(urllib.parse.urlparse(loc).hostname or "")
            except Exception:  # noqa: BLE001
                loc = None
        desc = await upnp_description(loc, max(t, 1.0)) if loc else {}
        kind = "printer" if "printer" in desc.get("deviceType", "").lower() else _keyword_kind(
            desc.get("deviceType", ""), desc.get("friendlyName", ""), desc.get("manufacturer", ""),
            resp.get("server", ""))
        findings.append(Finding(kind=kind, confidence=0.7 if kind else 0.2, name=desc.get("friendlyName", ""),
                                manufacturer=desc.get("manufacturer", ""), model=desc.get("modelName", ""),
                                protocols=[{"protocol": "upnp", "uri": loc}] if loc else [],
                                evidence=[f"SSDP {resp.get('st', '')} {resp.get('server', '')}".strip()]))
    return merge_findings(host, ports, findings, hostname)


def merge_findings(host: str, ports: list[int], findings: list[Finding], hostname: str = "") -> dict[str, Any]:
    known = [f for f in findings if f.kind]
    known.sort(key=lambda f: (KIND_PRIORITY.index(f.kind) if f.kind in KIND_PRIORITY else 99, -f.confidence))
    best = known[0] if known else Finding(kind="unknown", confidence=0.1)
    name = best.name or next((f.name for f in findings if f.name), "") or f"device {host}"
    if hostname and name.endswith(host):  # "SSH host 10.0.0.4" says less
        name = hostname
    protocols, seen = [], set()
    for f in sorted(findings, key=lambda f: f is not best):
        for p in f.protocols:
            if p.get("uri") and p["uri"] not in seen:
                seen.add(p["uri"])
                protocols.append(p)
    details: dict[str, Any] = {}
    for f in reversed(findings):
        details.update({k: v for k, v in f.details.items() if v not in (None, "", [])})
    kind = best.kind or "unknown"
    capabilities = []
    if kind == "printer":
        capabilities.append("print")
    if kind == "3d_printer":
        capabilities.append("print_3d")
    return {
        "key": f"net-{host}",
        "title": name,
        "kind": kind,
        "name": name,
        "manufacturer": best.manufacturer or next((f.manufacturer for f in findings if f.manufacturer), ""),
        "model": best.model or next((f.model for f in findings if f.model), ""),
        "address": host,
        **({"hostname": hostname} if hostname else {}),
        "open_ports": ports,
        "protocols": protocols,
        "capabilities": capabilities,
        "confidence": round(best.confidence, 2),
        "evidence": [e for f in findings for e in f.evidence],
        "last_seen": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "discovered_by": "network.identify",
        "tags": sorted({kind, *[p["protocol"] for p in protocols]}),
        **details,
    }


# -- daemon ------------------------------------------------------------------------


def build_daemon(settings: Settings | None = None, **daemon_kwargs: Any) -> ToolDaemon:
    d = ToolDaemon("network", version="0.2.0", **daemon_kwargs)
    cfg = settings or Settings.from_env()

    @d.operation(
        "interfaces",
        description="This host's IPv4 addresses and the networks Nano is allowed to scan.",
        input_schema={"type": "object", "properties": {}},
    )
    async def interfaces(ctx: TaskContext, args: dict) -> dict:
        return {
            "hostname": socket.gethostname(),
            "addresses": local_ipv4s(),
            "primary": primary_ipv4(),
            "allowed_networks": [str(n) for n in cfg.allowed],
            "default_scan": [str(n) for n in cfg.default_targets()],
            "ports": cfg.ports,
        }

    @d.operation(
        "discover",
        description="Scan the network: which hosts are there, with their host names, hardware addresses and open ports. "
                    "Read-only. To find out what kind of device each one is, feed the result to identify.",
        input_schema={
            "type": "object",
            "properties": {
                "targets": {"type": "array", "items": {"type": S},
                            "description": "CIDRs or addresses; default: this host's local network"},
                "ports": {"type": "array", "items": {"type": "integer"}},
                "ssdp": {"type": "boolean", "description": "also send a UPnP/SSDP search (default true)"},
                "timeout_s": {"type": "number"},
            },
        },
        long_running=True,
    )
    async def discover(ctx: TaskContext, args: dict) -> dict:
        hosts = expand_targets(cfg, args.get("targets"))
        ports = [int(p) for p in (args.get("ports") or cfg.ports)]
        timeout = float(args.get("timeout_s") or cfg.timeout)
        sem = asyncio.Semaphore(cfg.concurrency)
        found: dict[str, list[int]] = {}
        total = len(hosts) * len(ports)
        done = 0

        async def probe(h: str, p: int) -> None:
            nonlocal done
            async with sem:
                if await tcp_open(h, p, timeout):
                    found.setdefault(h, []).append(p)
                done += 1
                if done % 256 == 0:
                    ctx.progress(done / max(total, 1), f"probed {done}/{total}")

        ssdp_task = asyncio.create_task(ssdp_search(cfg, max(1.5, timeout * 3))) if args.get("ssdp", True) else None
        await asyncio.gather(*(probe(h, p) for h in hosts for p in ports))
        ssdp_hits = await ssdp_task if ssdp_task else []
        ssdp_by_addr = {r["address"]: r["responses"] for r in ssdp_hits}
        out = []
        # Probing made the system look up every address, so hosts without an open port are known too.
        macs = await asyncio.to_thread(names.neighbours)
        live = set(found) | set(ssdp_by_addr) | (macs.keys() & set(hosts))
        ctx.progress(1.0, f"asking {len(live)} hosts for their names")
        named = await names.names(sorted(live), max(1.5, timeout * 2), cfg.netbios_port, cfg.mdns_port)
        own = set(local_ipv4s())
        for h in sorted(live, key=lambda a: tuple(int(x) for x in a.split("."))):
            entry: dict[str, Any] = {"address": h, "open_ports": sorted(found.get(h, []))}
            if h in ssdp_by_addr:
                entry["ssdp"] = ssdp_by_addr[h]
            if said := named.get(h, {}):
                entry["hostname"] = said.get("dns") or said.get("mdns") or said["netbios"]
                if len({n.partition(".")[0].lower() for n in said.values()}) > 1:
                    entry["names"] = said  # they disagree
            if h in own:
                entry["this_machine"] = True
            if h in macs:
                entry["mac"] = macs[h]
            out.append(entry)
        return {"hosts": out, "scanned": len(hosts), "ports": ports, "count": len(out)}

    @d.operation(
        "identify",
        description="Identify what hosts are (printer, 3d_printer, camera, nas, router, computer, ...) by "
                    "querying their services. Pass discover's hosts, or addresses. Returns device entries "
                    "ready for memory.remember_many(category=\"devices\", entries=...).",
        input_schema={
            "type": "object",
            "properties": {
                "hosts": {"type": "array", "description": "discover output hosts, or address strings"},
                "addresses": {"type": "array", "items": {"type": S}},
            },
        },
        long_running=True,
    )
    async def identify(ctx: TaskContext, args: dict) -> dict:
        targets: list[tuple[str, list[int] | None, list | None, str]] = []
        for h in list(args.get("hosts") or []) + list(args.get("addresses") or []):
            if isinstance(h, str):
                targets.append((h, None, None, ""))
            elif isinstance(h, dict) and h.get("address"):
                targets.append((h["address"], [int(p) for p in h.get("open_ports", [])] or None, h.get("ssdp"),
                                names.clean(str(h.get("hostname") or ""))))
        if not targets:
            return {"devices": [], "count": 0}
        for addr, *_ in targets:
            cfg.check(addr)
        devices = []
        for i, (addr, ports, ssdp, hostname) in enumerate(targets):
            devices.append(await identify_host(cfg, addr, ports, ssdp, hostname))
            ctx.progress((i + 1) / len(targets), f"identified {addr}")
        devices.sort(key=lambda dv: (KIND_PRIORITY.index(dv["kind"]) if dv["kind"] in KIND_PRIORITY else 99,
                                     dv["address"]))
        summary: dict[str, int] = {}
        for dv in devices:
            summary[dv["kind"]] = summary.get(dv["kind"], 0) + 1
        return {"devices": devices, "count": len(devices), "by_kind": summary}

    @d.operation(
        "query",
        description="One read-only query against an allowed host: http (GET path), tcp (banner), "
                    "dns (resolve or reverse), ipp (printer attributes), pjl (INFO ID/STATUS/CONFIG), "
                    "ssdp (search).",
        input_schema={
            "type": "object", "required": ["protocol"],
            "properties": {
                "protocol": {"type": S, "enum": ["http", "https", "tcp", "dns", "ipp", "pjl", "ssdp"]},
                "address": {"type": S, "description": "IPv4 address (or hostname for dns)"},
                "port": {"type": "integer"},
                "path": {"type": S, "description": "http path or IPP resource path"},
                "command": {"type": S, "description": "pjl: ID, STATUS, CONFIG, VARIABLES; ssdp: search target"},
            },
        },
    )
    async def query(ctx: TaskContext, args: dict) -> dict:
        proto = args["protocol"]
        addr = args.get("address", "")
        t = max(cfg.timeout, 1.0)
        if proto == "ssdp":
            return {"responders": await ssdp_search(cfg, 2.0, args.get("command") or "ssdp:all")}
        if proto == "dns":
            if not addr:
                raise InvalidInput("dns needs an address or hostname")
            try:
                ipaddress.ip_address(addr)
                name, aliases, _ = await asyncio.to_thread(socket.gethostbyaddr, addr)
                return {"address": addr, "hostname": name, "aliases": aliases}
            except ValueError:
                _, _, ips = await asyncio.to_thread(socket.gethostbyname_ex, addr)
                return {"hostname": addr, "addresses": ips}
            except OSError as e:
                return {"address": addr, "error": str(e)}
        cfg.check(addr)
        port = args.get("port")
        if proto in ("http", "https"):
            port = port or (443 if proto == "https" else 80)
            path = args.get("path") or "/"
            if not path.startswith("/"):
                raise InvalidInput("path must start with '/'")
            resp = await http_get(f"{proto}://{addr}:{port}{path}", t)
            if resp is None:
                return {"reachable": False}
            return {"reachable": True, "status": resp["status"], "headers": resp["headers"],
                    "title": _title(resp["body"]), "body": resp["body"][:16384]}
        if proto == "tcp":
            if not port:
                raise InvalidInput("tcp needs a port")
            is_open = await tcp_open(addr, int(port), t)
            return {"open": is_open, "banner": await tcp_banner(addr, int(port), t) if is_open else ""}
        if proto == "ipp":
            uri = f"ipp://{addr}:{port or 631}{args.get('path') or '/ipp/print'}"
            try:
                return {"uri": uri, "attributes": await ipp.get_printer_attributes(uri, timeout=t)}
            except Exception as e:  # noqa: BLE001
                return {"uri": uri, "error": str(e)}
        if proto == "pjl":
            cmd = (args.get("command") or "ID").upper()
            if cmd not in ("ID", "STATUS", "CONFIG", "VARIABLES", "FILESYS"):
                raise InvalidInput("pjl command must be one of ID, STATUS, CONFIG, VARIABLES, FILESYS")
            return {"reply": await pjl.query(addr, int(port or 9100), f"INFO {cmd}", timeout=t)}
        raise InvalidInput(f"unsupported protocol {proto!r}")

    return d


def main() -> None:
    build_daemon().main()
