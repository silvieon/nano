"""Nano schedule daemon: jobs that run later, or again and again.

A scheduled task is a goal in words plus a time. When it is due, the daemon
submits a plan with one ``agents.run`` task, so the job is done by a sub-agent,
with the sub-agents' limits: no devices, no acting on websites, no new
schedules, nobody to ask. The report is kept with the task.

* Times are the local time of the machine (in containers, set ``TZ``).
* A task never overlaps itself: a time that comes while the last run is still
  going is skipped.
* Times missed while Nano was off lead to one late run if the last was less than
  ``NANO_SCHEDULE_GRACE_H`` (6) hours ago, and are skipped otherwise.
* The plan id is derived from the task and its time, so a crash between
  submitting and noting it down cannot run a job twice.

``create`` declares ``x-nano-effects: persistent``: the orchestrator refuses it
in a turn that has read web content, so that a page cannot plant a task.

Run one replica. Configuration: ``NANO_SCHEDULE_RUNTIME_ADDR``
(127.0.0.1:50050), ``NANO_SCHEDULE_TIMEOUT_S`` (3600).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import grpc

from nano.common.v1 import common_pb2
from nano.runtime.v1 import runtime_pb2, runtime_pb2_grpc
from nano_daemon import InvalidInput, NotFound, TaskContext, ToolDaemon
from nano_daemon.server import from_struct, to_struct
from nano_rpc import aio_channel

from .when import next_run

log = logging.getLogger("nano_schedule")

S = "string"
MAX_TASKS = 100
MIN_EVERY = 5
KEEP_RUNS = 30
RUNNING = (runtime_pb2.PLAN_STATE_UNSPECIFIED, runtime_pb2.PLAN_STATE_RUNNING)


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS tasks (
                name TEXT PRIMARY KEY, goal TEXT NOT NULL, spec TEXT NOT NULL, enabled INTEGER NOT NULL,
                created REAL NOT NULL, next_run REAL);
            CREATE TABLE IF NOT EXISTS runs (
                plan_id TEXT PRIMARY KEY, name TEXT NOT NULL, due REAL NOT NULL, started REAL NOT NULL, ended REAL,
                status TEXT NOT NULL, report TEXT NOT NULL DEFAULT '');
            CREATE INDEX IF NOT EXISTS runs_name ON runs(name, started);
        """)

    def rows(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute(sql, args)]

    def write(self, sql: str, *args: Any) -> int:
        with self.db:
            return self.db.execute(sql, args).rowcount


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:48].strip("-")


def _iso(t: float | None) -> str | None:
    return None if t is None else datetime.fromtimestamp(t).astimezone().isoformat(timespec="minutes")


def _when(args: dict[str, Any]) -> dict[str, Any]:
    given = {k: args[k] for k in ("cron", "every_minutes", "at") if args.get(k)}
    if len(given) != 1:
        raise InvalidInput("give exactly one of cron, every_minutes, at")
    if given.get("every_minutes", MIN_EVERY) < MIN_EVERY:
        raise InvalidInput(f"every_minutes must be at least {MIN_EVERY}")
    return given


class Scheduler:
    def __init__(self, store: Store, stub: runtime_pb2_grpc.RuntimeServiceStub, *, timeout_s: float,
                 grace_s: float) -> None:
        self.store, self.stub, self.timeout_s, self.grace_s = store, stub, timeout_s, grace_s
        self.changed = asyncio.Event()
        self.following: dict[str, asyncio.Task] = {}  # by task name

    async def loop(self) -> None:
        for run in self.store.rows("SELECT * FROM runs WHERE status = 'running'"):  # from before a restart
            self._follow(run["name"], run["plan_id"])
        while True:
            try:
                await self.tick(time.time())
            except Exception:  # noqa: BLE001 - one bad task must not stop the others
                log.exception("scheduler tick failed")
            due = self.store.rows("SELECT MIN(next_run) AS t FROM tasks WHERE enabled")[0]["t"]
            wait = min(30.0, max(0.5, due - time.time())) if due else 30.0
            self.changed.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.changed.wait(), wait)

    async def tick(self, now: float) -> None:
        for t in self.store.rows("SELECT * FROM tasks WHERE enabled AND next_run <= ?", now):
            late = now - t["next_run"] > self.grace_s
            if late or t["name"] in self.following:
                self._note(t, t["next_run"], "missed" if late else "skipped",
                           "Nano was not running." if late else "The previous run was still going.")
            else:
                await self.start(t, t["next_run"])
            upcoming = next_run(json.loads(t["spec"]), now)
            self.store.write("UPDATE tasks SET next_run = ?, enabled = ? WHERE name = ?", upcoming,
                             upcoming is not None, t["name"])

    def _note(self, t: dict[str, Any], due: float, status: str, report: str) -> None:
        now = time.time()
        self.store.write("INSERT OR IGNORE INTO runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                         f"{status}-{t['name']}-{int(due)}", t["name"], due, now, now, status, report)

    async def start(self, t: dict[str, Any], due: float) -> str:
        plan_id = f"schedule-{t['name']}-{int(t['created'])}-{int(due)}"
        args = {"name": t["name"], "goal": t["goal"],
                "context": f"This is a scheduled task that runs on its own; the time now is "
                           f"{datetime.now().astimezone():%A %Y-%m-%d %H:%M}. Your final reply is its report."}
        request = runtime_pb2.SubmitPlanRequest(
            plan_id=plan_id,
            tasks=[runtime_pb2.PlanTask(task_id="run", service="agents", operation="run", arguments=to_struct(args),
                                        timeout_ms=int(self.timeout_s * 1000) + 30_000, object_key=t["name"])],
            options=runtime_pb2.PlanOptions(labels={"source": "schedule", "schedule": t["name"],
                                                    "request": t["goal"][:200]}))
        try:
            await self.stub.SubmitPlan(request, timeout=15)
        except grpc.aio.AioRpcError as e:
            self._note(t, due, "failed", f"The runtime did not take the job: {e.code().name}")
            return plan_id
        self.store.write("INSERT OR IGNORE INTO runs VALUES (?, ?, ?, ?, NULL, 'running', '')",
                         plan_id, t["name"], due, time.time())
        self._follow(t["name"], plan_id)
        return plan_id

    def _follow(self, name: str, plan_id: str) -> None:
        task = self.following[name] = asyncio.create_task(self._wait(name, plan_id))
        task.add_done_callback(lambda _t: self.following.pop(name, None))

    async def _wait(self, name: str, plan_id: str) -> None:
        delay = 0.5
        while True:
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, 10)
            try:
                snap = await self.stub.GetPlan(runtime_pb2.GetPlanRequest(plan_id=plan_id), timeout=10)
            except grpc.aio.AioRpcError as e:
                if e.code() != grpc.StatusCode.NOT_FOUND:
                    continue  # the runtime is restarting; it resumes plans
                status, report = "failed", "The runtime no longer knows this run."
                break
            if snap.state in RUNNING:
                continue
            t = snap.tasks[0]
            out = from_struct(t.output) if t.HasField("output") else {}
            status = {"done": "done"}.get(out.get("status"), "failed")
            if t.state == common_pb2.TASK_STATE_CANCELLED:
                status = "cancelled"
            report = out.get("report") or t.error.message or status
            break
        self.store.write("UPDATE runs SET ended = ?, status = ?, report = ? WHERE plan_id = ?",
                         time.time(), status, report[:8000], plan_id)
        self.store.write("DELETE FROM runs WHERE name = ? AND plan_id NOT IN "
                         "(SELECT plan_id FROM runs WHERE name = ? ORDER BY started DESC LIMIT ?)",
                         name, name, KEEP_RUNS)


def build_daemon(*, runtime_addr: str | None = None, **daemon_kwargs: Any) -> ToolDaemon:
    d = ToolDaemon("schedule", version="0.1.0", **daemon_kwargs)
    env = os.environ
    addr = (runtime_addr or env.get("NANO_SCHEDULE_RUNTIME_ADDR", "127.0.0.1:50050")).removeprefix("http://")
    made: dict[str, Scheduler] = {}

    def scheduler() -> Scheduler:
        return made["it"]

    def get(name: str) -> dict[str, Any]:
        rows = scheduler().store.rows("SELECT * FROM tasks WHERE name = ?", slug(name))
        if not rows:
            known = [r["name"] for r in scheduler().store.rows("SELECT name FROM tasks ORDER BY name")]
            raise NotFound(f"no scheduled task {name!r}; there are: {known}")
        return rows[0]

    def view(t: dict[str, Any], runs: int = 1) -> dict[str, Any]:
        history = scheduler().store.rows("SELECT * FROM runs WHERE name = ? ORDER BY started DESC LIMIT ?",
                                         t["name"], runs)
        return {"name": t["name"], "goal": t["goal"], **json.loads(t["spec"]), "enabled": bool(t["enabled"]),
                "next_run": _iso(t["next_run"]) if t["enabled"] else None,
                "runs": [{"plan_id": r["plan_id"], "status": r["status"], "due": _iso(r["due"]),
                          "ended": _iso(r["ended"]), "report": r["report"]} for r in history]}

    named = {"type": "object", "required": ["name"], "properties": {"name": {"type": S}}}

    @d.operation(
        "create",
        description="Do something later or regularly. Exactly one of cron (minute hour day month weekday, local time), "
                    "every_minutes, at (local date and time, e.g. 2027-01-31 08:30). goal: a complete instruction. "
                    "An existing task with that name is replaced.",
        input_schema={
            "type": "object", "required": ["name", "goal"], "additionalProperties": False,
            "x-nano-effects": "persistent",
            "properties": {"name": {"type": S, "description": 'short, e.g. "morning-news"'}, "goal": {"type": S},
                           "cron": {"type": S}, "every_minutes": {"type": "integer"}, "at": {"type": S}},
        },
    )
    async def create(ctx: TaskContext, args: dict) -> dict:
        name, goal, when = slug(args["name"]), args["goal"].strip(), _when(args)
        if not name or not goal:
            raise InvalidInput("name and goal must not be empty")
        now = time.time()
        first = next_run(when, now)
        if first is None:
            raise InvalidInput(f"{args['at']} is in the past; it is {_iso(now)} now")
        store = scheduler().store
        replaced = store.write("DELETE FROM tasks WHERE name = ?", name) > 0
        if store.rows("SELECT COUNT(*) AS n FROM tasks")[0]["n"] >= MAX_TASKS:
            raise InvalidInput(f"there are already {MAX_TASKS} scheduled tasks; delete some")
        store.write("INSERT INTO tasks VALUES (?, ?, ?, 1, ?, ?)", name, goal, json.dumps(when), now, first)
        scheduler().changed.set()
        return {**view(get(name)), "replaced": replaced}

    @d.operation("list", description="Scheduled tasks: when they run next and how the last runs went.",
                 input_schema={"type": "object", "properties": {"runs": {"type": "integer",
                               "description": "past runs to include per task (default 1)"}}})
    async def list_(ctx: TaskContext, args: dict) -> dict:
        tasks = scheduler().store.rows("SELECT * FROM tasks ORDER BY enabled DESC, next_run, name")
        runs = max(0, min(int(args.get("runs") or 1), KEEP_RUNS))
        return {"tasks": [view(t, runs) for t in tasks], "now": _iso(time.time())}

    @d.operation("pause", description="Stop running a scheduled task, without deleting it.", input_schema=named)
    async def pause(ctx: TaskContext, args: dict) -> dict:
        name = get(args["name"])["name"]
        scheduler().store.write("UPDATE tasks SET enabled = 0 WHERE name = ?", name)
        return view(get(name))

    @d.operation("resume", description="Continue a paused task.", input_schema=named)
    async def resume(ctx: TaskContext, args: dict) -> dict:
        t = get(args["name"])
        upcoming = next_run(json.loads(t["spec"]), time.time())
        if upcoming is None:
            raise InvalidInput(f"{t['name']} was for a time that has passed; create it again")
        scheduler().store.write("UPDATE tasks SET enabled = 1, next_run = ? WHERE name = ?", upcoming, t["name"])
        scheduler().changed.set()
        return view(get(t["name"]))

    @d.operation("run", description="Run a scheduled task once, now, in the background.", input_schema=named)
    async def run(ctx: TaskContext, args: dict) -> dict:
        t = get(args["name"])
        if t["name"] in scheduler().following:
            raise InvalidInput(f"{t['name']} is already running")
        await scheduler().start(t, time.time())
        return view(t)

    @d.operation("delete", description="Delete a scheduled task and its history.",
                 input_schema={**named, "x-nano-effects": "destructive"})
    async def delete(ctx: TaskContext, args: dict) -> dict:
        name = get(args["name"])["name"]
        scheduler().store.write("DELETE FROM tasks WHERE name = ?", name)
        scheduler().store.write("DELETE FROM runs WHERE name = ? AND status != 'running'", name)
        return {"deleted": name}

    start, stop = d.start, d.stop

    async def start_with_scheduler(address: str = "127.0.0.1:0") -> int:
        channel = aio_channel(addr, [("grpc.max_receive_message_length", 64 << 20)])
        s = made["it"] = Scheduler(
            Store(d.state_dir / "schedule.sqlite3"), runtime_pb2_grpc.RuntimeServiceStub(channel),
            timeout_s=float(env.get("NANO_SCHEDULE_TIMEOUT_S") or 3600),
            grace_s=float(env.get("NANO_SCHEDULE_GRACE_H") or 6) * 3600)
        made["loop"], made["channel"] = asyncio.create_task(s.loop()), channel
        return await start(address)

    async def stop_with_scheduler(grace: float = 2.0) -> None:
        await stop(grace)
        for t in (made["loop"], *scheduler().following.values()):
            t.cancel()
        await made["channel"].close()
        scheduler().store.db.close()

    d.start, d.stop = start_with_scheduler, stop_with_scheduler
    d.scheduler = scheduler  # for tests
    return d


def main() -> None:
    build_daemon().main()


if __name__ == "__main__":
    main()
