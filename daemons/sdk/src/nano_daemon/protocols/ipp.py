"""Minimal IPP/1.1–2.0 codec (RFC 8010/8011) over HTTP.

Enough for device identification (Get-Printer-Attributes) and printing
(Print-Job, Get-Job-Attributes) without third-party dependencies. Used by
the network daemon (identify) and the printing daemon.
"""

from __future__ import annotations

import asyncio
import struct
import urllib.request
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

# Operations
PRINT_JOB = 0x0002
GET_JOB_ATTRIBUTES = 0x0009
GET_PRINTER_ATTRIBUTES = 0x000B

# Delimiter tags
OPERATION_ATTRS = 0x01
JOB_ATTRS = 0x02
END = 0x03
PRINTER_ATTRS = 0x04
UNSUPPORTED_ATTRS = 0x05

# Value tags
INTEGER = 0x21
BOOLEAN = 0x22
ENUM = 0x23
OCTET_STRING = 0x30
DATETIME = 0x31
RESOLUTION = 0x32
RANGE = 0x33
TEXT = 0x41
NAME = 0x42
KEYWORD = 0x44
URI = 0x45
CHARSET = 0x47
NATURAL_LANGUAGE = 0x48
MIME_TYPE = 0x49
MEMBER_NAME = 0x4A
BEG_COLLECTION = 0x34
END_COLLECTION = 0x37

PRINTER_STATES = {3: "idle", 4: "processing", 5: "stopped"}
JOB_STATES = {3: "pending", 4: "pending-held", 5: "processing", 6: "processing-stopped",
              7: "canceled", 8: "aborted", 9: "completed"}

STATUS_OK_MAX = 0x00FF


@dataclass
class Message:
    """An IPP request or response."""

    version: tuple[int, int] = (2, 0)
    code: int = 0  # operation-id (request) or status-code (response)
    request_id: int = 1
    # (group tag, [(name, value tag, [values])]) in wire order
    groups: list[tuple[int, list[tuple[str, int, list[Any]]]]] = field(default_factory=list)
    data: bytes = b""

    def group(self, tag: int) -> dict[str, Any]:
        """First group with ``tag`` as {name: value or [values]}."""
        for gtag, attrs in self.groups:
            if gtag == tag:
                return {name: vals[0] if len(vals) == 1 else vals for name, _, vals in attrs}
        return {}

    @property
    def ok(self) -> bool:
        return self.code <= STATUS_OK_MAX


def _encode_value(tag: int, value: Any) -> bytes:
    if tag in (INTEGER, ENUM):
        return struct.pack(">i", int(value))
    if tag == BOOLEAN:
        return b"\x01" if value else b"\x00"
    if isinstance(value, bytes):
        return value
    return str(value).encode("utf-8")


def encode(msg: Message) -> bytes:
    out = bytearray(struct.pack(">bbhi", msg.version[0], msg.version[1], msg.code, msg.request_id))
    for gtag, attrs in msg.groups:
        out.append(gtag)
        for name, vtag, values in attrs:
            for i, v in enumerate(values):
                n = name.encode() if i == 0 else b""
                raw = _encode_value(vtag, v)
                out += struct.pack(">bh", vtag, len(n)) + n + struct.pack(">h", len(raw)) + raw
    out.append(END)
    return bytes(out) + msg.data


def _decode_value(tag: int, raw: bytes) -> Any:
    if tag in (INTEGER, ENUM) and len(raw) == 4:
        return struct.unpack(">i", raw)[0]
    if tag == BOOLEAN and len(raw) == 1:
        return raw != b"\x00"
    if tag == RANGE and len(raw) == 8:
        return list(struct.unpack(">ii", raw))
    if tag == RESOLUTION and len(raw) == 9:
        x, y, unit = struct.unpack(">iib", raw)
        return f"{x}x{y}{'dpi' if unit == 3 else 'dpcm'}"
    if tag in (OCTET_STRING, DATETIME):
        return raw.hex()
    return raw.decode("utf-8", errors="replace")


def decode(data: bytes) -> Message:
    if len(data) < 9:
        raise ValueError("IPP message too short")
    major, minor, code, request_id = struct.unpack(">bbhi", data[:8])
    msg = Message(version=(major, minor), code=code, request_id=request_id)
    i = 8
    attrs: list[tuple[str, int, list[Any]]] | None = None
    depth = 0
    while i < len(data):
        tag = data[i]
        i += 1
        if tag == END:
            msg.data = data[i:]
            return msg
        if tag < 0x10:  # delimiter: new group
            attrs = []
            msg.groups.append((tag, attrs))
            continue
        if i + 2 > len(data):
            break
        (nlen,) = struct.unpack(">h", data[i:i + 2])
        i += 2
        name = data[i:i + nlen].decode("utf-8", errors="replace")
        i += nlen
        (vlen,) = struct.unpack(">h", data[i:i + 2])
        i += 2
        raw = data[i:i + vlen]
        i += vlen
        if tag == BEG_COLLECTION:
            depth += 1
            continue
        if tag == END_COLLECTION:
            depth = max(0, depth - 1)
            continue
        if depth or attrs is None:
            continue  # collection members are not needed here
        value = _decode_value(tag, raw)
        if nlen == 0 and attrs:
            attrs[-1][2].append(value)  # additional value of the previous attribute
        else:
            attrs.append((name, tag, [value]))
    raise ValueError("IPP message missing end-of-attributes tag")


def operation_attrs(printer_uri: str, user: str = "nano") -> list[tuple[str, int, list[Any]]]:
    return [
        ("attributes-charset", CHARSET, ["utf-8"]),
        ("attributes-natural-language", NATURAL_LANGUAGE, ["en"]),
        ("printer-uri", URI, [printer_uri]),
        ("requesting-user-name", NAME, [user]),
    ]


def http_url(printer_uri: str) -> str:
    """ipp://host:port/path → http://host:port/path (ipps → https)."""
    u = urlparse(printer_uri)
    scheme = {"ipp": "http", "ipps": "https"}.get(u.scheme, u.scheme)
    port = u.port or (631 if u.scheme in ("ipp", "ipps") else None)
    netloc = f"{u.hostname}:{port}" if port else u.hostname
    return f"{scheme}://{netloc}{u.path or '/'}"


def _post(url: str, body: bytes, timeout: float) -> bytes:
    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/ipp"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        ctype = r.headers.get("Content-Type", "")
        payload = r.read()
    if "application/ipp" not in ctype:
        raise ValueError(f"not an IPP endpoint (Content-Type {ctype or 'missing'})")
    return payload


async def request(printer_uri: str, msg: Message, timeout: float = 5.0) -> Message:
    raw = await asyncio.to_thread(_post, http_url(printer_uri), encode(msg), timeout)
    return decode(raw)


async def get_printer_attributes(printer_uri: str, timeout: float = 5.0) -> dict[str, Any]:
    attrs = operation_attrs(printer_uri) + [("requested-attributes", KEYWORD, ["all"])]
    resp = await request(printer_uri, Message(code=GET_PRINTER_ATTRIBUTES, groups=[(OPERATION_ATTRS, attrs)]),
                         timeout)
    if not resp.ok:
        raise ValueError(f"Get-Printer-Attributes failed with status 0x{resp.code:04x}")
    return resp.group(PRINTER_ATTRS)


async def print_job(
    printer_uri: str, document: bytes, *, document_format: str = "application/octet-stream",
    job_name: str = "nano", copies: int = 1, timeout: float = 30.0,
) -> dict[str, Any]:
    op = operation_attrs(printer_uri) + [
        ("job-name", NAME, [job_name]),
        ("document-format", MIME_TYPE, [document_format]),
    ]
    groups = [(OPERATION_ATTRS, op)]
    if copies != 1:
        groups.append((JOB_ATTRS, [("copies", INTEGER, [copies])]))
    resp = await request(printer_uri, Message(code=PRINT_JOB, groups=groups, data=document), timeout)
    if not resp.ok:
        status = resp.group(OPERATION_ATTRS).get("status-message", "")
        raise ValueError(f"Print-Job failed with status 0x{resp.code:04x} {status}".strip())
    job = resp.group(JOB_ATTRS)
    state = job.get("job-state")
    return {
        "job_id": job.get("job-id"),
        "job_uri": job.get("job-uri"),
        "job_state": JOB_STATES.get(state, state),
    }
