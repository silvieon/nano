"""Which addresses count as the public internet (for SSRF guards)."""

from __future__ import annotations

import ipaddress

_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def unwrap(ip: ipaddress._BaseAddress) -> ipaddress._BaseAddress:
    """The IPv4 address inside an IPv6 form of it (``::ffff:127.0.0.1`` reaches 127.0.0.1)."""
    if ip.version == 6:
        inner = ip.ipv4_mapped or ip.sixtofour or (
            ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF) if ip in _NAT64 else None)
        return inner or ip
    return ip


def is_public(ip: ipaddress._BaseAddress) -> bool:
    ip = unwrap(ip)
    return ip.is_global and not ip.is_multicast
