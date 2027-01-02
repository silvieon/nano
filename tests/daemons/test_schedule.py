"""Schedule daemon: when tasks run, and that they run once."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime

import grpc
import pytest

from nano.common.v1 import common_pb2
from nano.runtime.v1 import runtime_pb2, runtime_pb2_grpc
from nano_daemon import InvalidInput
from nano_daemon.server import to_struct
from nano_daemon.testing import running
from nano_schedule.daemon import build_daemon
from nano_schedule.when import Cron, next_run


@pytest.mark.parametrize(("cron", "after", "expected"), [
    ("30 8 * * 1-5", "2026-12-25 09:00", "2026-12-28 08:30"),       # Friday -> Monday
    ("*/15 * * * *", "2026-12-27 10:15", "2026-12-27 10:30"),
    ("0 0 1 * *", "2026-12-27 10:15", "2027-01-01 00:00"),
    ("0 9 13 * fri", "2026-12-27 10:15", "2027-01-01 09:00"),       # either day matches, as in cron
    ("0 9 * jan,mar sun", "2026-12-27 10:15", "2027-01-03 09:00"),
    ("5 4 29 2 *", "2026-12-27 10:15", "2028-02-29 04:05"),
    ("@daily", "2026-12-27 10:15", "2026-12-28 00:00"),
    ("0 12 * * 7", "2026-12-27 12:00", "2027-01-03 12:00"),         # 7 is Sunday; strictly later
])
def test_cron(cron, after, expected):
    assert Cron(cron).next(datetime.fromisoformat(after)) == datetime.fromisoformat(expected)


@pytest.mark.parametrize("bad", ["", "* * * *", "60 * * * *", "* * * * mo", "5-1 * * * *", "*/0 * * * *", "0 0 30 2 *",
                                 "a * * * *", "1,,2 * * * *"])
def test_bad_cron_is_refused(bad):
    with pytest.raises(InvalidInput):
        Cron(bad).next(datetime(2026, 12, 27))


def test_single_times_and_intervals():
    assert next_run({"every_minutes": 5}, 1000.0) == 1300.0
    assert next_run({"at": "2000-01-01 00:00"}, time.time()) is None
    with pytest.raises(InvalidInput):
        next_run({"at": "tomorrow"}, 0)


class Runtime(runtime_pb2_grpc.RuntimeServiceServicer):
    """Accepts plans and finishes them when told to."""

    def __init__(self) -> None:
        self.plans: dict[str, runtime_pb2.SubmitPlanRequest] = {}
        self.finished = False

    async def SubmitPlan(self, request, context):  # noqa: N802
        self.plans[request.plan_id] = request
        return runtime_pb2.SubmitPlanResponse(plan_id=request.plan_id)

    async def GetPlan(self, request, context):  # noqa: N802
        if not self.finished:
            return runtime_pb2.PlanSnapshot(plan_id=request.plan_id, state=runtime_pb2.PLAN_STATE_RUNNING)
        task = runtime_pb2.TaskSnapshot(task_id="run", state=common_pb2.TASK_STATE_SUCCEEDED,
                                        output=to_struct({"status": "done", "report": "all good"}))
        return runtime_pb2.PlanSnapshot(plan_id=request.plan_id, state=runtime_pb2.PLAN_STATE_SUCCEEDED, tasks=[task])


@pytest.fixture
async def runtime():
    server, service = grpc.aio.server(), Runtime()
    runtime_pb2_grpc.add_RuntimeServiceServicer_to_server(service, server)
    service.addr = f"127.0.0.1:{server.add_insecure_port('127.0.0.1:0')}"
    await server.start()
    yield service
    await server.stop(None)


async def _until(check, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if (found := await check()):
            return found
        await asyncio.sleep(0.05)
    raise AssertionError("timed out")


async def test_a_due_task_runs_once_and_keeps_its_report(tmp_path, runtime):
    d = build_daemon(runtime_addr=runtime.addr, state_dir=tmp_path)
    async with running(d) as client:
        made = await client.ok("create", {"name": "Morning News!", "goal": "look", "every_minutes": 30})
        assert made["name"] == "morning-news" and made["enabled"] and made["replaced"] is False
        s = d.scheduler()
        now = time.time()
        await s.tick(now)
        assert not runtime.plans, "not due yet"
        due = s.store.rows("SELECT next_run FROM tasks")[0]["next_run"]
        await s.tick(due + 1)
        [plan] = runtime.plans.values()
        assert (plan.tasks[0].service, plan.tasks[0].operation) == ("agents", "run")
        assert plan.options.labels["schedule"] == "morning-news"

        await s.tick(due + 1801)  # due again, but the first is still going
        assert len(runtime.plans) == 1
        state, _, err, _ = await client.call("run", {"name": "morning-news"})
        assert state == "FAILED" and "already running" in err.message

        runtime.finished = True

        async def done():
            task = (await client.ok("list", {"runs": 5}))["tasks"][0]
            return {r["status"]: r for r in task["runs"]} if any(r["status"] == "done" for r in task["runs"]) else None
        runs = await _until(done)
        assert runs["done"]["report"] == "all good" and "skipped" in runs


async def test_missed_paused_and_single_tasks(tmp_path, runtime):
    d = build_daemon(runtime_addr=runtime.addr, state_dir=tmp_path)
    async with running(d) as client:
        s = d.scheduler()
        for name in ("late", "paused"):
            await client.ok("create", {"name": name, "goal": "x", "cron": "0 8 * * *"})
        assert (await client.ok("pause", {"name": "paused"}))["next_run"] is None
        due = s.store.rows("SELECT next_run FROM tasks WHERE name = 'late'")[0]["next_run"]
        await s.tick(due + 7 * 3600)  # Nano was off for longer than the grace period
        assert not runtime.plans
        tasks = {t["name"]: t for t in (await client.ok("list", {}))["tasks"]}
        assert tasks["late"]["runs"][0]["status"] == "missed" and tasks["paused"]["runs"] == []
        assert s.store.rows("SELECT next_run FROM tasks WHERE name = 'late'")[0]["next_run"] > due + 7 * 3600

        at = datetime.fromtimestamp(time.time() + 3600).isoformat(timespec="seconds")
        await client.ok("create", {"name": "once", "goal": "x", "at": at})
        await s.tick(time.time() + 3700)
        assert len(runtime.plans) == 1
        once = next(t for t in (await client.ok("list", {}))["tasks"] if t["name"] == "once")
        assert once["enabled"] is False
        assert (await client.ok("delete", {"name": "once"})) == {"deleted": "once"}

        for bad in ({"name": "x", "goal": "y"}, {"name": "x", "goal": "y", "cron": "0 8 * * *", "every_minutes": 9},
                    {"name": "x", "goal": "y", "every_minutes": 1}, {"name": "!!", "goal": "y", "every_minutes": 9},
                    {"name": "x", "goal": "y", "at": "2001-01-01 00:00"}):
            state, _, err, _ = await client.call("create", bad)
            assert state == "FAILED" and err.code == "INVALID_INPUT", bad
        state, _, err, _ = await client.call("run", {"name": "nope"})
        assert err.code == "NOT_FOUND"


async def test_a_run_is_followed_across_a_restart(tmp_path, runtime):
    async with running(build_daemon(runtime_addr=runtime.addr, state_dir=tmp_path)) as client:
        await client.ok("create", {"name": "job", "goal": "x", "every_minutes": 60})
        await client.ok("run", {"name": "job"})
        assert len(runtime.plans) == 1
    runtime.finished = True
    async with running(build_daemon(runtime_addr=runtime.addr, state_dir=tmp_path)) as client:
        async def done():
            task = (await client.ok("list", {}))["tasks"][0]
            return task["runs"][0]["status"] == "done"
        await _until(done)
    assert len(runtime.plans) == 1
