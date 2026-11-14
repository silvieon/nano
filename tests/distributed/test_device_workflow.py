"""Full loop with dummy loads: discover devices → identify them → use them.

"print X on the printer" with no known printers, through the real stack:
nano-api (chat) → nano-runtime → memory / network / printing daemons → dummy
devices on their own loopback addresses. The planner is scripted
(device_planner.py) so every run is deterministic; everything else is real.

Checked behaviour:
* memory is queried first in every turn, before any planning;
* unknown printer → discovery + identification, results saved in memory;
* the first physical use of a newly found device asks for confirmation,
  and nothing is printed until the user says yes;
* confirmed devices are remembered: later requests print straight away and
  do not rediscover;
* two printers → Nano asks which one, then confirms the choice.
"""

from __future__ import annotations

import random
import sys
import time
from pathlib import Path

import pytest
from test_api_gateway import Http

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "devices"))
from dummy_devices import network_env, start_lan  # noqa: E402

pytest.importorskip("fastapi")

PLANNER = {"NANO_LLM_PROVIDER": "custom", "NANO_LLM_ADAPTER": "device_planner:DevicePlanner"}


@pytest.fixture
def device_stack(make_cluster):
    lans = []

    def start(**lan_kwargs):
        base = f"127.{random.randint(20, 250)}.{random.randint(1, 250)}"
        lan = start_lan(base, **lan_kwargs)
        lans.append(lan)
        c = make_cluster()
        c.add_daemon("memory", ["-m", "nano_memory"])
        c.add_daemon("network", ["-m", "nano_network"], env=network_env(base))
        c.add_daemon("printing", ["-m", "nano_printing"], env={"NANO_PRINT_ALLOWED": f"{base}.0/29"})
        c.start_runtime()
        c.start_api(**PLANNER)
        return c, Http(c.api.port), lan, base

    yield start
    for lan in lans:
        for d in lan.values():
            d.stop()


def chat(http: Http, history: list[dict[str, str]], text: str) -> dict:
    history.append({"role": "user", "content": text})
    status, _, body = http.post("/v1/chat", {"messages": history}, timeout=60)
    assert status == 200, body
    history.append(body["message"])
    return body


def turn_plans(http: Http, turn_id: str) -> list[dict]:
    plans = http.get("/v1/plans?limit=200")[2]["plans"]
    mine = [p for p in plans if p["labels"].get("chat.turn") == turn_id]
    return sorted(mine, key=lambda p: (p["created_unix_ms"], p["plan_id"]))


def tools_used(plans: list[dict]) -> set[str]:
    return {f"{t['service']}.{t['operation']}" for p in plans for t in p["tasks"]}


def wait_jobs(device, n: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while len(device.jobs) < n and time.monotonic() < deadline:
        time.sleep(0.05)


def memory_device(http: Http, key: str) -> dict:
    """Read memory through the API like a frontend would: run memory.get as a plan."""
    _, _, body = http.post("/v1/plans", {"plan": {"tasks": [
        {"id": "get", "service": "memory", "operation": "get", "arguments": {"category": "devices", "key": key}}]}})
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        plan = http.get(f"/v1/plans/{body['plan_id']}")[2]
        if plan["state"] != "RUNNING":
            return plan["tasks"][0]["output"]["entry"]
        time.sleep(0.05)
    raise TimeoutError


def test_print_with_no_known_printer_discovers_confirms_and_remembers(device_stack):
    c, http, lan, base = device_stack(raw_printer=False)
    printer = lan["ipp"]
    history: list[dict[str, str]] = []

    # Turn 1: nothing in memory → discover + identify + remember, then ask to confirm.
    t1 = chat(http, history, "print 'Hello from Nano' on the printer")
    assert t1["kind"] == "confirm", t1
    assert t1["pending_confirmation"] == [printer.uri]
    assert "Office LaserJet" in t1["message"]["content"]
    assert t1["message"]["content"].rstrip().endswith(f"(confirm: {printer.uri})")
    assert printer.jobs == [], "nothing may print before the user confirms"
    plans = turn_plans(http, t1["id"])
    assert plans[0]["labels"]["source"] == "chat.memory", "memory must be queried first"
    assert {t["operation"] for t in plans[0]["tasks"]} == {"recall"}
    assert {"network.discover", "network.identify", "memory.remember_many"} <= tools_used(plans)
    assert "printing.print" not in tools_used(plans)

    # What was learned is categorized in memory: the printer, and the other devices too.
    dev = memory_device(http, f"net-{base}.2")
    assert dev["data"]["kind"] == "printer" and "confirmed" not in dev["data"]
    assert memory_device(http, f"net-{base}.4")["data"]["kind"] == "3d_printer"
    assert memory_device(http, f"net-{base}.5")["data"]["kind"] == "router"

    # Turn 2: "yes" → device confirmed in memory, job printed, no rediscovery.
    t2 = chat(http, history, "yes")
    assert t2["kind"] == "reply", t2
    wait_jobs(printer, 1)
    assert [j.text for j in printer.jobs] == ["Hello from Nano"]
    assert t2["message"]["content"] == f"Printed on {printer.uri}."
    plans = turn_plans(http, t2["id"])
    assert plans[0]["labels"]["source"] == "chat.memory"
    assert "network.discover" not in tools_used(plans)
    assert memory_device(http, f"net-{base}.2")["data"]["confirmed"] is True

    # Turn 3, new conversation: known + confirmed printer → prints immediately.
    t3 = chat(http, [], "please print 'Second page' on the printer")
    assert t3["kind"] == "reply", t3
    wait_jobs(printer, 2)
    assert [j.text for j in printer.jobs] == ["Hello from Nano", "Second page"]
    plans = turn_plans(http, t3["id"])
    assert plans[0]["labels"]["source"] == "chat.memory"
    assert tools_used(plans) == {"memory.recall", "printing.print"}


def test_two_printers_asks_which_then_confirms_choice(device_stack):
    c, http, lan, base = device_stack(raw_printer=True)
    ipp_printer, raw_printer = lan["ipp"], lan["raw"]
    history: list[dict[str, str]] = []

    t1 = chat(http, history, "print 'Quarterly report' on the printer")
    assert t1["kind"] == "clarify", t1
    assert len(t1["options"]) == 2
    text = t1["message"]["content"]
    assert "Office LaserJet" in text and "Brother HL-L2350DW" in text
    assert ipp_printer.jobs == [] and raw_printer.jobs == []

    t2 = chat(http, history, "the Brother one")
    assert t2["kind"] == "confirm", t2
    assert t2["pending_confirmation"] == [raw_printer.uri]
    # The printers were saved in turn 1, so this turn did not scan again.
    assert "network.discover" not in tools_used(turn_plans(http, t2["id"]))

    t3 = chat(http, history, "yes, go ahead")
    assert t3["kind"] == "reply", t3
    wait_jobs(raw_printer, 1)
    assert [j.text for j in raw_printer.jobs] == ["Quarterly report"]
    assert ipp_printer.jobs == []


def test_saying_no_does_not_print(device_stack):
    c, http, lan, base = device_stack(raw_printer=False, moonraker=False, router=False)
    history: list[dict[str, str]] = []
    t1 = chat(http, history, "print 'Should not print' on the printer")
    assert t1["kind"] == "confirm"
    t2 = chat(http, history, "no, wait")
    assert t2["kind"] == "confirm"  # still unconfirmed: asks again rather than printing
    assert lan["ipp"].jobs == []
    assert memory_device(http, f"net-{base}.2")["data"].get("confirmed") is None


def test_no_printers_on_the_network(device_stack):
    c, http, lan, base = device_stack(ipp_printer=False, raw_printer=False)
    t1 = chat(http, [], "print 'anything' on the printer")
    assert t1["kind"] == "reply"
    text = t1["message"]["content"]
    assert text.startswith("I looked on the network but found no printers.")
    assert text.rstrip().endswith("nothing was sent to a device."), "honesty note when the action never ran"
    plans = turn_plans(http, t1["id"])
    assert plans[1]["labels"]["chat.step"] == "discover", "discovery runs before the planner is asked"
