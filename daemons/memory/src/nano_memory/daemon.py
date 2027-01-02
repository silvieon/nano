"""Nano memory daemon: durable, categorized long-term memory.

Memory is organized into **categories** (devices, networks, people,
preferences, places, procedures, facts, plus any custom category). Each
entry has a stable ``key`` within its category, a ``title``, free-form
structured ``data``, and ``tags``. Writes merge by default, so discovering a
device again refreshes it without losing what the user told Nano about it
(e.g. ``confirmed`` or a friendly name).

The orchestrator queries memory at the start of every chat turn, before
planning, so known devices, preferences and facts are used instead of being
rediscovered or asked for again.

``confirmed`` records the user's permission, so ``remember`` ignores it;
only ``confirm``, which planners cannot call, sets it.

``usage_add`` and ``usage_report`` keep the count of model calls (see
``nano_orchestrator.usage``). They are for Nano itself (``x-nano-internal``):
planners do not see them. So are ``trace_add``, ``trace_list`` and ``trace_get``,
the record of what each layer did (``nano_orchestrator.trace``).

Storage is one SQLite database in the daemon's state directory (run one
replica; it is the system of record).
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from nano_daemon import InvalidInput, NotFound, TaskContext, ToolDaemon

S = "string"
KEEP_RUNS = 500  # chat turns whose actions are kept

CATEGORIES: dict[str, str] = {
    "devices": "Physical or network devices: printers, cameras, NAS, routers, sensors. "
               "data: kind, name, manufacturer, model, protocols [{protocol, uri}], confirmed, last_seen.",
    "networks": "Networks and subnets Nano knows about, and what they are for.",
    "people": "People the user mentions: names, roles, contact preferences.",
    "preferences": "How the user wants things done (default printer, formats, units, tone).",
    "places": "Locations, rooms and what is in them.",
    "procedures": "Multi-step procedures the user taught Nano or that worked before.",
    "sites": "Websites the user lets Nano click and type on. Written only by Nano itself.",
    "facts": "Other durable facts worth remembering.",
}
_CATEGORY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9._:/-]*")
_STOP = {"the", "a", "an", "to", "on", "in", "of", "for", "and", "or", "my", "me", "this", "that", "it",
         "is", "with", "from", "please", "can", "you", "i", "what", "do", "be", "at", "by"}


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:64] or "entry"


def terms(text: str) -> list[str]:
    words = _WORD_RE.findall(text.lower())
    out = [w for w in words if w not in _STOP]
    # Light stemming so "printers" finds "printer".
    return [w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in out]


class MemoryStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS entries (
                    category TEXT NOT NULL,
                    key TEXT NOT NULL,
                    title TEXT NOT NULL,
                    data TEXT NOT NULL,
                    tags TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT '',
                    created REAL NOT NULL,
                    updated REAL NOT NULL,
                    PRIMARY KEY (category, key)
                );
                CREATE INDEX IF NOT EXISTS entries_updated ON entries(updated);
                CREATE TABLE IF NOT EXISTS usage (
                    task_id TEXT NOT NULL,
                    ts REAL NOT NULL,
                    source TEXT NOT NULL,
                    name TEXT NOT NULL,
                    model TEXT NOT NULL,
                    calls INTEGER NOT NULL,
                    input_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL,
                    seconds REAL NOT NULL,
                    PRIMARY KEY (task_id, model)
                );
                CREATE INDEX IF NOT EXISTS usage_ts ON usage(ts);
                CREATE TABLE IF NOT EXISTS runs (
                    run TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    request TEXT NOT NULL,
                    created REAL NOT NULL,
                    updated REAL NOT NULL,
                    done INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS runs_created ON runs(created);
                CREATE TABLE IF NOT EXISTS actions (
                    id TEXT PRIMARY KEY,
                    run TEXT NOT NULL,
                    at INTEGER NOT NULL,
                    json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS actions_run ON actions(run, at);
                """
            )

    @staticmethod
    def _row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "category": r["category"],
            "key": r["key"],
            "title": r["title"],
            "data": json.loads(r["data"]),
            "tags": json.loads(r["tags"]),
            "source": r["source"],
            "created": r["created"],
            "updated": r["updated"],
        }

    def get(self, category: str, key: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM entries WHERE category=? AND key=?", (category, key)).fetchone()
        return self._row(r) if r else None

    def put(self, category: str, key: str, title: str | None, data: dict[str, Any], tags: list[str],
            source: str, merge: bool) -> tuple[dict[str, Any], bool]:
        now = time.time()
        with self._lock:
            r = self._db.execute("SELECT * FROM entries WHERE category=? AND key=?", (category, key)).fetchone()
            created = r is None
            if r is not None and merge:
                old = self._row(r)
                data = {**old["data"], **data}
                tags = sorted(set(old["tags"]) | set(tags))
                title = title or old["title"]
                first = old["created"]
            else:
                first = now if r is None else r["created"]
                tags = sorted(set(tags))
            title = title or key
            self._db.execute(
                "INSERT OR REPLACE INTO entries (category, key, title, data, tags, source, created, updated) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (category, key, title, json.dumps(data, sort_keys=True, default=str), json.dumps(tags),
                 source, first, now),
            )
            self._db.commit()
        return self.get(category, key), created

    def delete(self, category: str, key: str) -> bool:
        with self._lock:
            cur = self._db.execute("DELETE FROM entries WHERE category=? AND key=?", (category, key))
            self._db.commit()
        return cur.rowcount > 0

    def all(self, category: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if category:
                rows = self._db.execute("SELECT * FROM entries WHERE category=? ORDER BY updated DESC",
                                        (category,)).fetchall()
            else:
                rows = self._db.execute("SELECT * FROM entries ORDER BY updated DESC").fetchall()
        return [self._row(r) for r in rows]

    def trace_add(self, run: str, source: str, request: str, actions: list[dict[str, Any]], done: bool) -> None:
        now = time.time()
        with self._lock:
            self._db.execute(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(run) DO UPDATE SET "
                "updated = excluded.updated, done = MAX(done, excluded.done)", (run, source, request, now, now, int(done)))
            self._db.executemany(
                "INSERT OR IGNORE INTO actions VALUES (?, ?, ?, ?)",
                [(str(a["id"]), run, int(a["at"]), str(a["json"])) for a in actions])
            old = "SELECT run FROM runs ORDER BY created DESC LIMIT -1 OFFSET ?"
            self._db.execute(f"DELETE FROM actions WHERE run IN ({old})", (KEEP_RUNS,))
            self._db.execute(f"DELETE FROM runs WHERE run IN ({old})", (KEEP_RUNS,))
            self._db.commit()

    def trace_list(self, limit: int) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._db.execute(
                "SELECT * FROM runs ORDER BY created DESC LIMIT ?", (limit,))]

    def trace_get(self, run: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM runs WHERE run = ?", (run,)).fetchone()
            rows = self._db.execute("SELECT json FROM actions WHERE run = ? ORDER BY at, rowid", (run,)).fetchall()
        return {**dict(r), "actions": [a["json"] for a in rows]} if r else None

    def usage_add(self, task_id: str, source: str, name: str, rows: list[dict[str, Any]]) -> None:
        """Keyed by task, so a retried task is counted once."""
        now = time.time()
        with self._lock:
            self._db.executemany(
                "INSERT OR IGNORE INTO usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(task_id, now, source, name, str(r.get("model") or "unknown"),
                  *(max(0, r.get(k) or 0) for k in ("calls", "input_tokens", "output_tokens", "seconds")))
                 for r in rows])
            self._db.commit()

    def usage_report(self, days: int) -> dict[str, Any]:
        sums = "SUM(calls) calls, SUM(input_tokens) input_tokens, SUM(output_tokens) output_tokens, SUM(seconds) seconds"
        # Whole local days, today included.
        since = "CAST(strftime('%s', 'now', 'localtime', 'start of day', ?, 'utc') AS REAL)"
        arg = f"-{days - 1} days"
        groups = {"by_day": "date(ts, 'unixepoch', 'localtime')", "by_model": "model", "by_source": "source",
                  "by_agent": "name"}
        out: dict[str, Any] = {"days": days}
        with self._lock:
            out["today"] = time.strftime("%Y-%m-%d")
            out["total"] = dict(self._db.execute(
                f"SELECT {sums} FROM usage WHERE ts >= {since}", (arg,)).fetchone())
            for key, expr in groups.items():
                where = "AND name != ''" if key == "by_agent" else ""
                order = "1" if key == "by_day" else "SUM(input_tokens + output_tokens) DESC"
                out[key] = [dict(r) for r in self._db.execute(
                    f"SELECT {expr} AS key, {sums} FROM usage WHERE ts >= {since} {where} "
                    f"GROUP BY 1 ORDER BY {order} LIMIT 400", (arg,))]
        out["total"] = {k: v or 0 for k, v in out["total"].items()}
        return out

    def counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._db.execute("SELECT category, COUNT(*) AS n FROM entries GROUP BY category").fetchall()
        return {r["category"]: r["n"] for r in rows}


def _flatten(value: Any) -> str:
    if isinstance(value, dict):
        return " ".join(f"{k} {_flatten(v)}" for k, v in value.items())
    if isinstance(value, list):
        return " ".join(_flatten(v) for v in value)
    return str(value)


def _matches(entry: dict[str, Any], where: dict[str, Any]) -> bool:
    for k, want in where.items():
        have = entry["data"].get(k)
        if isinstance(have, list):
            if want not in have:
                return False
        elif have != want:
            return False
    return True


def score(entry: dict[str, Any], query_terms: list[str]) -> float:
    if not query_terms:
        return 1.0
    title = set(terms(entry["title"] + " " + entry["key"]))
    tags = set(terms(" ".join(entry["tags"])))
    body = set(terms(_flatten(entry["data"])))
    s = 0.0
    for t in query_terms:
        if t in title:
            s += 3
        if t in tags:
            s += 2
        if t in body:
            s += 1
        elif any(t in b for b in body):  # substring (e.g. an IP inside a URI)
            s += 0.5
    return s


def _without_permission(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if k != "confirmed"}


def validate_category(category: str) -> str:
    category = (category or "").strip().lower()
    if not _CATEGORY_RE.match(category):
        raise InvalidInput(f"invalid category {category!r}: use lowercase letters, digits, '-' or '_'")
    return category


def build_daemon(**daemon_kwargs: Any) -> ToolDaemon:
    d = ToolDaemon("memory", version="0.2.0", **daemon_kwargs)
    store: MemoryStore | None = None

    def db() -> MemoryStore:
        nonlocal store
        if store is None:
            store = MemoryStore(d.state_dir / "memory.sqlite3")
        return store

    entry_schema = {
        "type": "object",
        "properties": {
            "key": {"type": S}, "title": {"type": S},
            "tags": {"type": "array", "items": {"type": S}},
        },
        "description": "Other fields are stored as the entry's data.",
    }

    @d.operation(
        "categories",
        description="List memory categories, what each is for, and how many entries each holds.",
        input_schema={"type": "object", "properties": {}},
    )
    async def categories(ctx: TaskContext, args: dict) -> dict:
        counts = await asyncio.to_thread(db().counts)
        cats = [{"category": c, "description": desc, "entries": counts.get(c, 0)} for c, desc in CATEGORIES.items()]
        cats += [{"category": c, "description": "custom", "entries": n}
                 for c, n in sorted(counts.items()) if c not in CATEGORIES]
        return {"categories": cats}

    @d.operation(
        "remember",
        description="Store or update one entry in a category (merges into an existing entry by default).",
        input_schema={
            "type": "object", "required": ["category"],
            "properties": {
                "category": {"type": S, "description": f"one of {sorted(CATEGORIES)} or a custom name"},
                "key": {"type": S, "description": "stable id within the category; default: slug of title"},
                "title": {"type": S},
                "data": {"type": "object"},
                "tags": {"type": "array", "items": {"type": S}},
                "merge": {"type": "boolean", "description": "merge with existing data (default true)"},
            },
        },
    )
    async def remember(ctx: TaskContext, args: dict) -> dict:
        category = validate_category(args["category"])
        title = args.get("title")
        key = args.get("key") or (slug(title) if title else None)
        if not key:
            raise InvalidInput("provide a key or a title")
        entry, created = await asyncio.to_thread(
            db().put, category, key, title, _without_permission(args.get("data") or {}), list(args.get("tags") or []),
            f"task:{ctx.task_id}", args.get("merge", True),
        )
        return {"entry": entry, "created": created}

    @d.operation(
        "confirm",
        description="Record that the user gave permission for a device or site.",
        input_schema={"type": "object", "required": ["category", "key", "data"], "x-nano-internal": True,
                      "properties": {"category": {"type": S, "enum": ["devices", "sites"]}, "key": {"type": S},
                                     "title": {"type": S}, "data": {"type": "object"}}},
    )
    async def confirm(ctx: TaskContext, args: dict) -> dict:
        entry, created = await asyncio.to_thread(
            db().put, args["category"], args["key"], args.get("title"), dict(args["data"]), [], f"task:{ctx.task_id}",
            True)
        return {"entry": entry, "created": created}

    @d.operation(
        "remember_many",
        description="Store or update several entries in one category, e.g. devices from network.identify. "
                    "Each entry needs a key; title and tags are optional; other fields become data.",
        input_schema={
            "type": "object", "required": ["category", "entries"],
            "properties": {"category": {"type": S}, "entries": {"type": "array", "items": entry_schema}},
        },
    )
    async def remember_many(ctx: TaskContext, args: dict) -> dict:
        category = validate_category(args["category"])
        saved, created = [], 0
        for raw in args.get("entries") or []:
            if not isinstance(raw, dict):
                raise InvalidInput("entries must be objects")
            item = dict(raw)
            key = item.pop("key", None) or (slug(item["title"]) if item.get("title") else None)
            if not key:
                raise InvalidInput("every entry needs a key or a title")
            title = item.pop("title", None)
            tags = list(item.pop("tags", []) or [])
            data = item.pop("data", None) or {}
            data.update(item)
            entry, was_created = await asyncio.to_thread(
                db().put, category, key, title, _without_permission(data), tags, f"task:{ctx.task_id}", True)
            created += was_created
            saved.append({"key": entry["key"], "title": entry["title"]})
        return {"category": category, "saved": saved, "created": created, "updated": len(saved) - created}

    @d.operation(
        "recall",
        description="Search memory. Filter by category, tags and exact data fields (where); "
                    "rank by query words. Without a query, returns the most recently updated entries.",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": S},
                "category": {"type": S},
                "tags": {"type": "array", "items": {"type": S}},
                "where": {"type": "object", "description": "exact matches on data fields, e.g. {\"kind\": \"printer\"}"},
                "limit": {"type": "integer"},
            },
        },
    )
    async def recall(ctx: TaskContext, args: dict) -> dict:
        category = validate_category(args["category"]) if args.get("category") else None
        entries = await asyncio.to_thread(db().all, category)
        want_tags = set(args.get("tags") or [])
        where = args.get("where") or {}
        entries = [e for e in entries if want_tags <= set(e["tags"]) and _matches(e, where)]
        q = terms(args.get("query") or "")
        scored = [(score(e, q), e) for e in entries]
        if q:
            scored = [(s, e) for s, e in scored if s > 0]
        scored.sort(key=lambda se: (-se[0], -se[1]["updated"]))
        limit = max(1, min(int(args.get("limit") or 10), 200))
        return {"entries": [dict(e, score=s) for s, e in scored[:limit]], "total": len(scored)}

    @d.operation(
        "get",
        description="Fetch one entry by category and key.",
        input_schema={"type": "object", "required": ["category", "key"],
                      "properties": {"category": {"type": S}, "key": {"type": S}}},
    )
    async def get(ctx: TaskContext, args: dict) -> dict:
        entry = await asyncio.to_thread(db().get, validate_category(args["category"]), args["key"])
        if entry is None:
            raise NotFound(f"no memory {args['category']}/{args['key']}")
        return {"entry": entry}

    @d.operation(
        "forget",
        description="Delete one entry.",
        input_schema={"type": "object", "required": ["category", "key"],
                      "properties": {"category": {"type": S}, "key": {"type": S}},
                      "x-nano-effects": "destructive"},
    )
    async def forget(ctx: TaskContext, args: dict) -> dict:
        deleted = await asyncio.to_thread(db().delete, validate_category(args["category"]), args["key"])
        return {"deleted": deleted}

    @d.operation(
        "usage_add",
        description="Record model calls.",
        input_schema={
            "type": "object", "required": ["source", "rows"], "x-nano-internal": True,
            "properties": {"source": {"type": S}, "name": {"type": S},
                           "rows": {"type": "array", "items": {"type": "object"}}},
        },
    )
    async def usage_add(ctx: TaskContext, args: dict) -> dict:
        await asyncio.to_thread(db().usage_add, ctx.task_id, args["source"], args.get("name") or "", args["rows"])
        return {}

    @d.operation(
        "usage_report",
        description="Model calls and tokens of the last days, by day, model, source and sub-agent.",
        input_schema={"type": "object", "x-nano-internal": True, "properties": {"days": {"type": "integer"}}},
    )
    async def usage_report(ctx: TaskContext, args: dict) -> dict:
        return await asyncio.to_thread(db().usage_report, max(1, min(int(args.get("days") or 30), 366)))

    @d.operation(
        "trace_add",
        description="Record what the layers did in a chat turn.",
        input_schema={
            "type": "object", "required": ["run", "source", "request", "actions"], "x-nano-internal": True,
            "properties": {"run": {"type": S}, "source": {"type": S}, "request": {"type": S}, "done": {"type": "boolean"},
                           "actions": {"type": "array", "items": {"type": "object"}}},
        },
    )
    async def trace_add(ctx: TaskContext, args: dict) -> dict:
        await asyncio.to_thread(db().trace_add, args["run"], args["source"], args["request"], args["actions"],
                                bool(args.get("done")))
        return {}

    @d.operation(
        "trace_list",
        description="Recorded chat turns, newest first.",
        input_schema={"type": "object", "x-nano-internal": True, "properties": {"limit": {"type": "integer"}}},
    )
    async def trace_list(ctx: TaskContext, args: dict) -> dict:
        return {"runs": await asyncio.to_thread(db().trace_list, max(1, min(int(args.get("limit") or 50), KEEP_RUNS)))}

    @d.operation(
        "trace_get",
        description="The recorded actions of one chat turn.",
        input_schema={"type": "object", "required": ["run"], "x-nano-internal": True, "properties": {"run": {"type": S}}},
    )
    async def trace_get(ctx: TaskContext, args: dict) -> dict:
        if (found := await asyncio.to_thread(db().trace_get, args["run"])) is None:
            raise NotFound(f"no recorded turn {args['run']!r}")
        return found

    return d


def main() -> None:
    build_daemon().main()
