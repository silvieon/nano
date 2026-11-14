"""``nano`` command line: plan with the LLM, submit to the runtime, observe.

    nano run "Check the printer and save a status report"      # plan + submit + watch
    nano run --detach "..."                                    # set and forget: prints plan id
    nano submit graph.json                                     # submit a stored ExecutionGraph
    nano watch <plan-id> [--after N]                           # resume watching at any time
    nano status <plan-id>
    nano cancel <plan-id>
    nano pause|resume <plan-id> <task-id>
    nano services
    nano plans

The runtime address comes from ``--runtime`` or ``NANO_RUNTIME_ADDR``
(default ``127.0.0.1:50050``).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from google.protobuf import json_format

from .compiler import compile_execution_graph
from .models import ExecutionGraph
from .runtime_client import (
    PLAN_TERMINAL,
    RuntimeClient,
    plan_state_name,
    task_state_name,
)


def _print_event(event) -> None:
    kind = event.WhichOneof("payload")
    seq = f"{event.sequence:>4}" if event.sequence else "   ·"
    if kind == "task_state":
        ts = event.task_state
        line = f"{seq} {task_state_name(ts.state):<10} {event.task_id}"
        if ts.attempt:
            line += f"  #{ts.attempt}"
        if ts.message:
            line += f"  {ts.message}"
        if ts.HasField("error") and ts.error.code:
            line += f"  [{ts.error.code}] {ts.error.message}"
        print(line, flush=True)
    elif kind == "tool_event":
        te = event.tool_event
        sub = te.WhichOneof("payload")
        if sub == "progress":
            print(f"{seq} PROGRESS   {event.task_id}  {te.progress.progress:6.1%}  {te.progress.message}", flush=True)
        elif sub == "status":
            print(f"{seq} DAEMON     {event.task_id}  {task_state_name(te.status.state)}  {te.status.message}", flush=True)
    elif kind == "plan_state":
        print(f"{seq} PLAN       {plan_state_name(event.plan_state.state)}", flush=True)


def _print_snapshot(snapshot, show_outputs: bool = True) -> None:
    print(f"plan {snapshot.plan_id}: {plan_state_name(snapshot.state)}")
    for t in snapshot.tasks:
        extra = f" @ {t.endpoint}" if t.endpoint else ""
        print(f"  {task_state_name(t.state):<10} {t.task_id} [{t.service}.{t.operation}] attempt={t.attempt}{extra}")
        if t.HasField("error") and t.error.code:
            print(f"             error: [{t.error.code}] {t.error.message}")
        if show_outputs and t.HasField("output"):
            out = json.dumps(json_format.MessageToDict(t.output), ensure_ascii=False)
            print(f"             output: {out[:400]}{'…' if len(out) > 400 else ''}")


def _watch(client: RuntimeClient, plan_id: str, after: int = 0) -> int:
    for event in client.events(plan_id, after=after):
        _print_event(event)
    snapshot = client.plan_snapshot(plan_id)
    print()
    _print_snapshot(snapshot)
    return 0 if plan_state_name(snapshot.state) == "SUCCEEDED" else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nano", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runtime", default=os.environ.get("NANO_RUNTIME_ADDR", "127.0.0.1:50050"))
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="plan a request with the LLM and submit it")
    p.add_argument("request")
    p.add_argument("--detach", action="store_true", help="return immediately after submission")
    p.add_argument("--no-catalog", action="store_true", help="do not constrain planning to deployed tools")
    p.add_argument("--plan-id")

    p = sub.add_parser("submit", help="submit an ExecutionGraph JSON file")
    p.add_argument("graph", type=Path)
    p.add_argument("--detach", action="store_true")
    p.add_argument("--plan-id")

    for name in ("watch", "status", "cancel"):
        p = sub.add_parser(name)
        p.add_argument("plan_id")
        if name == "watch":
            p.add_argument("--after", type=int, default=0)

    for name in ("pause", "resume"):
        p = sub.add_parser(name)
        p.add_argument("plan_id")
        p.add_argument("task_id")

    sub.add_parser("services", help="list registered daemons and their operations")
    p = sub.add_parser("plans", help="list recent plans")
    p.add_argument("--active", action="store_true")

    args = parser.parse_args(argv)
    client = RuntimeClient(args.runtime)

    if args.cmd == "run":
        from .llm import load_llm_client
        from .planning import PlanningError, plan_request

        catalog = None if args.no_catalog else client.catalog()
        try:
            result = plan_request(args.request, load_llm_client(), catalog=catalog)
        except PlanningError as e:
            print(f"planning failed: {e}", file=sys.stderr)
            for f in e.context.failures:
                print(f"  [{f.code}] {f.node_id or 'graph'}: {f.message}", file=sys.stderr)
            return 2
        plan_id = client.submit(result.plan, plan_id=args.plan_id, labels={"request": args.request[:200]})
        print(f"submitted plan {plan_id} ({len(result.plan.tasks)} tasks)", flush=True)
        return 0 if args.detach else _watch(client, plan_id)

    if args.cmd == "submit":
        graph = ExecutionGraph.model_validate_json(args.graph.read_text(encoding="utf-8"))
        plan_id = client.submit(compile_execution_graph(graph), plan_id=args.plan_id)
        print(f"submitted plan {plan_id}", flush=True)
        return 0 if args.detach else _watch(client, plan_id)

    if args.cmd == "watch":
        return _watch(client, args.plan_id, args.after)

    if args.cmd == "status":
        snapshot = client.plan_snapshot(args.plan_id)
        _print_snapshot(snapshot)
        return 0 if snapshot.state in PLAN_TERMINAL else 3

    if args.cmd == "cancel":
        print("cancellation requested" if client.cancel(args.plan_id) else "plan is not running")
        return 0

    if args.cmd in ("pause", "resume"):
        ok = client.control_task(args.plan_id, args.task_id, args.cmd)
        print(f"{args.cmd}: {'accepted' if ok else 'rejected'}")
        return 0 if ok else 1

    if args.cmd == "services":
        for s in client.list_services():
            print(f"{s.service}  ({s.source}; {len(s.endpoints)} endpoint(s))")
            for ep in s.endpoints:
                print(f"    {ep}")
            for op in s.descriptor.operations:
                flags = [f for f, on in (("long", op.long_running), ("exclusive", op.exclusive), ("resumable", op.resumable)) if on]
                key = f" key={op.object_key_argument}" if op.object_key_argument else ""
                print(f"  - {op.name}{key} {' '.join(flags)}: {op.description}")
        return 0

    if args.cmd == "plans":
        for p in client.list_plans(active_only=args.active):
            print(f"{p['plan_id']}  {p.get('state', '').removeprefix('PLAN_STATE_')}  tasks={len(p.get('tasks', []))}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
