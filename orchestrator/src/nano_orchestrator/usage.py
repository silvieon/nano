"""Counting model calls: what a turn used, and recording it.

An LLM client that has a ``meter`` attribute adds every response's token
counts to it. :func:`run_chat` gives each turn its own meter and stores the
result with the memory daemon (``memory.usage_add``), the one place that all
``nano-api`` replicas and sub-agent pods share. ``GET /v1/usage`` reads it.
"""

from __future__ import annotations

import copy
import threading
from typing import Any

from .models import RuntimePlan, RuntimeTask

FIELDS = ("calls", "input_tokens", "output_tokens", "seconds")


class Meter:
    """Totals per model. Written from worker threads."""

    def __init__(self) -> None:
        self._models: dict[str, dict[str, float]] = {}
        self._lock = threading.Lock()

    def add(self, model: str, usage: dict[str, Any] | None, seconds: float = 0.0) -> None:
        """``usage`` as OpenAI-compatible endpoints report it; endpoints that do not still count as calls."""
        usage = usage or {}
        row = {"calls": 1, "input_tokens": usage.get("prompt_tokens") or 0,
               "output_tokens": usage.get("completion_tokens") or 0, "seconds": seconds}
        with self._lock:
            total = self._models.setdefault(model or "unknown", dict.fromkeys(FIELDS, 0))
            for f in FIELDS:
                total[f] += row[f]

    def rows(self, since: list[dict[str, Any]] = ()) -> list[dict[str, Any]]:
        """One row per model, minus an earlier result of ``rows()``."""
        before = {r["model"]: r for r in since}
        with self._lock:
            out = [{"model": m, **{f: t[f] - before.get(m, {}).get(f, 0) for f in FIELDS}}
                   for m, t in self._models.items()]
        return [{**r, "seconds": round(r["seconds"], 2)} for r in out if r["calls"]]

    def totals(self, since: list[dict[str, Any]] = ()) -> dict[str, Any]:
        rows = self.rows(since)
        return {f: round(sum(r[f] for r in rows), 2) if f == "seconds" else int(sum(r[f] for r in rows))
                for f in FIELDS}


def metered(llm: Any, meter: Meter) -> Any:
    """``llm`` counting into ``meter``; the shared client itself stays untouched."""
    if not hasattr(llm, "meter"):
        return llm
    llm = copy.copy(llm)
    llm.meter = meter
    return llm


def usage_plan(rows: list[dict[str, Any]], source: str, name: str = "") -> RuntimePlan:
    return RuntimePlan(tasks=[RuntimeTask(id="usage", service="memory", operation="usage_add", timeout_ms=10_000,
                                          arguments={"source": source, "name": name, "rows": rows})])


def report_plan(days: int) -> RuntimePlan:
    return RuntimePlan(tasks=[RuntimeTask(id="usage", service="memory", operation="usage_report", timeout_ms=10_000,
                                          arguments={"days": days})])
