"""Nano PronsoleD adapter daemon.

Each printer is a durable object (``object_key = printer``):

* every operation for a printer is routed to the one adapter instance that
  owns it (the pod running next to that printer's PronsoleD);
* ``print`` is ``exclusive``: a second print for the same printer queues
  behind the first instead of colliding on the serial port;
* ``print`` is ``resumable``: if the adapter restarts mid-print, the job's
  checkpoint in object storage lets it re-attach to monitoring instead of
  re-sending ``load``/``print``;
* ``print`` is pausable/cancellable via the runtime's ControlTask.

Configuration (TOML ``NANO_PRONSOLE_CONFIG``)::

    [pronsole]
    default_printer = "mk3"
    allow_raw_send = true
    poll_interval_s = 10

    [printers.mk3]
    address = "/var/lib/pronsoled/pronsoled.sock"   # or tcp://host:port

Single-printer shortcut: ``PRONSOLED_SOCKET=/path/pronsoled.sock`` or
``NANO_PRONSOLE_ADDR=tcp://host:port``.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

from nano_daemon import (
    InvalidInput,
    NotFound,
    PermissionDenied,
    ResourceExhausted,
    TaskContext,
    ToolDaemon,
    load_config,
)

from .client import PronsoleClient, parse_position, parse_status, parse_temperatures

PRINTER = {"printer": {"type": "string"}}


class Settings:
    def __init__(self, data: dict[str, Any] | None = None, env: dict[str, str] | None = None) -> None:
        data = data or {}
        env = dict(os.environ if env is None else env)
        section = data.get("pronsole", {})
        self.printers: dict[str, str] = {
            name: p["address"] for name, p in data.get("printers", {}).items()
        }
        single = env.get("NANO_PRONSOLE_ADDR") or env.get("PRONSOLED_SOCKET")
        if single:
            self.printers.setdefault("default", single)
        if not self.printers:
            self.printers["default"] = "/var/lib/pronsoled/pronsoled.sock"
        self.default_printer = section.get("default_printer") or next(iter(self.printers))
        self.allow_raw_send = bool(section.get("allow_raw_send", True))
        self.poll_interval_s = float(env.get("NANO_PRONSOLE_POLL_S") or section.get("poll_interval_s", 10))
        self.timeout_s = float(section.get("timeout_s", 10))


def build_daemon(settings: Settings | None = None, **daemon_kwargs: Any) -> ToolDaemon:
    st = settings or Settings(load_config("pronsole"))
    clients = {name: PronsoleClient(addr, st.timeout_s) for name, addr in st.printers.items()}
    d = ToolDaemon("pronsole", version="0.2.0", **daemon_kwargs)

    def client_for(ctx: TaskContext, args: dict[str, Any]) -> tuple[str, PronsoleClient]:
        name = args.get("printer") or ctx.object_key or st.default_printer
        if name not in clients:
            raise NotFound(f"unknown printer {name!r}; configured: {sorted(clients)}")
        return name, clients[name]

    @d.operation(
        "printers",
        description="List printers this adapter instance can reach.",
    )
    async def printers(ctx, args):
        return {"printers": sorted(clients), "default": st.default_printer}

    @d.operation(
        "status",
        description="Printer status: whether it is printing, progress and ETA text.",
        object_key_argument="printer",
        input_schema={"type": "object", "properties": PRINTER},
    )
    async def status(ctx, args):
        name, c = client_for(ctx, args)
        s = parse_status(await c.command("eta"))
        job = ctx.storage.get("current_job")
        return {"printer": name, **s, "current_job": job}

    @d.operation(
        "temperature",
        description="Hotend and bed temperatures (M105).",
        object_key_argument="printer",
        input_schema={"type": "object", "properties": PRINTER},
    )
    async def temperature(ctx, args):
        name, c = client_for(ctx, args)
        lines = await c.command("M105")
        return {"printer": name, "temperatures": parse_temperatures(lines), "raw": lines}

    @d.operation(
        "position",
        description="Current toolhead position (M114).",
        object_key_argument="printer",
        input_schema={"type": "object", "properties": PRINTER},
    )
    async def position(ctx, args):
        name, c = client_for(ctx, args)
        lines = await c.command("M114")
        return {"printer": name, "position": parse_position(lines), "raw": lines}

    @d.operation(
        "send",
        description="Send one raw pronsole/G-code command and return its output lines.",
        object_key_argument="printer",
        input_schema={
            "type": "object",
            "required": ["command"],
            "properties": {**PRINTER, "command": {"type": "string"}},
        },
    )
    async def send(ctx, args):
        if not st.allow_raw_send:
            raise PermissionDenied("raw commands are disabled (pronsole.allow_raw_send)")
        command = args["command"].strip()
        if not command or "\n" in command:
            raise InvalidInput("command must be a single non-empty line")
        name, c = client_for(ctx, args)
        return {"printer": name, "command": command, "output": await c.command(command)}

    async def _pause(ctx: TaskContext) -> None:
        _, c = client_for(ctx, ctx_args(ctx))
        await c.command("pause")

    async def _resume(ctx: TaskContext) -> None:
        _, c = client_for(ctx, ctx_args(ctx))
        await c.command("resume")

    def ctx_args(ctx: TaskContext) -> dict[str, Any]:
        return {"printer": ctx.object_key or st.default_printer}

    @d.operation(
        "print",
        description=(
            "Start a G-code print (path on the printer host) and, by default, "
            "monitor it to completion with progress events."
        ),
        long_running=True,
        object_key_argument="printer",
        exclusive=True,
        resumable=True,
        pausable=True,
        input_schema={
            "type": "object",
            "required": ["file"],
            "properties": {
                **PRINTER,
                "file": {"type": "string"},
                "wait": {"type": "boolean"},
                "poll_interval_s": {"type": "number"},
            },
        },
    )
    async def print_job(ctx: TaskContext, args: dict[str, Any]):
        name, c = client_for(ctx, args)
        interval = float(args.get("poll_interval_s") or st.poll_interval_s)
        job_key = f"job:{ctx.task_id}:{ctx.attempt}"
        job = ctx.storage.get(job_key)

        if job is None:
            # Fresh start (or a restart before the print command was sent).
            current = parse_status(await c.command("eta"))
            if current["printing"]:
                raise ResourceExhausted(
                    f"printer {name!r} is busy: {current['text'] or 'printing'}",
                    code="PRINTER_BUSY",
                )
            await c.command(f"load {args['file']}")
            await c.command("print")
            job = {"file": args["file"], "started_at": time.time(), "printer": name}
            ctx.storage.put_many({job_key: job, "current_job": {"task_id": ctx.task_id, **job}})
            ctx.progress(0.0, f"print started on {name}", "printing")
        else:
            ctx.progress(0.0, f"re-attached to running print on {name}", "printing")

        if args.get("wait") is False:
            return {"printer": name, "file": args["file"], "state": "started", "started_at": job["started_at"]}

        while True:
            await ctx.checkpoint()  # honours pause/cancel
            s = parse_status(await c.command("eta"))
            if not s["printing"]:
                break
            ctx.progress(s["progress"] or 0.0, s["text"], "printing")
            await asyncio.sleep(interval)
        ctx.storage.delete("current_job")
        duration = time.time() - job["started_at"]
        ctx.progress(1.0, "print finished", "done")
        return {"printer": name, "file": job["file"], "state": "finished", "duration_s": round(duration, 1)}

    async def _cancel_print(ctx: TaskContext) -> None:
        # PronsoleD's abort pauses the print; mirror that and clear the job.
        _, c = client_for(ctx, ctx_args(ctx))
        try:
            await c.command("pause")
        finally:
            ctx.storage.delete("current_job")

    d.hooks("print", on_pause=_pause, on_resume=_resume, on_cancel=_cancel_print)

    @d.operation(
        "pause",
        description="Pause the current print (for prints started with wait=false).",
        object_key_argument="printer",
        input_schema={"type": "object", "properties": PRINTER},
    )
    async def pause(ctx, args):
        name, c = client_for(ctx, args)
        return {"printer": name, "output": await c.command("pause")}

    @d.operation(
        "resume",
        description="Resume a paused print.",
        object_key_argument="printer",
        input_schema={"type": "object", "properties": PRINTER},
    )
    async def resume(ctx, args):
        name, c = client_for(ctx, args)
        return {"printer": name, "output": await c.command("resume")}

    @d.operation(
        "abort",
        description="Abort the current print (PronsoleD semantics: pauses it).",
        object_key_argument="printer",
        input_schema={"type": "object", "properties": PRINTER},
    )
    async def abort(ctx, args):
        name, c = client_for(ctx, args)
        out = await c.command("pause")
        ctx.storage.delete("current_job")
        return {"printer": name, "output": out, "note": "print paused; PronsoleD abort = pause"}

    return d


def main() -> None:
    build_daemon().main()


if __name__ == "__main__":
    main()
