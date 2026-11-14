"""Probe daemon for distributed tests.

Every operation reports which instance ran it and how many times its
handler was invoked for the task (persisted in durable object storage), so
tests can observe routing, re-attachment and restart behaviour directly.
"""

from __future__ import annotations

import asyncio
import os

from nano_daemon import TaskContext, ToolDaemon, Transient

INSTANCE = os.environ.get("NANO_INSTANCE", "probe")
d = ToolDaemon("probe", version="test", heartbeat_interval=0.2)
d.instance_id = INSTANCE

KEY = {"type": "object", "properties": {"key": {"type": "string"}, "seconds": {"type": "number"}}}


def _count(ctx: TaskContext) -> int:
    runs = ctx.storage.get(f"runs:{ctx.task_id}:{ctx.attempt}", 0) + 1
    ctx.storage.put(f"runs:{ctx.task_id}:{ctx.attempt}", runs)
    return runs


@d.operation("whoami", object_key_argument="key", input_schema=KEY)
async def whoami(ctx: TaskContext, args):
    return {"instance": INSTANCE, "key": ctx.object_key}


@d.operation("sleep", long_running=True, pausable=True, object_key_argument="key", input_schema=KEY)
async def sleep(ctx: TaskContext, args):
    runs = _count(ctx)
    total = float(args.get("seconds", 1))
    steps = max(1, int(total / 0.05))
    for i in range(steps):
        await ctx.checkpoint()
        await asyncio.sleep(total / steps)
        if i % 5 == 0:
            ctx.progress((i + 1) / steps, "sleeping")
    return {"instance": INSTANCE, "runs": runs, "attempt": ctx.attempt, "echo": args.get("echo")}


@d.operation("resumable_sleep", long_running=True, resumable=True, input_schema=KEY)
async def resumable_sleep(ctx: TaskContext, args):
    runs = _count(ctx)
    total = float(args.get("seconds", 1))
    key = f"elapsed:{ctx.task_id}"
    elapsed = ctx.storage.get(key, 0.0)
    while elapsed < total:
        await asyncio.sleep(0.05)
        elapsed += 0.05
        ctx.storage.put(key, elapsed)
    return {"instance": INSTANCE, "runs": runs, "resumed": ctx.resumed, "attempt": ctx.attempt}


@d.operation("flaky", input_schema={"type": "object", "properties": {"failures": {"type": "integer"}}})
async def flaky(ctx: TaskContext, args):
    key = f"flaky:{ctx.task_id}"
    seen = ctx.storage.get(key, 0)
    ctx.storage.put(key, seen + 1)
    if seen < int(args.get("failures", 1)):
        raise Transient(f"failure {seen + 1}")
    return {"attempt": ctx.attempt, "instance": INSTANCE}


@d.operation("exclusive_hold", object_key_argument="key", exclusive=True, input_schema=KEY)
async def exclusive_hold(ctx: TaskContext, args):
    active = ctx.storage.get("active", 0) + 1
    ctx.storage.put("active", active)
    ctx.storage.put("peak", max(active, ctx.storage.get("peak", 0)))
    await asyncio.sleep(float(args.get("seconds", 0.1)))
    ctx.storage.put("active", ctx.storage.get("active") - 1)
    return {"instance": INSTANCE, "peak": ctx.storage.get("peak")}


if __name__ == "__main__":
    d.main()
