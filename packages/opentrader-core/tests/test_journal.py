import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from opentrader.core import Instrument, OrderIntent, Side
from opentrader.journal import Journal

T0 = datetime(2026, 10, 15, 14, 30, tzinfo=UTC)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


def test_records_and_reads_back_domain_objects():
    j = Journal(session_id="s1", clock=Clock())
    intent = OrderIntent("paper:main", Instrument("AAPL"), Side.BUY, Decimal("5"))
    j.record("proposal", {"intent": intent}, account_ref="paper:main", ticket_id="t-1")
    [event] = j.events()
    assert (event.kind, event.ticket_id, event.session_id, event.ts) == (
        "proposal",
        "t-1",
        "s1",
        T0,
    )
    assert event.payload["intent"]["quantity"] == "5"
    assert event.payload["intent"]["side"] == "buy"


def test_filters_and_counts():
    clock = Clock()
    j = Journal(clock=clock)
    j.record("order", account_ref="a", order_id="o1")
    clock.now = T0 + timedelta(hours=1)
    j.record("order", account_ref="b", order_id="o2")
    j.record("fill", account_ref="a", order_id="o1")
    assert j.count("order") == 2
    assert j.count("order", account_ref="a") == 1
    assert j.count("order", since=T0 + timedelta(minutes=30)) == 1
    assert [e.kind for e in j.events(order_id="o1")] == ["order", "fill"]
    assert [e.kind for e in j.events(limit=1, newest_first=True)] == ["fill"]


def test_is_append_only(tmp_path):
    path = tmp_path / "journal.db"
    Journal(path).record("note", {"x": 1})
    db = sqlite3.connect(path)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("UPDATE events SET kind = 'other'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("DELETE FROM events")


def test_persists_across_sessions(tmp_path):
    path = tmp_path / "nested" / "journal.db"
    Journal(path, session_id="one").record("note")
    j = Journal(path, session_id="two")
    j.record("note")
    assert [e.session_id for e in j.events()] == ["one", "two"]


def test_events_after_an_id_and_from_threads():
    import threading

    journal = Journal(check_same_thread=False)
    first = journal.record("a", {"n": 1})
    journal.record("a", {"n": 2})
    assert [e.payload["n"] for e in journal.events(kind="a", after=first)] == [2]
    errors = []

    def write():
        try:
            for i in range(200):
                journal.record("b", {"i": i})
                journal.record_if("c", {}, ticket_id="t", allow=lambda events: True)
                journal.events(kind="b", newest_first=True, limit=5)
        except Exception as exc:  # one shared connection: calls must not interleave
            errors.append(exc)

    threads = [threading.Thread(target=write) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [] and journal.count("b") == 800
