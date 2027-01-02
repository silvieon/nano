"""What Nano is doing: the sub-agent tracker, and the actions of every layer.

Nothing is stored for this. A sub-agent *is* an ``agents.run`` task, and each
step it takes is a plan whose labels name that task (``parent_task``), so the
tree can be read off the runtime's plan list by any ``nano-api`` replica.

A *run* is a chat turn, or an ``agents.run`` plan that no chat turn started (a
scheduled task, the API). Its actions are in the memory daemon and in the event
streams of its ``agents.run`` tasks (see trace.py).
"""

from __future__ import annotations

from typing import Any

from .contracts import Action
from .trace import clipped

BACKGROUND = ("usage", "chat.memory", "agent.look")  # Nano's own bookkeeping plans


def _step(plan: dict[str, Any]) -> dict[str, Any]:
    labels = plan["labels"]
    return {
        "plan_id": plan["plan_id"],
        "state": plan["state"],
        "created_unix_ms": plan["created_unix_ms"],
        "updated_unix_ms": plan["updated_unix_ms"],
        "what": labels.get("what") or ", ".join(f"{t['service']}.{t['operation']}" for t in plan["tasks"]),
        "errors": [t["error"]["message"] or t["error"]["code"] for t in plan["tasks"] if t["error"]],
    }


def agents(plans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sub-agents found in ``plans`` (as :func:`api.plan_json` returns them), newest first."""
    children: dict[str, list[dict[str, Any]]] = {}
    for p in plans:
        if p["labels"].get("source") == "agent" and p["labels"].get("parent_task"):
            children.setdefault(p["labels"]["parent_task"], []).append(p)
    out = []
    for p in plans:
        for t in p["tasks"]:
            if (t["service"], t["operation"]) != ("agents", "run"):
                continue
            mine = sorted(children.get(f"{p['plan_id']}/{t['task_id']}", []), key=lambda c: c["created_unix_ms"])
            result, labels = t["output"] or {}, p["labels"]
            used = result.get("usage") or {}
            live = [int(c["labels"].get("tokens") or 0) for c in mine]
            out.append({
                "plan_id": p["plan_id"],
                "task_id": t["task_id"],
                "run": labels.get("chat.turn") or p["plan_id"],  # in /v1/activity
                "name": result.get("name") or t["object_key"] or t["task_id"],
                "state": t["state"],
                # A sub-agent can finish its task and still report that it needs something.
                "status": result.get("status") or t["state"].lower(),
                "goal": next((c["labels"]["goal"] for c in mine if c["labels"].get("goal")), labels.get("request", "")),
                "source": "schedule" if labels.get("schedule") else labels.get("source", "api"),
                "schedule": labels.get("schedule"),
                "request": labels.get("request", ""),
                "created_unix_ms": p["created_unix_ms"],
                "updated_unix_ms": max([p["updated_unix_ms"], *(c["updated_unix_ms"] for c in mine)]),
                "tokens": int(used.get("input_tokens", 0) + used.get("output_tokens", 0)) or max(live, default=0),
                "report": result.get("report", ""),
                "error": t["error"],
                "steps": [_step(c) for c in mine],
            })
    return sorted(out, key=lambda a: a["created_unix_ms"], reverse=True)


THINKING_S = 330  # a turn without a plan running can still be waiting for the model for this long


def runs(turns: list[dict[str, Any]], plans: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    """Recorded chat turns and stand-alone sub-agent plans, newest first."""
    active = {p["labels"].get("chat.turn") for p in plans if p["state"] in ("PENDING", "RUNNING")}
    out = []
    for t in turns:
        live = not t["done"] and (t["run"] in active or now - t["updated"] < THINKING_S)
        out.append({"id": t["run"], "source": t["source"], "request": t["request"],
                    "state": "SUCCEEDED" if t["done"] else "RUNNING" if live else "CUT_OFF",
                    "created_unix_ms": int(t["created"] * 1000), "updated_unix_ms": int(t["updated"] * 1000)})
    known = {r["id"] for r in out}
    for p in plans:
        labels = p["labels"]
        if labels.get("chat.turn") in known or not any(
                (t["service"], t["operation"]) == ("agents", "run") for t in p["tasks"]):
            continue
        out.append({"id": p["plan_id"], "source": "schedule" if labels.get("schedule") else labels.get("source", "api"),
                    "request": labels.get("schedule") or labels.get("request") or labels.get("what", ""), "state": p["state"],
                    "created_unix_ms": p["created_unix_ms"], "updated_unix_ms": p["updated_unix_ms"]})
    return sorted(out, key=lambda r: r["created_unix_ms"], reverse=True)


def plan_view(plan: dict[str, Any]) -> dict[str, Any]:
    """The state of a plan that an action started, with results cut to what fits a list."""
    return {"plan_id": plan["plan_id"], "state": plan["state"], "updated_unix_ms": plan["updated_unix_ms"], "tasks": [
        {k: t[k] for k in ("task_id", "service", "operation", "state", "attempt", "depends_on", "error")}
        | {"output": clipped(t["output"], 600)} for t in plan["tasks"]]}


def agent_tasks(plan: dict[str, Any]) -> list[str]:
    return [t["task_id"] for t in plan["tasks"] if (t["service"], t["operation"]) == ("agents", "run")]


def ordered(actions: list[Action]) -> list[dict[str, Any]]:
    unique = {a.id: a for a in actions}  # a retried task tells its story again
    return [a.model_dump(mode="json") for a in sorted(unique.values(), key=lambda a: a.at_unix_ms)]
