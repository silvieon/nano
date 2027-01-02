"""Nano printing daemon: print documents on network printers.

Printers are addressed by URI, as found by ``network.identify`` and stored
in memory (category ``devices``):

    ipp://host:631/ipp/print     IPP (most network printers, CUPS, AirPrint)
    ipps://host:631/ipp/print    IPP over TLS
    socket://host:9100           raw / JetDirect (PJL-wrapped)

``print`` has physical effects: it is marked ``x-nano-effects: physical``, so
the orchestrator asks the user to confirm a printer before its first use.
Jobs for one printer run one at a time (``exclusive`` per printer URI).

Configuration: ``NANO_PRINT_ALLOWED`` (CIDRs; default: loopback and private
networks) limits which printers may be used.
"""

from __future__ import annotations

import base64
import ipaddress
import os
import socket
from typing import Any
from urllib.parse import urlparse

from nano_daemon import InvalidInput, PermissionDenied, TaskContext, ToolDaemon, Unavailable
from nano_daemon.protocols import ipp, pjl

S = "string"
PRIVATE = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                                              "169.254.0.0/16")]


def allowed_networks(env: dict[str, str] | None = None) -> list[ipaddress.IPv4Network]:
    env = dict(os.environ if env is None else env)
    spec = env.get("NANO_PRINT_ALLOWED", "").strip()
    if not spec:
        return list(PRIVATE)
    return [ipaddress.ip_network(p.strip(), strict=False) for p in spec.split(",") if p.strip()]


def parse_printer(uri: str, allowed: list[ipaddress.IPv4Network]) -> tuple[str, str, int]:
    u = urlparse(uri)
    if u.scheme not in ("ipp", "ipps", "socket"):
        raise InvalidInput(f"unsupported printer URI {uri!r}: use ipp://, ipps:// or socket://")
    if not u.hostname:
        raise InvalidInput(f"printer URI {uri!r} has no host")
    try:
        ip = ipaddress.ip_address(socket.gethostbyname(u.hostname))
    except OSError as e:
        raise Unavailable(f"cannot resolve printer host {u.hostname!r}") from e
    if not any(ip in n for n in allowed):
        raise PermissionDenied(f"printer {ip} is outside the allowed networks (NANO_PRINT_ALLOWED)")
    port = u.port or (9100 if u.scheme == "socket" else 631)
    return u.scheme, u.hostname, port


def document_bytes(args: dict[str, Any]) -> tuple[bytes, str]:
    fmt = args.get("document_format") or ""
    if args.get("content") is not None:
        content = args["content"]
        if not isinstance(content, str):
            raise InvalidInput("content must be text; use data_base64 for binary documents")
        return content.encode("utf-8"), fmt or "text/plain"
    if args.get("data_base64"):
        try:
            return base64.b64decode(args["data_base64"], validate=True), fmt or "application/octet-stream"
        except ValueError as e:
            raise InvalidInput("data_base64 is not valid base64") from e
    raise InvalidInput("provide content (text) or data_base64")


def build_daemon(**daemon_kwargs: Any) -> ToolDaemon:
    d = ToolDaemon("printing", version="0.2.0", **daemon_kwargs)
    allowed = allowed_networks()

    @d.operation(
        "status",
        description="Printer state and capabilities (IPP attributes or PJL status).",
        input_schema={"type": "object", "required": ["printer"],
                      "properties": {"printer": {"type": S, "description": "printer URI from memory/identify",
                                                 "x-nano-uri-schemes": ["ipp", "ipps", "socket"]}}},
        object_key_argument="printer",
    )
    async def status(ctx: TaskContext, args: dict) -> dict:
        scheme, host, port = parse_printer(args["printer"], allowed)
        try:
            if scheme == "socket":
                return {"printer": args["printer"], "protocol": "raw",
                        "id": await pjl.query(host, port, "INFO ID"),
                        "status": await pjl.query(host, port, "INFO STATUS")}
            attrs = await ipp.get_printer_attributes(args["printer"])
        except (OSError, TimeoutError, ValueError) as e:
            raise Unavailable(f"printer not reachable: {e}") from e
        state = attrs.get("printer-state")
        formats = attrs.get("document-format-supported", [])
        return {
            "printer": args["printer"], "protocol": "ipp",
            "name": attrs.get("printer-name"), "make_and_model": attrs.get("printer-make-and-model"),
            "state": ipp.PRINTER_STATES.get(state, state),
            "state_message": attrs.get("printer-state-message", ""),
            "accepting_jobs": attrs.get("printer-is-accepting-jobs"),
            "formats": formats if isinstance(formats, list) else [formats],
        }

    @d.operation(
        "print",
        description="Print a document on a printer. Text goes in content; binary (PDF, PostScript, PCL) "
                    "in data_base64 with document_format. Physical effect: needs a confirmed printer.",
        input_schema={
            "type": "object", "required": ["printer"],
            "x-nano-effects": "physical",
            "properties": {
                "printer": {"type": S, "description": "printer URI (ipp://, ipps://, socket://)",
                            "x-nano-uri-schemes": ["ipp", "ipps", "socket"]},
                "content": {"type": S, "description": "text to print"},
                "data_base64": {"type": S},
                "document_format": {"type": S, "description": "MIME type, e.g. text/plain, application/pdf"},
                "job_name": {"type": S},
                "copies": {"type": "integer"},
            },
        },
        object_key_argument="printer",
        exclusive=True,
    )
    async def print_(ctx: TaskContext, args: dict) -> dict:
        scheme, host, port = parse_printer(args["printer"], allowed)
        data, fmt = document_bytes(args)
        copies = int(args.get("copies") or 1)
        if not 1 <= copies <= 99:
            raise InvalidInput("copies must be between 1 and 99")
        job_name = args.get("job_name") or "nano"
        ctx.progress(0.1, f"sending {len(data)} bytes to {args['printer']}")
        try:
            if scheme == "socket":
                sent = 0
                for _ in range(copies):
                    sent += await pjl.send(host, port, data, job_name=job_name)
                result: dict[str, Any] = {"protocol": "raw", "bytes_sent": sent, "job_state": "sent"}
            else:
                result = {"protocol": "ipp", "bytes_sent": len(data),
                          **await ipp.print_job(args["printer"], data, document_format=fmt,
                                                job_name=job_name, copies=copies)}
        except (OSError, TimeoutError) as e:
            raise Unavailable(f"printer not reachable: {e}") from e
        except ValueError as e:
            raise InvalidInput(str(e)) from e
        ctx.progress(1.0, "sent")
        return {"printer": args["printer"], "document_format": fmt, "copies": copies, "job_name": job_name,
                **result}

    return d


def main() -> None:
    build_daemon().main()
