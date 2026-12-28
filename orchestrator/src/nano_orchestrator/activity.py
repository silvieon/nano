"""The sub-agent tracker: which agents run, for whom, and what they are doing.

Nothing is stored for this. A sub-agent *is* an ``agents.run`` task, and each
step it takes is a plan whose labels name that task (``parent_task``), so the
tree can be read off the runtime's plan list by any ``nano-api`` replica.
"""

from __future__ import annotations

from typing import Any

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
