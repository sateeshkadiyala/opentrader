"""Append-only SQLite journal.

One `events` table records everything that happened, in order: model turns, tool runs,
proposals, risk checks, approvals, orders and fills. A ticket id ties together the rows for
one proposed order, so "why did I buy this" always has an answer. Triggers refuse UPDATE and
DELETE, so history can only grow.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    account_ref TEXT,
    ticket_id TEXT,
    order_id TEXT,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_kind_ts ON events (kind, ts);
CREATE INDEX IF NOT EXISTS events_ticket ON events (ticket_id);
CREATE INDEX IF NOT EXISTS events_order ON events (order_id);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'the journal is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'the journal is append-only'); END;
"""


@dataclass(frozen=True)
class JournalEvent:
    id: int
    ts: datetime
    session_id: str
    kind: str
    account_ref: str | None
    ticket_id: str | None
    order_id: str | None
    payload: dict[str, Any]


class Journal:
    def __init__(
        self,
        path: Path | str = ":memory:",
        *,
        session_id: str | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        check_same_thread: bool = True,
    ) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=check_same_thread)
        self._db.executescript(SCHEMA)
        self.session_id = session_id or uuid.uuid4().hex[:12]
        self._clock = clock

    def record(
        self,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        account_ref: str | None = None,
        ticket_id: str | None = None,
        order_id: str | None = None,
    ) -> int:
        from ..connectors.tools import to_jsonable

        with self._db:
            cur = self._db.execute(
                "INSERT INTO events"
                " (ts, session_id, kind, account_ref, ticket_id, order_id, payload)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    self._clock().isoformat(),
                    self.session_id,
                    kind,
                    account_ref,
                    ticket_id,
                    order_id,
                    json.dumps(to_jsonable(payload or {}), default=str),
                ),
            )
        return int(cur.lastrowid or 0)

    def events(
        self,
        *,
        kind: str | None = None,
        account_ref: str | None = None,
        ticket_id: str | None = None,
        order_id: str | None = None,
        since: datetime | None = None,
        limit: int | None = None,
        newest_first: bool = False,
    ) -> list[JournalEvent]:
        where, args = [], []
        for column, value in (
            ("kind", kind),
            ("account_ref", account_ref),
            ("ticket_id", ticket_id),
            ("order_id", order_id),
        ):
            if value is not None:
                where.append(f"{column} = ?")
                args.append(value)
        if since is not None:
            where.append("ts >= ?")
            args.append(since.isoformat())
        sql = (
            "SELECT id, ts, session_id, kind, account_ref, ticket_id, order_id, payload FROM events"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC" if newest_first else " ORDER BY id"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        return [
            JournalEvent(r[0], datetime.fromisoformat(r[1]), *r[2:7], json.loads(r[7]))
            for r in self._db.execute(sql, args)
        ]

    def count(
        self, kind: str, *, account_ref: str | None = None, since: datetime | None = None
    ) -> int:
        return len(self.events(kind=kind, account_ref=account_ref, since=since))

    def close(self) -> None:
        self._db.close()
