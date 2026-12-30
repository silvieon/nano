"""Names and hardware addresses of hosts on the local network, without special rights.

A home router rarely puts every machine into DNS, so the machines are asked
themselves: mDNS (Linux with Avahi, macOS, printers, phones) and NetBIOS
(Windows, Samba, NAS). The operating system's neighbour table has everything
that answered ARP while it was probed, also hosts whose ports are all closed.

What a host says about itself is a claim. Only characters that can be in a
host name are kept.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import os
import re
import secrets
import socket
import struct
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

NETBIOS_PORT, MDNS_PORT = 137, 5353
MDNS_GROUP = "224.0.0.251"
_NAME_RE = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9._-]{0,251}[A-Za-z0-9_])?")


def clean(name: str) -> str:
    name = name.strip().rstrip(".")
    return name if _NAME_RE.fullmatch(name) else ""


# -- NetBIOS (RFC 1002, node status) ---------------------------------------------------

_ANY_NAME = b"\x20CK" + b"A" * 30 + b"\x00"  # "*", encoded


def netbios_query(ident: int) -> bytes:
    return struct.pack(">6H", ident, 0, 1, 0, 0, 0) + _ANY_NAME + struct.pack(">2H", 0x21, 1)


def netbios_name(data: bytes) -> str:
    """The computer name in a node status reply; "" if there is none."""
    try:
        at = 12
        at = at + 2 if data[at] & 0xC0 else data.index(b"\0", at) + 1
        at += 10  # type, class, ttl, length
        for i in range(data[at]):
            raw = data[at + 1 + i * 18:at + 19 + i * 18]
            if len(raw) == 18 and raw[15] == 0 and not raw[16] & 0x80:  # suffix 0 and unique: the workstation
                return clean(raw[:15].decode("ascii", "ignore").rstrip(" \0"))
    except (IndexError, ValueError):
        pass
    return ""


# -- mDNS (RFC 6762, reverse lookup) ---------------------------------------------------


def _reverse(address: str) -> str:
    return ".".join(reversed(address.split("."))) + ".in-addr.arpa"


def mdns_query(address: str, ident: int) -> bytes:
    name = b"".join(bytes([len(p)]) + p.encode() for p in _reverse(address).split(".")) + b"\0"
    return struct.pack(">6H", ident, 0, 1, 0, 0, 0) + name + struct.pack(">2H", 12, 1)


def _dns_name(data: bytes, at: int) -> tuple[str, int]:
    labels, end = [], 0
    for _ in range(64):  # a message can point at itself
        size = data[at]
        if size & 0xC0 == 0xC0:
            end = end or at + 2
            at = (size & 0x3F) << 8 | data[at + 1]
        elif size == 0:
            return ".".join(labels), end or at + 1
        else:
            labels.append(data[at + 1:at + 1 + size].decode("utf-8", "replace"))
            at += size + 1
    raise ValueError("endless name")


def mdns_names(data: bytes) -> dict[str, str]:
    """{address: name} from the reverse lookups answered in ``data``."""
    found: dict[str, str] = {}
    try:
        _, flags, questions, *records = struct.unpack(">6H", data[:12])
        if not flags & 0x8000:
            return {}
        at = 12
        for _ in range(questions):
            at = _dns_name(data, at)[1] + 4
        for _ in range(min(sum(records), 200)):
            owner, at = _dns_name(data, at)
            kind, _, _, size = struct.unpack(">2HIH", data[at:at + 10])
            at += 10
            if kind == 12 and owner.lower().endswith(".in-addr.arpa"):
                address = ".".join(reversed(owner.split(".")[:4]))
                if name := clean(_dns_name(data, at)[0]):
                    found[address] = name
            at += size
    except (IndexError, ValueError, struct.error):
        pass
    return found


# -- asking ------------------------------------------------------------------------------


class _Replies(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.got: list[tuple[bytes, str]] = []

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        if len(self.got) < 5_000:
            self.got.append((data, addr[0]))

    def error_received(self, exc: Exception) -> None:  # "port unreachable": this host does not speak it
        pass


async def _ask(messages: list[tuple[bytes, tuple[str, int]]], timeout: float) -> list[tuple[bytes, str]]:
    try:
        transport, replies = await asyncio.get_running_loop().create_datagram_endpoint(
            _Replies, local_addr=("0.0.0.0", 0))
    except OSError:
        return []
    try:
        for attempt in range(2):  # datagrams get lost
            for i, (message, to) in enumerate(messages):
                with contextlib.suppress(OSError):
                    transport.sendto(message, to)
                if i % 32 == 31:
                    await asyncio.sleep(0.01)
            await asyncio.sleep(timeout / 2)
            del attempt
        return replies.got
    finally:
        transport.close()


async def ask_netbios(addresses: list[str], timeout: float, port: int = NETBIOS_PORT) -> dict[str, str]:
    wanted = set(addresses)
    got = await _ask([(netbios_query(secrets.randbits(16)), (a, port)) for a in addresses], timeout)
    return {a: name for data, a in got if a in wanted and (name := netbios_name(data))}


async def ask_mdns(addresses: list[str], timeout: float, port: int = MDNS_PORT) -> dict[str, str]:
    """Each host is asked for its own name, directly and through the group."""
    out: dict[str, str] = {}
    messages = []
    for a in addresses:
        query = mdns_query(a, secrets.randbits(16))
        messages.append((query, (a, port)))
        if not ipaddress.ip_address(a).is_loopback:
            messages.append((query, (MDNS_GROUP, port)))
    for data, sender in await _ask(messages, timeout):
        if sender in addresses and (name := mdns_names(data).get(sender)):  # only about itself
            out[sender] = name
    return out


async def ask_dns(addresses: list[str], timeout: float) -> dict[str, str]:
    """The system's own lookup. It can block for seconds, so slow answers are not waited for."""
    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(max_workers=32, thread_name_prefix="names")
    try:
        work = {a: loop.run_in_executor(pool, socket.gethostbyaddr, a) for a in addresses}
        if not work:
            return {}
        done, waiting = await asyncio.wait(work.values(), timeout=timeout)
        for f in waiting:
            f.cancel()
            f.add_done_callback(lambda f: f.cancelled() or f.exception())
        return {a: name for a, f in work.items() if f in done and not f.exception() and (name := clean(f.result()[0]))}
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


async def names(addresses: list[str], timeout: float, netbios_port: int = NETBIOS_PORT,
                mdns_port: int = MDNS_PORT) -> dict[str, dict[str, str]]:
    """{address: {source: name}} with the sources dns, mdns and netbios."""
    asked = await asyncio.gather(ask_dns(addresses, max(timeout, 3.0)), ask_mdns(addresses, timeout, mdns_port),
                                 ask_netbios(addresses, timeout, netbios_port))
    out: dict[str, dict[str, str]] = {}
    for source, found in zip(("dns", "mdns", "netbios"), asked, strict=True):
        for address, name in found.items():
            if name != address:
                out.setdefault(address, {})[source] = name
    return out


# -- neighbour table ---------------------------------------------------------------------

_ARP_RE = re.compile(r"(\d{1,3}(?:\.\d{1,3}){3})\s+((?:[0-9a-f]{2}-){5}[0-9a-f]{2})\b", re.I)


def parse_neighbours(text: str) -> dict[str, str]:
    """{address: MAC} from /proc/net/arp or Windows' ``arp -a``."""
    out = {}
    if text.startswith("IP address"):
        for line in text.splitlines()[1:]:
            f = line.split()
            if len(f) >= 4 and int(f[2], 16) & 2:  # complete
                out[f[0]] = f[3]
    else:
        out = {m[1]: m[2].replace("-", ":") for m in _ARP_RE.finditer(text)}
    return {a: mac.lower() for a, mac in out.items()
            if mac.lower() not in ("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff") and not int(mac[:2], 16) & 1}


def neighbours() -> dict[str, str]:
    try:
        if os.name == "nt":
            arp = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "arp.exe"
            text = subprocess.run([str(arp), "-a"], capture_output=True, timeout=10, stdin=subprocess.DEVNULL,
                                  creationflags=subprocess.CREATE_NO_WINDOW).stdout.decode("ascii", "replace")
        else:
            text = Path("/proc/net/arp").read_text(encoding="ascii")
        return parse_neighbours(text)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
