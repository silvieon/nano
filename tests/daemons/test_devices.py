"""memory, network and printing daemons over real gRPC, against dummy devices."""

from __future__ import annotations

import random

import pytest
from dummy_devices import DummyIPPPrinter, DummyRawPrinter, network_env, start_lan
from nano_memory.daemon import build_daemon as build_memory
from nano_network.daemon import Settings
from nano_network.daemon import build_daemon as build_network
from nano_printing.daemon import build_daemon as build_printing

from nano_daemon.protocols import ipp
from nano_daemon.testing import running


@pytest.fixture
def lan_base():
    return f"127.{random.randint(20, 250)}.{random.randint(1, 250)}"


@pytest.fixture
def lan(lan_base):
    devices = start_lan(lan_base, raw_printer=True)
    yield devices
    for d in devices.values():
        d.stop()


# -- IPP codec -------------------------------------------------------------------


def test_ipp_roundtrip_with_multi_values():
    msg = ipp.Message(code=ipp.GET_PRINTER_ATTRIBUTES, request_id=7, groups=[
        (ipp.OPERATION_ATTRS, ipp.operation_attrs("ipp://h/ipp/print")),
        (ipp.PRINTER_ATTRS, [("document-format-supported", ipp.MIME_TYPE, ["text/plain", "application/pdf"]),
                             ("printer-state", ipp.ENUM, [3]), ("color-supported", ipp.BOOLEAN, [False])]),
    ], data=b"%PDF")
    back = ipp.decode(ipp.encode(msg))
    assert back.code == ipp.GET_PRINTER_ATTRIBUTES and back.request_id == 7 and back.data == b"%PDF"
    attrs = back.group(ipp.PRINTER_ATTRS)
    assert attrs["document-format-supported"] == ["text/plain", "application/pdf"]
    assert attrs["printer-state"] == 3 and attrs["color-supported"] is False
    assert ipp.http_url("ipp://p:631/ipp/print") == "http://p:631/ipp/print"
    assert ipp.http_url("ipps://p/x") == "https://p:631/x"


# -- memory ----------------------------------------------------------------------


async def test_memory_categories_merge_and_recall(tmp_path):
    async with running(build_memory(state_dir=tmp_path)) as c:
        cats = {x["category"] for x in (await c.ok("categories"))["categories"]}
        assert {"devices", "people", "preferences", "procedures", "facts"} <= cats

        await c.ok("remember_many", {"category": "devices", "entries": [
            {"key": "net-10.0.0.5", "title": "Office LaserJet", "kind": "printer", "tags": ["printer", "ipp"],
             "protocols": [{"protocol": "ipp", "uri": "ipp://10.0.0.5:631/ipp/print"}]},
            {"key": "net-10.0.0.9", "title": "voron-2", "kind": "3d_printer", "tags": ["3d_printer"]},
        ]})
        # The user's confirmation survives a later rediscovery (merge keeps fields).
        forged = await c.ok("remember", {"category": "devices", "key": "net-10.0.0.5", "data": {"confirmed": True}})
        assert "confirmed" not in forged["entry"]["data"], "a planner cannot grant itself permission"
        await c.ok("confirm", {"category": "devices", "key": "net-10.0.0.5", "data": {"confirmed": True}})
        again = await c.ok("remember_many", {"category": "devices", "entries": [
            {"key": "net-10.0.0.5", "title": "Office LaserJet", "kind": "printer", "state": "idle"}]})
        assert again["updated"] == 1 and again["created"] == 0
        entry = (await c.ok("get", {"category": "devices", "key": "net-10.0.0.5"}))["entry"]
        assert entry["data"]["confirmed"] is True and entry["data"]["state"] == "idle"
        assert entry["tags"] == ["ipp", "printer"]

        await c.ok("remember", {"category": "preferences", "title": "Default paper size",
                                "data": {"value": "A4"}})
        hits = (await c.ok("recall", {"query": "print on the printers"}))["entries"]
        assert hits[0]["key"] == "net-10.0.0.5"  # title/tag match outranks the 3D printer
        exact = (await c.ok("recall", {"category": "devices", "where": {"kind": "printer"}}))["entries"]
        assert [e["key"] for e in exact] == ["net-10.0.0.5"]
        by_ip = (await c.ok("recall", {"query": "10.0.0.5"}))["entries"]
        assert by_ip and by_ip[0]["key"] == "net-10.0.0.5"
        pref = (await c.ok("recall", {"query": "paper size"}))["entries"]
        assert pref[0]["category"] == "preferences" and pref[0]["key"] == "default-paper-size"

        state, _, err, _ = await c.call("remember", {"category": "Bad Category!", "title": "x"})
        assert state == "FAILED" and err.code == "INVALID_INPUT"
        assert (await c.ok("forget", {"category": "preferences", "key": "default-paper-size"}))["deleted"]

    # Durable across daemon restarts.
    async with running(build_memory(state_dir=tmp_path)) as c:
        assert (await c.ok("get", {"category": "devices", "key": "net-10.0.0.9"}))["entry"]["title"] == "voron-2"


# -- network ---------------------------------------------------------------------


async def test_discover_and_identify_dummy_lan(tmp_path, lan, lan_base):
    settings = Settings.from_env(network_env(lan_base))
    async with running(build_network(settings, state_dir=tmp_path)) as c:
        found = await c.ok("discover", {"ssdp": False})
        hosts = {h["address"]: h["open_ports"] for h in found["hosts"]}
        assert hosts == {f"{lan_base}.2": [8631], f"{lan_base}.3": [9100],
                         f"{lan_base}.4": [7125], f"{lan_base}.5": [8080]}

        ident = await c.ok("identify", {"hosts": found["hosts"]})
        by_addr = {d["address"]: d for d in ident["devices"]}
        ippd, rawd, klipper, router = (by_addr[f"{lan_base}.{i}"] for i in (2, 3, 4, 5))
        assert ippd["kind"] == "printer" and ippd["name"] == "Office LaserJet"
        assert ippd["manufacturer"] == "HP" and ippd["state"] == "idle"
        assert ippd["protocols"][0] == {"protocol": "ipp", "uri": f"ipp://{lan_base}.2:8631/ipp/print", "port": 8631}
        assert "print" in ippd["capabilities"] and ippd["key"] == f"net-{lan_base}.2"
        assert rawd["kind"] == "printer" and rawd["model"] == "HL-L2350DW"
        assert rawd["protocols"][0]["uri"] == f"socket://{lan_base}.3:9100"
        assert klipper["kind"] == "3d_printer" and klipper["name"] == "voron-2"
        assert router["kind"] == "router"
        assert ident["by_kind"] == {"printer": 2, "3d_printer": 1, "router": 1}
        # Printers sort first so planners see them first.
        assert [d["kind"] for d in ident["devices"]][:2] == ["printer", "printer"]

        q = await c.ok("query", {"protocol": "http", "address": f"{lan_base}.5", "port": 8080})
        assert q["title"] == "OpenWrt - LuCI"
        q = await c.ok("query", {"protocol": "pjl", "address": f"{lan_base}.3", "command": "id"})
        assert q["reply"] == "Brother HL-L2350DW"
        q = await c.ok("query", {"protocol": "ipp", "address": f"{lan_base}.2", "port": 8631})
        assert q["attributes"]["printer-name"] == "Office LaserJet"


async def test_network_refuses_targets_outside_allowed_networks(tmp_path, lan_base):
    settings = Settings.from_env(network_env(lan_base))
    async with running(build_network(settings, state_dir=tmp_path)) as c:
        for args in ({"targets": ["8.8.8.0/24"]}, {"targets": ["10.0.0.0/8"]}):
            state, _, err, _ = await c.call("discover", args)
            assert state == "FAILED" and err.code == "PERMISSION_DENIED", args
        state, _, err, _ = await c.call("query", {"protocol": "http", "address": "1.1.1.1"})
        assert state == "FAILED" and err.code == "PERMISSION_DENIED"
        state, _, err, _ = await c.call("identify", {"addresses": ["192.0.2.1"]})
        assert state == "FAILED" and err.code == "PERMISSION_DENIED"


def test_auto_allowed_networks_are_private_or_loopback():
    s = Settings.from_env({"NANO_NET_ALLOWED": "auto"})
    assert any(n.is_loopback for n in s.allowed)
    assert all(n.is_private or n.is_loopback for n in s.allowed)
    assert all(not n.is_loopback for n in s.default_targets()) or len(s.allowed) == 1


# -- printing --------------------------------------------------------------------


async def test_print_ipp_and_raw(tmp_path, lan_base):
    ipp_printer = DummyIPPPrinter(f"{lan_base}.2", port=0).start()
    raw_printer = DummyRawPrinter(f"{lan_base}.3", port=0).start()
    try:
        async with running(build_printing(state_dir=tmp_path)) as c:
            st = await c.ok("status", {"printer": ipp_printer.uri})
            assert st["state"] == "idle" and "application/pdf" in st["formats"]

            out = await c.ok("print", {"printer": ipp_printer.uri, "content": "Hello, paper!", "job_name": "t1"})
            assert out["job_state"] == "completed" and out["job_id"] == 1
            assert ipp_printer.jobs[0].text == "Hello, paper!"
            assert ipp_printer.jobs[0].document_format == "text/plain" and ipp_printer.jobs[0].name == "t1"

            out = await c.ok("print", {"printer": raw_printer.uri, "content": "raw bytes", "job_name": "t2"})
            assert out["protocol"] == "raw" and out["bytes_sent"] == 9
            for _ in range(50):
                if raw_printer.jobs:
                    break
                import asyncio

                await asyncio.sleep(0.05)
            assert raw_printer.jobs[0].text == "raw bytes" and raw_printer.jobs[0].name == "t2"

            describe = c.stub.Describe
            from nano.service.v1 import service_pb2

            desc = await describe(service_pb2.DescribeRequest())
            op = next(o for o in desc.operations if o.name == "print")
            assert op.exclusive and op.object_key_argument == "printer"
            assert '"x-nano-effects": "physical"' in op.input_schema_json

            state, _, err, _ = await c.call("print", {"printer": "ipp://8.8.8.8/ipp/print", "content": "x"})
            assert state == "FAILED" and err.code == "PERMISSION_DENIED"
            state, _, err, _ = await c.call("print", {"printer": "http://x/", "content": "x"})
            assert state == "FAILED" and err.code == "INVALID_INPUT"
            state, _, err, _ = await c.call("print", {"printer": ipp_printer.uri})
            assert state == "FAILED" and err.code == "INVALID_INPUT"
    finally:
        ipp_printer.stop()
        raw_printer.stop()


async def test_usage_is_counted_and_largest_first(tmp_path):
    async with running(build_memory(state_dir=tmp_path)) as client:
        row = {"model": "m", "calls": 2, "input_tokens": 100, "output_tokens": 10, "seconds": 1.5}
        await client.ok("usage_add", {"source": "chat", "rows": [row]})
        await client.ok("usage_add", {"source": "agent", "name": "small", "rows": [row]})
        await client.ok("usage_add", {"source": "agent", "name": "big", "rows": [{**row, "input_tokens": 900}]})
        out = await client.ok("usage_report", {"days": 7})
    assert out["total"] == {"calls": 6, "input_tokens": 1100, "output_tokens": 30, "seconds": 4.5}
    assert [r["key"] for r in out["by_agent"]] == ["big", "small"]
    assert [r["key"] for r in out["by_day"]] == [out["today"]]
