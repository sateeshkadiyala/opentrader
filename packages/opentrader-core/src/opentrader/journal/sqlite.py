"""Append-only SQLite journal.

One `events` table records everything that happened, in order: model turns, tool runs,
proposals, risk checks, approvals, orders and fills. A ticket id ties together the rows for
one proposed order, so "why did I buy this" always has an answer. Triggers refuse UPDATE and
DELETE, so history can only grow.

For the web UI's Journal page, `events` also pages by id (`before`, `after`), leaves out kinds
(`exclude_kinds`) and filters by symbol. Payloads are JSON, so symbols are kept in a side
table, `event_symbols`, filled in lazily: the first symbol query after new events reads just
those events and notes the symbols in them (and those of the ticket or order they belong to),
so a symbol filter is an index lookup however long the journal is. The side table is derived
data and never part of the record; the events table stays append-only.

Every event carries the strategy it belongs to (see core.paths): the one the journal was
opened for, which is the command's strategy unless it says otherwise. Events from before
strategies have none and belong to main. A journal opened for all strategies reads them all;
`view()` gives the same journal reading only one strategy's events, for the parts of the app
that work on one strategy (its signals, inbox, jobs and alerts). The guardrails always read
the whole journal, so a cap counts every strategy.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..core.paths import MAIN
from ..core.paths import strategy as current_strategy

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    account_ref TEXT,
    ticket_id TEXT,
    order_id TEXT,
    payload TEXT NOT NULL,
    strategy TEXT
);
CREATE INDEX IF NOT EXISTS events_kind_ts ON events (kind, ts);
CREATE INDEX IF NOT EXISTS events_kind_id ON events (kind, id);
CREATE INDEX IF NOT EXISTS events_ticket ON events (ticket_id);
CREATE INDEX IF NOT EXISTS events_order ON events (order_id);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE INDEX IF NOT EXISTS events_strategy ON events (strategy, id);
CREATE TABLE IF NOT EXISTS event_symbols (
    symbol TEXT NOT NULL,
    event_id INTEGER NOT NULL,
    PRIMARY KEY (symbol, event_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS event_symbols_event ON event_symbols (event_id);
CREATE TABLE IF NOT EXISTS journal_meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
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
    strategy: str = MAIN


_COLUMNS = "id, ts, session_id, kind, account_ref, ticket_id, order_id, payload, strategy"


class Journal:
    def __init__(
        self,
        path: Path | str = ":memory:",
        *,
        session_id: str | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        check_same_thread: bool = True,
        strategy: str | None = None,
    ) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = str(path)
        self._db = sqlite3.connect(self.path, check_same_thread=check_same_thread)
        self._migrate()
        self._db.executescript(SCHEMA)
        self.strategy = strategy or current_strategy()  # what new events are tagged with
        self.scope: str | None = None  # the strategy whose events this reads; None: all
        # one connection, maybe shared by threads (the web UI's pages): one call at a time
        self._lock = threading.RLock()
        self.session_id = session_id or uuid.uuid4().hex[:12]
        self._clock = clock
        self.clock = clock  # what "now" is for this journal's records
        self._closing: list[Callable[[], None]] = []

    def _migrate(self) -> None:
        """Give a journal from before strategies its strategy column. Adding a column
        changes no event, so the append-only triggers allow it; its old events read as
        main's. Two processes may race here: the loser finds the column there."""
        with self._db:
            cols = {r[1] for r in self._db.execute("PRAGMA table_info(events)")}
            if cols and "strategy" not in cols:
                try:
                    self._db.execute("ALTER TABLE events ADD COLUMN strategy TEXT")
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc):
                        raise

    def view(self, strategy: str | None = None) -> Journal:
        """This journal, on the same connection, reading only `strategy`'s events (this
        journal's own strategy by default) and tagging what it records with it."""
        other = object.__new__(Journal)
        other.__dict__.update(self.__dict__)
        other.strategy = strategy or self.strategy
        other.scope = other.strategy
        return other

    def record(
        self,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        account_ref: str | None = None,
        ticket_id: str | None = None,
        order_id: str | None = None,
    ) -> int:
        with self._lock, self._db:
            return self._insert(kind, payload, account_ref, ticket_id, order_id)

    def record_if(
        self,
        kind: str,
        payload: dict[str, Any] | None,
        *,
        ticket_id: str,
        allow: Callable[[list[JournalEvent]], bool],
    ) -> int | None:
        """Record `kind` for a ticket only if `allow` passes on the ticket's events so far.

        The read and the write happen in one write-locked transaction, so two processes on
        the same journal (`opentrader run` and a terminal) can't both pass. Returns the new
        event's id, or None when `allow` refused.
        """
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if not allow(self.events(ticket_id=ticket_id)):
                    self._db.rollback()
                    return None
                event_id = self._insert(kind, payload, None, ticket_id, None)
            except BaseException:
                self._db.rollback()
                raise
            self._db.commit()
            return event_id

    def record_when(
        self,
        kind: str,
        payload: dict[str, Any] | None,
        *,
        account_ref: str | None,
        allow: Callable[[], bool],
        ticket_id: str | None = None,
        order_id: str | None = None,
    ) -> int | None:
        """Record `kind` only if `allow` passes, in one write-locked transaction like
        `record_if`, so `allow` can read the journal and no other writer gets in between.
        Returns the new event's id, or None when `allow` refused; what `allow` raises is
        raised, with nothing recorded."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if not allow():
                    self._db.rollback()
                    return None
                event_id = self._insert(kind, payload, account_ref, ticket_id, order_id)
            except BaseException:
                self._db.rollback()
                raise
            self._db.commit()
            return event_id

    def record_order_if(
        self,
        order_id: str,
        records: Sequence[tuple[str, dict[str, Any]]]
        | Callable[[JournalEvent | None], Sequence[tuple[str, dict[str, Any]]]],
        *,
        account_ref: str | None,
        ticket_id: str | None,
        allow: Callable[[JournalEvent | None], bool],
    ) -> bool:
        """Record each (kind, payload) for an order only if `allow` passes on its latest
        "order" event (None when there's none yet), in one write-locked transaction like
        `record_if`: two processes syncing the same fill record it once. True when recorded.
        `records` may be a function of that event, for what depends on it (a fill's size).
        """
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                last = self.events(kind="order", order_id=order_id, limit=1, newest_first=True)
                if not allow(last[0] if last else None):
                    self._db.rollback()
                    return False
                if callable(records):
                    records = records(last[0] if last else None)
                for kind, payload in records:
                    self._insert(kind, payload, account_ref, ticket_id, order_id)
            except BaseException:
                self._db.rollback()
                raise
            self._db.commit()
            return True

    def _insert(
        self,
        kind: str,
        payload: dict[str, Any] | None,
        account_ref: str | None,
        ticket_id: str | None,
        order_id: str | None,
    ) -> int:
        from ..connectors.tools import to_jsonable

        cur = self._db.execute(
            "INSERT INTO events"
            " (ts, session_id, kind, account_ref, ticket_id, order_id, payload, strategy)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self._clock().isoformat(),
                self.session_id,
                kind,
                account_ref,
                ticket_id,
                order_id,
                json.dumps(to_jsonable(payload or {}), default=str),
                self._owner(ticket_id, order_id),
            ),
        )
        return int(cur.lastrowid or 0)

    def _owner(self, ticket_id: str | None, order_id: str | None) -> str:
        """The strategy an event belongs to: the one its ticket or order started in, so a
        fill another strategy's process syncs is still its own; else this journal's."""
        for column, value in (("ticket_id", ticket_id), ("order_id", order_id)):
            if value:
                row = self._db.execute(
                    f"SELECT COALESCE(strategy, ?) FROM events WHERE {column} = ?"
                    " ORDER BY id LIMIT 1",
                    (MAIN, value),
                ).fetchone()
                if row:
                    return str(row[0])
        return self.strategy

    def events(
        self,
        *,
        kind: str | None = None,
        account_ref: str | None = None,
        ticket_id: str | None = None,
        order_id: str | None = None,
        since: datetime | None = None,
        after: int | None = None,
        before: int | None = None,
        exclude_kinds: Collection[str] = (),
        symbol: str | None = None,
        limit: int | None = None,
        newest_first: bool = False,
    ) -> list[JournalEvent]:
        """`after` keeps events with a larger id than that: what was added since a read, or
        the next page; `before` those with a smaller one (the page before). `symbol` keeps
        the events that name it (see `index_symbols`)."""
        where: list[str] = []
        args: list[Any] = []
        join = ""
        if symbol is not None:
            self.index_symbols()
            join = " JOIN event_symbols s ON s.event_id = events.id AND s.symbol = ?"
            args.append(symbol)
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
        if after is not None:
            where.append("id > ?")
            args.append(after)
        if before is not None:
            where.append("id < ?")
            args.append(before)
        if self.scope is not None:
            # main's events from before strategies have none
            where.append("COALESCE(strategy, ?) = ?")
            args.extend((MAIN, self.scope))
        if exclude_kinds:
            where.append(f"kind NOT IN ({', '.join('?' * len(exclude_kinds))})")
            args.extend(exclude_kinds)
        sql = f"SELECT {_COLUMNS} FROM events" + join
        if where:
            sql += " WHERE " + " AND ".join(where)
        # by the side table's key when filtering by symbol, so SQLite reads it in order
        order = "s.event_id" if join else "id"
        sql += f" ORDER BY {order} DESC" if newest_first else f" ORDER BY {order}"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [
            JournalEvent(
                r[0],
                datetime.fromisoformat(r[1]),
                r[2],
                r[3],
                r[4],
                r[5],
                r[6],
                json.loads(r[7]),
                r[8] or MAIN,
            )
            for r in rows
        ]

    def kinds(self) -> list[str]:
        """Every kind of event recorded so far, sorted."""
        with self._lock:
            rows = self._db.execute("SELECT DISTINCT kind FROM events ORDER BY kind").fetchall()
        return [r[0] for r in rows]

    def first_id_since(self, ts: datetime) -> int | None:
        """The id of the first event at or after `ts`, None when there is none. Events are
        recorded in time order, so an id bound stands in for a time bound (see the web UI's
        date filter), and paging stays on the primary key."""
        with self._lock:
            row = self._db.execute(
                "SELECT id FROM events WHERE ts >= ? ORDER BY ts, id LIMIT 1",
                (ts.astimezone(UTC).isoformat(),),
            ).fetchone()
        return int(row[0]) if row else None

    def last_id(self) -> int:
        with self._lock:
            row = self._db.execute("SELECT MAX(id) FROM events").fetchone()
        return int(row[0] or 0)

    def index_symbols(self, batch: int = 5000) -> None:
        """Note the symbols of events recorded since the last call in `event_symbols`: each
        symbol, underlying and symbols value in the payload, plus those of the event's
        ticket and order (a fill names only its order). Another process may be doing the
        same; the inserts are idempotent and the mark only moves forward."""
        with self._lock:
            row = self._db.execute(
                "SELECT value FROM journal_meta WHERE name = 'symbols_through'"
            ).fetchone()
            mark = int(row[0]) if row else 0
            tickets: dict[str, set[str]] = {}
            orders: dict[str, set[str]] = {}
            while True:
                rows = self._db.execute(
                    "SELECT id, ticket_id, order_id, payload FROM events WHERE id > ?"
                    " ORDER BY id LIMIT ?",
                    (mark, batch),
                ).fetchall()
                if not rows:
                    return
                found: list[tuple[str, int]] = []
                for key, cache, column in ((1, tickets, "ticket_id"), (2, orders, "order_id")):
                    # what earlier events (already noted) of these tickets and orders named
                    wanted = list({r[key] for r in rows if r[key] and r[key] not in cache})
                    for i in range(0, len(wanted), 500):
                        part = wanted[i : i + 500]
                        for k in part:
                            cache[k] = set()
                        for k, name in self._db.execute(
                            f"SELECT e.{column}, s.symbol FROM events e CROSS JOIN event_symbols s"
                            f" ON s.event_id = e.id WHERE e.id <= ? AND e.{column} IN"
                            f" ({', '.join('?' * len(part))})",
                            (mark, *part),
                        ):
                            cache[k].add(name)
                for event_id, ticket_id, order_id, payload in rows:
                    try:
                        names = set(_symbols(json.loads(payload)))
                    except ValueError:
                        names = set()
                    for key, cache in ((ticket_id, tickets), (order_id, orders)):
                        if key:
                            cache[key] |= names
                            names |= cache[key]
                    found.extend((name, event_id) for name in names)
                mark = rows[-1][0]
                with self._db:
                    self._db.executemany(
                        "INSERT OR IGNORE INTO event_symbols (symbol, event_id) VALUES (?, ?)",
                        found,
                    )
                    self._db.execute(
                        "INSERT INTO journal_meta (name, value) VALUES ('symbols_through', ?)"
                        " ON CONFLICT (name) DO UPDATE SET value = MAX(CAST(value AS INTEGER),"
                        " CAST(excluded.value AS INTEGER))",
                        (str(mark),),
                    )

    def count(
        self, kind: str, *, account_ref: str | None = None, since: datetime | None = None
    ) -> int:
        return len(self.events(kind=kind, account_ref=account_ref, since=since))

    def on_close(self, fn: Callable[[], None]) -> None:
        """Run `fn` when this journal closes: for connections of its own a helper opened to
        the same file, which would otherwise hold it open (Windows can't delete it then)."""
        self._closing.append(fn)

    def close(self) -> None:
        """Close the connection, which every view of this journal shares."""
        with self._lock:
            self._db.close()
        for fn in self._closing:
            fn()


def scoped(journal: Journal) -> Journal:
    """`journal` reading only its own strategy's events, unless it already reads one."""
    return journal.view() if isinstance(journal, Journal) and journal.scope is None else journal


def _symbols(value: Any) -> Iterator[str]:
    """The symbols a payload names: values of its symbol and underlying keys, and the items
    of a symbols list, at any depth."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("symbol", "underlying") and isinstance(item, str) and item:
                yield item.upper()
            elif key == "symbols" and isinstance(item, list):
                yield from (s.upper() for s in item if isinstance(s, str) and s)
            else:
                yield from _symbols(item)
    elif isinstance(value, list):
        for item in value:
            yield from _symbols(item)
