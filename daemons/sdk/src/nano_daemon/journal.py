"""Durable per-daemon journal (SQLite, WAL).

This is the daemon half of the "durable object" model:

* ``executions`` / ``events`` — every execution and its durable event log,
  keyed by ``(task_id, attempt)``. Re-attaching after a disconnect, a runtime
  restart or a daemon restart replays from here instead of re-running work.
* ``objects`` — transactional key/value storage scoped to an object key,
  exposed to handlers as ``ctx.storage`` (like Durable Object storage).

All calls happen on the daemon's event-loop thread; writes are small and
WAL + ``synchronous=NORMAL`` keeps them in the tens of microseconds.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nano.service.v1 import service_pb2

SCHEMA = """
CREATE TABLE IF NOT EXISTS executions (
    task_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    service TEXT NOT NULL,
    operation TEXT NOT NULL,
    object_key TEXT NOT NULL,
    arguments TEXT NOT NULL,
    timeout_ms INTEGER NOT NULL,
    state INTEGER NOT NULL,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    PRIMARY KEY (task_id, attempt)
);
CREATE INDEX IF NOT EXISTS idx_exec_state ON executions(state);
CREATE TABLE IF NOT EXISTS events (
    task_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    payload BLOB NOT NULL,
    PRIMARY KEY (task_id, attempt, seq)
);
CREATE TABLE IF NOT EXISTS objects (
    object_key TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated REAL NOT NULL,
    PRIMARY KEY (object_key, key)
);
"""


@dataclass
class ExecutionRow:
    task_id: str
    attempt: int
    service: str
    operation: str
    object_key: str
    arguments: dict[str, Any]
    timeout_ms: int
    state: int
    created: float
    updated: float


class Journal:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    # -- executions -------------------------------------------------------

    def insert_execution(self, row: ExecutionRow) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO executions VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                row.task_id,
                row.attempt,
                row.service,
                row.operation,
                row.object_key,
                json.dumps(row.arguments),
                row.timeout_ms,
                row.state,
                row.created,
                row.updated,
            ),
        )

    def set_state(self, task_id: str, attempt: int, state: int) -> None:
        self._db.execute(
            "UPDATE executions SET state=?, updated=? WHERE task_id=? AND attempt=?",
            (state, time.time(), task_id, attempt),
        )

    def get_execution(self, task_id: str, attempt: int) -> ExecutionRow | None:
        cur = self._db.execute(
            "SELECT * FROM executions WHERE task_id=? AND attempt=?",
            (task_id, attempt),
        )
        r = cur.fetchone()
        return _row(r) if r else None

    def executions_in_states(self, states: set[int]) -> list[ExecutionRow]:
        marks = ",".join("?" * len(states))
        cur = self._db.execute(
            f"SELECT * FROM executions WHERE state IN ({marks})", tuple(states)
        )
        return [_row(r) for r in cur.fetchall()]

    def prune(self, terminal_states: set[int], older_than_s: float) -> int:
        cutoff = time.time() - older_than_s
        marks = ",".join("?" * len(terminal_states))
        rows = self._db.execute(
            f"SELECT task_id, attempt FROM executions WHERE state IN ({marks}) AND updated < ?",
            (*terminal_states, cutoff),
        ).fetchall()
        with self._db:
            self._db.execute("BEGIN")
            for task_id, attempt in rows:
                self._db.execute(
                    "DELETE FROM events WHERE task_id=? AND attempt=?", (task_id, attempt)
                )
                self._db.execute(
                    "DELETE FROM executions WHERE task_id=? AND attempt=?", (task_id, attempt)
                )
        return len(rows)

    # -- events -----------------------------------------------------------

    def append_event(self, task_id: str, attempt: int, event: service_pb2.ExecutionEvent) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO events VALUES (?,?,?,?)",
            (task_id, attempt, event.sequence, event.SerializeToString()),
        )

    def load_events(self, task_id: str, attempt: int) -> list[service_pb2.ExecutionEvent]:
        cur = self._db.execute(
            "SELECT payload FROM events WHERE task_id=? AND attempt=? ORDER BY seq",
            (task_id, attempt),
        )
        return [service_pb2.ExecutionEvent.FromString(p) for (p,) in cur.fetchall()]

    # -- object storage ---------------------------------------------------

    def obj_get(self, object_key: str, key: str) -> Any:
        r = self._db.execute(
            "SELECT value FROM objects WHERE object_key=? AND key=?", (object_key, key)
        ).fetchone()
        return json.loads(r[0]) if r else None

    def obj_put(self, object_key: str, key: str, value: Any) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO objects VALUES (?,?,?,?)",
            (object_key, key, json.dumps(value), time.time()),
        )

    def obj_put_many(self, object_key: str, items: dict[str, Any]) -> None:
        with self._db:
            self._db.execute("BEGIN")
            for k, v in items.items():
                self.obj_put(object_key, k, v)

    def obj_delete(self, object_key: str, key: str) -> None:
        self._db.execute(
            "DELETE FROM objects WHERE object_key=? AND key=?", (object_key, key)
        )

    def obj_items(self, object_key: str, prefix: str = "") -> Iterator[tuple[str, Any]]:
        cur = self._db.execute(
            "SELECT key, value FROM objects WHERE object_key=? AND key LIKE ? ORDER BY key",
            (object_key, prefix.replace("%", r"\%") + "%"),
        )
        for k, v in cur.fetchall():
            yield k, json.loads(v)


def _row(r: tuple) -> ExecutionRow:
    return ExecutionRow(
        task_id=r[0],
        attempt=r[1],
        service=r[2],
        operation=r[3],
        object_key=r[4],
        arguments=json.loads(r[5]),
        timeout_ms=r[6],
        state=r[7],
        created=r[8],
        updated=r[9],
    )


class ObjectStorage:
    """Key/value storage owned by one durable object (``ctx.storage``)."""

    def __init__(self, journal: Journal, object_key: str) -> None:
        self._journal = journal
        self.object_key = object_key

    def get(self, key: str, default: Any = None) -> Any:
        value = self._journal.obj_get(self.object_key, key)
        return default if value is None else value

    def put(self, key: str, value: Any) -> None:
        self._journal.obj_put(self.object_key, key, value)

    def put_many(self, items: dict[str, Any]) -> None:
        self._journal.obj_put_many(self.object_key, items)

    def delete(self, key: str) -> None:
        self._journal.obj_delete(self.object_key, key)

    def items(self, prefix: str = "") -> list[tuple[str, Any]]:
        return list(self._journal.obj_items(self.object_key, prefix))
