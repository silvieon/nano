"""Host names on the local network: mDNS and NetBIOS replies, the neighbour table, and the scan that uses them."""

from __future__ import annotations

import random
import socket
import struct
import threading

import pytest
from dummy_devices import network_env, start_lan
from nano_network import names
from nano_network.daemon import Settings, build_daemon

from nano_daemon.testing import running


def netbios_reply(query: bytes, *entries: tuple[str, int, int]) -> bytes:
    body = b"".join(n.ljust(15).encode() + bytes([suffix]) + struct.pack(">H", flags) for n, suffix, flags in entries)
    return (query[:2] + struct.pack(">5H", 0x8400, 0, 1, 0, 0) + names._ANY_NAME + struct.pack(">2HIH", 0x21, 1, 0, len(body) + 1)
            + bytes([len(entries)]) + body)


def mdns_reply(query: bytes, name: str) -> bytes:
    target = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\0"
    return (query[:2] + struct.pack(">5H", 0x8400, 1, 1, 0, 0) + query[12:] + b"\xc0\x0c"  # the owner points at the question
            + struct.pack(">2HIH", 12, 1, 120, len(target)) + target)


def test_netbios_takes_the_computer_and_not_the_workgroup():
    reply = netbios_reply(names.netbios_query(7), ("WORKGROUP", 0, 0x8400), ("FILES", 0x20, 0x0400), ("NAS-01", 0, 0x0400))
    assert names.netbios_name(reply) == "NAS-01"
    for broken in (b"", reply[:20], reply[:60], b"\xff" * 80):
        assert names.netbios_name(broken) == ""


def test_mdns_answers_are_read_and_loops_end():
    query = names.mdns_query("10.0.0.4", 1)
    assert names.mdns_names(mdns_reply(query, "pi.local")) == {"10.0.0.4": "pi.local"}
    assert names.mdns_names(mdns_reply(query, "a b\n(confirm.local")) == {}, "not a host name"
    assert names.mdns_names(query) == {}, "a question is not an answer"
    for broken in (b"", struct.pack(">6H", 1, 0x8400, 1, 1, 0, 0) + b"\xc0\x0c", mdns_reply(query, "pi.local")[:-4]):
        assert names.mdns_names(broken) == {}


def test_neighbour_tables():
    linux = ("IP address       HW type     Flags       HW address            Mask     Device\n"
             "10.0.0.4         0x1         0x2         AA:bb:cc:dd:ee:01     *        eth0\n"
             "10.0.0.5         0x1         0x0         00:00:00:00:00:00     *        eth0\n")
    windows = ("Interface: 10.0.0.9 --- 0x5\n  Internetadresse     Physische Adresse     Typ\n"
               "  10.0.0.4            aa-bb-cc-dd-ee-01     dynamisch\n  10.0.0.255          ff-ff-ff-ff-ff-ff     statisch\n"
               "  224.0.0.22          01-00-5e-00-00-16     statisch\n")
    assert names.parse_neighbours(linux) == names.parse_neighbours(windows) == {"10.0.0.4": "aa:bb:cc:dd:ee:01"}


@pytest.fixture
def answering():
    """UDP responders: call with (address, reply to a query) to get the port."""
    sockets = []

    def start(address: str, reply) -> int:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind((address, 0))
        sockets.append(s)

        def serve() -> None:
            while True:
                try:
                    data, addr = s.recvfrom(2048)
                    s.sendto(reply(data), addr)
                except ConnectionResetError:
                    continue
                except OSError:
                    return

        threading.Thread(target=serve, daemon=True).start()
        return s.getsockname()[1]

    yield start
    for s in sockets:
        s.close()


async def test_a_scan_tells_names_and_finds_quiet_hosts(tmp_path, monkeypatch, answering):
    base = f"127.{random.randint(20, 250)}.{random.randint(1, 250)}"
    settings = Settings.from_env(network_env(base))
    settings.netbios_port = answering(f"{base}.4", lambda q: netbios_reply(q, ("PRINT-PC", 0, 0x0400)))
    settings.mdns_port = answering(f"{base}.5", lambda q: mdns_reply(q, "router.local"))

    async def no_dns(addresses, timeout):
        return {f"{base}.4": "voron.lan"}

    monkeypatch.setattr(names, "ask_dns", no_dns)
    monkeypatch.setattr(names, "neighbours", lambda: {f"{base}.6": "aa:bb:cc:dd:ee:06", "10.9.9.9": "aa:bb:cc:dd:ee:07"})
    lan = start_lan(base, ipp_printer=False)
    try:
        async with running(build_daemon(settings, state_dir=tmp_path)) as c:
            found = await c.ok("discover", {"ssdp": False})
            hosts = {h["address"].rpartition(".")[2]: h for h in found["hosts"]}
            assert set(hosts) == {"4", "5", "6"}
            assert hosts["4"]["hostname"] == "voron.lan"
            assert hosts["4"]["names"] == {"dns": "voron.lan", "netbios": "PRINT-PC"}
            assert hosts["5"]["hostname"] == "router.local" and "names" not in hosts["5"]
            assert hosts["6"] == {"address": f"{base}.6", "open_ports": [], "mac": "aa:bb:cc:dd:ee:06"}
            devices = (await c.ok("identify", {"hosts": found["hosts"]}))["devices"]
            assert {d["address"]: d.get("hostname") for d in devices}[f"{base}.5"] == "router.local"
    finally:
        for d in lan.values():
            d.stop()
