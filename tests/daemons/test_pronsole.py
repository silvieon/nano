"""PronsoleD adapter against a fake PronsoleD speaking the real socket protocol."""

from __future__ import annotations

import asyncio
import json

import pytest

from nano.service.v1 import service_pb2
from nano_daemon.testing import DaemonClient, running
from nano_pronsole.client import parse_position, parse_status, parse_temperatures
from nano_pronsole.daemon import Settings, build_daemon


class FakePronsoleD:
    """Line-JSON server with PronsoleD's request/response shape."""

    def __init__(self, print_polls: int = 3) -> None:
        self.print_polls = print_polls
        self.printing = False
        self.paused = False
        self.remaining = 0
        self.loaded = None
        self.commands: list[str] = []
        self.server: asyncio.base_events.Server | None = None

    async def handle(self, reader, writer):
        req = json.loads(await reader.readline())
        cmd = req["command"]
        self.commands.append(cmd)
        out: list[str]
        if cmd == "eta":
            if self.printing:
                done = 100 * (self.print_polls - self.remaining) / self.print_polls
                out = [f"Printing {self.loaded} - {done:.1f}% done, ETA 5 min"]
                if not self.paused:
                    self.remaining -= 1
                    if self.remaining <= 0:
                        self.printing = False
            else:
                out = ["ttyACM0 22°> Printer is not currently printing. No ETA available."]
        elif cmd.startswith("load "):
            self.loaded = cmd[5:]
            out = [f"Loading file: {self.loaded}"]
        elif cmd == "print":
            self.printing, self.remaining = True, self.print_polls
            out = ["Printing"]
        elif cmd == "pause":
            self.paused = True
            out = ["Print paused at: ..."]
        elif cmd == "resume":
            self.paused = False
            out = ["Resuming print"]
        elif cmd == "M105":
            out = ["ok T:205.3 /210.0 B:59.8 /60.0 @:127"]
        elif cmd == "M114":
            out = ["X:10.00 Y:20.50 Z:0.30 E:1.20 Count X:800 Y:1640 Z:120"]
        elif cmd == "explode":
            writer.write((json.dumps({"ok": False, "error": "bad command"}) + "\n").encode())
            await writer.drain()
            writer.close()
            return
        else:
            out = [f"echo {cmd}"]
        writer.write((json.dumps({"ok": True, "output": out}) + "\n").encode())
        await writer.drain()
        writer.close()

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()


def settings(*ports: int, poll: float = 0.02, raw: bool = True) -> Settings:
    printers = {f"p{i}": {"address": f"tcp://127.0.0.1:{port}"} for i, port in enumerate(ports)}
    return Settings(
        {"pronsole": {"poll_interval_s": poll, "allow_raw_send": raw}, "printers": printers},
        env={},
    )


def test_parsers():
    assert parse_temperatures(["ok T:205.3 /210.0 B:59.8 /60.0"]) == {
        "hotend": {"current": 205.3, "target": 210.0},
        "bed": {"current": 59.8, "target": 60.0},
    }
    assert parse_position(["X:1.00 Y:2.00 Z:3.00 E:0.00 Count X:80"]) == {"x": 1.0, "y": 2.0, "z": 3.0, "e": 0.0}
    idle = parse_status(["Printer is not currently printing. No ETA available."])
    assert idle == {"printing": False, "progress": None, "text": "Printer is not currently printing. No ETA available."}
    busy = parse_status(["Printing x.gcode - 42.5% done"])
    assert busy["printing"] and busy["progress"] == pytest.approx(0.425)


async def test_status_temperature_position_send(tmp_path):
    async with FakePronsoleD() as fake:
        async with running(build_daemon(settings(fake.port), state_dir=tmp_path)) as c:
            s = await c.ok("status", {"printer": "p0"})
            t = await c.ok("temperature", {"printer": "p0"})
            p = await c.ok("position", {})
            r = await c.ok("send", {"command": "G28"})
            bad = await c.call("send", {"command": "explode"})
    assert s["printing"] is False
    assert t["temperatures"]["bed"]["target"] == 60.0
    assert p["position"]["y"] == 20.5
    assert r["output"] == ["echo G28"]
    assert bad[0] == "FAILED" and bad[2].code == "PRONSOLED_ERROR" and not bad[2].retryable


async def test_raw_send_can_be_disabled(tmp_path):
    async with FakePronsoleD() as fake:
        async with running(build_daemon(settings(fake.port, raw=False), state_dir=tmp_path)) as c:
            state, _, err, _ = await c.call("send", {"command": "M104 S0"})
    assert state == "FAILED" and err.code == "PERMISSION_DENIED"


async def test_print_runs_to_completion_with_progress(tmp_path):
    async with FakePronsoleD(print_polls=4) as fake:
        async with running(build_daemon(settings(fake.port), state_dir=tmp_path)) as c:
            state, out, _, events = await c.call("print", {"printer": "p0", "file": "/models/cube.gcode"})
    assert state == "SUCCEEDED" and out["state"] == "finished"
    assert fake.commands[:3] == ["eta", "load /models/cube.gcode", "print"]
    progress = [e.progress.progress for e in events if e.WhichOneof("payload") == "progress"]
    assert progress[-1] == 1.0 and any(0 < p < 1 for p in progress)


async def test_print_refuses_busy_printer_with_retryable_error(tmp_path):
    async with FakePronsoleD() as fake:
        fake.printing, fake.remaining, fake.loaded = True, 1000, "other.gcode"
        async with running(build_daemon(settings(fake.port), state_dir=tmp_path)) as c:
            state, _, err, _ = await c.call("print", {"file": "x.gcode"})
    assert state == "FAILED" and err.code == "PRINTER_BUSY" and err.retryable
    assert "load x.gcode" not in fake.commands


async def test_second_print_on_same_printer_queues_but_other_printer_runs(tmp_path):
    async with FakePronsoleD(print_polls=5) as a, FakePronsoleD(print_polls=5) as b:
        async with running(build_daemon(settings(a.port, b.port), state_dir=tmp_path)) as c:
            jobs = await asyncio.gather(
                c.ok("print", {"printer": "p0", "file": "one.gcode"}),
                c.ok("print", {"printer": "p0", "file": "two.gcode"}),
                c.ok("print", {"printer": "p1", "file": "three.gcode"}),
            )
    assert all(j["state"] == "finished" for j in jobs)
    # Printer p0 ran both jobs strictly one after the other.
    assert [x for x in a.commands if x.startswith("load")] == ["load one.gcode", "load two.gcode"] or \
           [x for x in a.commands if x.startswith("load")] == ["load two.gcode", "load one.gcode"]
    first_print = a.commands.index("print")
    second_load = [i for i, x in enumerate(a.commands) if x.startswith("load")][1]
    assert a.commands[first_print:second_load].count("eta") >= 5  # first job monitored to completion
    assert b.commands.count("print") == 1


async def test_pause_resume_and_cancel_map_to_pronsole(tmp_path):
    async with FakePronsoleD(print_polls=10_000) as fake:
        async with running(build_daemon(settings(fake.port, poll=0.01), state_dir=tmp_path)) as c:
            run = asyncio.create_task(c.call("print", {"file": "long.gcode"}, task_id="job"))
            await asyncio.sleep(0.15)

            def ctl(cmd):
                return c.stub.Control(service_pb2.ControlRequest(task_id="job", command=cmd))

            assert (await ctl(service_pb2.CONTROL_COMMAND_PAUSE)).accepted
            assert (await ctl(service_pb2.CONTROL_COMMAND_RESUME)).accepted
            assert (await ctl(service_pb2.CONTROL_COMMAND_CANCEL)).accepted
            state, _, _, _ = await asyncio.wait_for(run, 3)
    assert state == "CANCELLED"
    assert fake.commands.count("pause") >= 2  # pause + cancel(=pause, PronsoleD semantics)
    assert "resume" in fake.commands


async def test_adapter_restart_reattaches_to_running_print(tmp_path):
    async with FakePronsoleD(print_polls=30) as fake:
        d1 = build_daemon(settings(fake.port, poll=0.02), state_dir=tmp_path)
        port = await d1.start("127.0.0.1:0")
        import grpc
        ch = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
        stream = DaemonClient(ch).stub.ExecuteStream(
            DaemonClient(ch).request("print", {"printer": "p0", "file": "big.gcode"}, task_id="survive")
        )
        await stream.read()
        await asyncio.sleep(0.2)  # print started, monitoring
        await ch.close()
        await d1.stop(grace=0)    # adapter pod restarts mid-print

        d2 = build_daemon(settings(fake.port, poll=0.02), state_dir=tmp_path)
        async with running(d2) as c:
            state, out, _, _ = await c.call("print", {}, task_id="survive")
    assert state == "SUCCEEDED" and out["state"] == "finished"
    assert fake.commands.count("print") == 1, "print must not be re-sent after restart"
    assert fake.commands.count("load big.gcode") == 1


async def test_unreachable_pronsoled_is_retryable(tmp_path):
    s = Settings({"printers": {"x": {"address": "tcp://127.0.0.1:1"}}}, env={})
    async with running(build_daemon(s, state_dir=tmp_path)) as c:
        state, _, err, _ = await c.call("status", {"printer": "x"})
        unknown = await c.call("status", {"printer": "nope"})
    assert state == "FAILED" and err.retryable
    assert unknown[0] == "FAILED" and unknown[2].code == "NOT_FOUND"


def test_single_printer_env_shortcut():
    s = Settings({}, env={"PRONSOLED_SOCKET": "/run/p.sock"})
    assert s.printers == {"default": "/run/p.sock"} and s.default_printer == "default"
