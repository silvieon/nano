"""Durable-object semantics of the daemon SDK, exercised over real gRPC."""

from __future__ import annotations

import asyncio
import time

import pytest

from nano.common.v1 import common_pb2
from nano.service.v1 import service_pb2
from nano_daemon import InvalidInput, TaskContext, ToolDaemon, Transient
from nano_daemon.testing import DaemonClient, running, summarize


def make_daemon(state_dir, *, heartbeat=0.05) -> tuple[ToolDaemon, dict]:
    d = ToolDaemon("probe", state_dir=state_dir, heartbeat_interval=heartbeat)
    calls: dict[str, int] = {}
    gate = asyncio.Event()

    @d.operation(
        "echo",
        input_schema={"type": "object", "required": ["text"], "properties": {"text": {"type": "string"}}},
    )
    async def echo(ctx: TaskContext, args):
        calls["echo"] = calls.get("echo", 0) + 1
        return {"text": args["text"], "instance": d.instance_id}

    @d.operation("slow", long_running=True, pausable=True)
    async def slow(ctx: TaskContext, args):
        calls["slow"] = calls.get("slow", 0) + 1
        for i in range(args.get("steps", 10)):
            await ctx.checkpoint()
            ctx.progress((i + 1) / args.get("steps", 10), f"step {i + 1}")
            await asyncio.sleep(args.get("step_s", 0.02))
        return {"steps": args.get("steps", 10)}

    @d.operation("hold", object_key_argument="printer", exclusive=True)
    async def hold(ctx: TaskContext, args):
        active = ctx.storage.get("active", 0) + 1
        ctx.storage.put("active", active)
        peak = max(ctx.storage.get("peak", 0), active)
        ctx.storage.put("peak", peak)
        await asyncio.sleep(args.get("hold_s", 0.05))
        ctx.storage.put("active", ctx.storage.get("active") - 1)
        ctx.storage.put("jobs", ctx.storage.get("jobs", 0) + 1)
        return {"printer": ctx.object_key, "peak": peak}

    @d.operation("resumable", long_running=True, resumable=True)
    async def resumable(ctx: TaskContext, args):
        done = ctx.storage.get(f"{ctx.task_id}:done", 0)
        for i in range(done, args["steps"]):
            await asyncio.sleep(0.05)
            ctx.storage.put(f"{ctx.task_id}:done", i + 1)
        return {"resumed": ctx.resumed, "steps": args["steps"]}

    @d.operation("flaky")
    async def flaky(ctx, args):
        raise Transient("try later")

    @d.operation("block")
    async def block(ctx, args):
        await gate.wait()
        return {}

    calls["_gate"] = gate  # type: ignore[assignment]
    return d, calls


async def test_execute_stream_lifecycle_and_output(tmp_path):
    d, _ = make_daemon(tmp_path)
    async with running(d) as c:
        state, out, err, events = await c.call("echo", {"text": "hi"})
    assert state == "SUCCEEDED"
    assert out["text"] == "hi"
    kinds = [e.WhichOneof("payload") for e in events]
    assert kinds[0] == "status" and kinds[-1] == "status"
    seqs = [e.sequence for e in events if e.sequence]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)


async def test_reattach_replays_without_re_executing(tmp_path):
    d, calls = make_daemon(tmp_path)
    async with running(d) as c:
        first = await c.call("echo", {"text": "x"}, task_id="p/t", attempt=1)
        again = await c.call("echo", {"text": "x"}, task_id="p/t", attempt=1)
        after = await c.call("echo", {"text": "x"}, task_id="p/t", attempt=1, after_sequence=2)
        new_attempt = await c.call("echo", {"text": "x"}, task_id="p/t", attempt=2)
    assert calls["echo"] == 2  # attempt 1 once, attempt 2 once
    assert first[1] == again[1]
    assert all(e.sequence > 2 for e in after[3])
    assert new_attempt[0] == "SUCCEEDED"


async def test_disconnect_does_not_cancel_running_work(tmp_path):
    d, calls = make_daemon(tmp_path)
    async with running(d) as c:
        req = c.request("slow", {"steps": 5, "step_s": 0.05}, task_id="dc")
        stream = c.stub.ExecuteStream(req)
        async for _ in stream:
            break  # read one event, then drop the stream
        stream.cancel()
        await asyncio.sleep(0.4)
        state, out, _, _ = await c.call("slow", {}, task_id="dc")
    assert state == "SUCCEEDED"
    assert out == {"steps": 5}
    assert calls["slow"] == 1


async def test_cancel_stops_work(tmp_path):
    d, _ = make_daemon(tmp_path)
    async with running(d) as c:
        task = asyncio.create_task(c.call("slow", {"steps": 100, "step_s": 0.05}, task_id="cx"))
        await asyncio.sleep(0.15)
        resp = await c.stub.Control(
            service_pb2.ControlRequest(task_id="cx", command=service_pb2.CONTROL_COMMAND_CANCEL)
        )
        state, _, err, _ = await asyncio.wait_for(task, 2)
    assert resp.accepted
    assert state == "CANCELLED"
    assert err.failure_class == common_pb2.FAILURE_CLASS_CANCELLED


async def test_cancel_immediately_after_submit_terminates_stream(tmp_path):
    """Regression: cancelling before the execution's task first ran hung streams."""
    d, _ = make_daemon(tmp_path)
    async with running(d) as c:
        for i in range(20):
            task = asyncio.create_task(c.call("slow", {"steps": 50}, task_id=f"early{i}"))
            for _ in range(i % 4):
                await asyncio.sleep(0)
            await c.stub.Control(
                service_pb2.ControlRequest(task_id=f"early{i}", command=service_pb2.CONTROL_COMMAND_CANCEL)
            )
            state, _, _, _ = await asyncio.wait_for(task, 3)
            assert state in {"CANCELLED", "SUCCEEDED"}


async def test_pause_and_resume(tmp_path):
    d, _ = make_daemon(tmp_path)
    async with running(d) as c:
        task = asyncio.create_task(c.call("slow", {"steps": 10, "step_s": 0.02}, task_id="pz"))
        await asyncio.sleep(0.05)
        p = await c.stub.Control(service_pb2.ControlRequest(task_id="pz", command=service_pb2.CONTROL_COMMAND_PAUSE))
        await asyncio.sleep(0.3)
        assert not task.done(), "paused work must not finish"
        r = await c.stub.Control(service_pb2.ControlRequest(task_id="pz", command=service_pb2.CONTROL_COMMAND_RESUME))
        state, _, _, events = await asyncio.wait_for(task, 3)
    assert p.accepted and r.accepted
    assert state == "SUCCEEDED"
    states = [
        common_pb2.TaskState.Name(e.status.state)
        for e in events
        if e.WhichOneof("payload") == "status"
    ]
    assert "TASK_STATE_PAUSED" in states


async def test_non_pausable_operation_rejects_pause(tmp_path):
    d, calls = make_daemon(tmp_path)
    async with running(d) as c:
        t = asyncio.create_task(c.call("block", {}, task_id="b"))
        await asyncio.sleep(0.05)
        resp = await c.stub.Control(service_pb2.ControlRequest(task_id="b", command=service_pb2.CONTROL_COMMAND_PAUSE))
        calls["_gate"].set()
        await t
    assert not resp.accepted


async def test_exclusive_operations_serialize_per_object_key(tmp_path):
    d, _ = make_daemon(tmp_path)
    async with running(d) as c:
        start = time.monotonic()
        results = await asyncio.gather(
            *[c.ok("hold", {"printer": "A", "hold_s": 0.1}, task_id=f"a{i}") for i in range(3)],
            *[c.ok("hold", {"printer": "B", "hold_s": 0.1}, task_id=f"b{i}") for i in range(3)],
        )
        elapsed = time.monotonic() - start
    assert all(r["peak"] == 1 for r in results)  # never two jobs on one printer
    assert {r["printer"] for r in results} == {"A", "B"}
    # A and B run in parallel: ~0.3s, not ~0.6s.
    assert elapsed < 0.55, elapsed


async def test_object_storage_survives_restart(tmp_path):
    d, _ = make_daemon(tmp_path)
    async with running(d) as c:
        await c.ok("hold", {"printer": "P", "hold_s": 0}, task_id="s1")
        await c.ok("hold", {"printer": "P", "hold_s": 0}, task_id="s2")
    d2, _ = make_daemon(tmp_path)
    async with running(d2) as c:
        await c.ok("hold", {"printer": "P", "hold_s": 0}, task_id="s3")
    from nano_daemon import Journal
    j = Journal(tmp_path / "journal.sqlite3")
    assert j.obj_get("P", "jobs") == 3
    j.close()


async def test_terminal_result_is_served_after_restart_without_rerun(tmp_path):
    d, calls = make_daemon(tmp_path)
    async with running(d) as c:
        first = await c.ok("echo", {"text": "durable"}, task_id="r1")
    d2, calls2 = make_daemon(tmp_path)
    async with running(d2) as c:
        again = await c.ok("echo", {"text": "durable"}, task_id="r1")
    assert again == first
    assert "echo" not in calls2  # replayed from the journal


async def test_restart_resumes_resumable_and_fails_others_retryably(tmp_path):
    d, _ = make_daemon(tmp_path)
    port = await d.start("127.0.0.1:0")
    import grpc
    ch = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
    c = DaemonClient(ch)
    s1 = c.stub.ExecuteStream(c.request("resumable", {"steps": 6}, task_id="res"))
    s2 = c.stub.ExecuteStream(c.request("slow", {"steps": 100, "step_s": 0.05}, task_id="non"))
    await s1.read()
    await s2.read()
    await asyncio.sleep(0.15)
    await ch.close()
    await d.stop(grace=0)  # simulated crash / pod eviction

    d2, _ = make_daemon(tmp_path)
    async with running(d2) as c2:
        state, out, _, _ = await c2.call("resumable", {}, task_id="res")
        nstate, _, nerr, _ = await c2.call("slow", {}, task_id="non")
    assert state == "SUCCEEDED"
    assert out == {"resumed": True, "steps": 6}
    assert nstate == "FAILED"
    assert nerr.code == "INTERRUPTED"
    assert nerr.retryable
    assert nerr.failure_class == common_pb2.FAILURE_CLASS_UNAVAILABLE


@pytest.mark.parametrize(
    ("op", "args", "code"),
    [
        ("echo", {}, "INVALID_INPUT"),
        ("echo", {"text": 5}, "INVALID_INPUT"),
        ("nope", {}, "UNKNOWN_OPERATION"),
        ("flaky", {}, "TRANSIENT"),
    ],
)
async def test_typed_failures(tmp_path, op, args, code):
    d, _ = make_daemon(tmp_path)
    async with running(d) as c:
        state, _, err, _ = await c.call(op, args)
    assert state == "FAILED"
    assert err.code == code
    assert err.retryable == (code == "TRANSIENT")


async def test_daemon_side_timeout(tmp_path):
    d, calls = make_daemon(tmp_path)
    async with running(d) as c:
        state, _, err, _ = await c.call("block", {}, timeout_ms=50)
        calls["_gate"].set()
    assert state == "FAILED"
    assert err.code == "TIMEOUT" and err.retryable


async def test_heartbeats_are_live_only(tmp_path):
    d, _ = make_daemon(tmp_path, heartbeat=0.02)
    async with running(d) as c:
        _, _, _, events = await c.call("slow", {"steps": 5, "step_s": 0.03}, task_id="hb")
        _, _, _, replay = await c.call("slow", {}, task_id="hb")
    assert any(e.WhichOneof("payload") == "heartbeat" for e in events)
    assert all(e.sequence == 0 for e in events if e.WhichOneof("payload") == "heartbeat")
    assert not any(e.WhichOneof("payload") == "heartbeat" for e in replay)


async def test_unary_execute_and_describe(tmp_path):
    d, _ = make_daemon(tmp_path)
    async with running(d) as c:
        resp = await c.stub.Execute(c.request("echo", {"text": "u"}, task_id="u"))
        desc = await c.stub.Describe(service_pb2.DescribeRequest())
    assert resp.status.state == common_pb2.TASK_STATE_SUCCEEDED
    assert resp.output["text"] == "u"
    ops = {o.name: o for o in desc.operations}
    assert desc.durable and desc.supports_pause
    assert ops["hold"].exclusive and ops["hold"].object_key_argument == "printer"
    assert ops["resumable"].resumable


async def test_invalid_input_helper_is_permanent():
    e = InvalidInput("bad")
    assert not e.retryable
    assert e.to_status().failure_class == common_pb2.FAILURE_CLASS_INVALID_INPUT


def test_summarize_handles_empty():
    assert summarize([]) == (None, None, None, [])
