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


def test_pages_by_id_and_leaves_out_kinds():
    j = Journal(clock=Clock())
    ids = [j.record("model_turn" if i % 3 == 0 else "note", {"i": i}) for i in range(10)]
    page = j.events(before=ids[7], newest_first=True, limit=3, exclude_kinds={"model_turn"})
    assert [e.payload["i"] for e in page] == [5, 4, 2]
    assert [e.payload["i"] for e in j.events(after=ids[5], before=ids[9])] == [6, 7, 8]
    assert j.kinds() == ["model_turn", "note"] and j.last_id() == ids[-1]


def test_symbol_filter_follows_tickets_and_orders():
    clock = Clock()
    j = Journal(clock=clock)
    intent = OrderIntent("paper:main", Instrument("MSFT"), Side.BUY, Decimal("5"))
    j.record("proposal", {"intent": intent}, ticket_id="t-1")
    j.record("approval", {"by": "me"}, ticket_id="t-1")  # names no symbol itself
    j.record("signal", {"signal": {"symbol": "aapl"}})
    j.record("order", {"order": {"intent": {"instrument": {"symbol": "NVDA"}}}}, order_id="o-1")
    clock.now = T0 + timedelta(days=2)
    j.record("fill", {"quantity": "1", "price": "200"}, order_id="o-1")
    j.record("rule_added", {"rule": {"symbols": ["MSFT", "TSLA"]}})
    assert [e.kind for e in j.events(symbol="MSFT")] == ["proposal", "approval", "rule_added"]
    assert [e.kind for e in j.events(symbol="AAPL")] == ["signal"]
    assert [e.kind for e in j.events(symbol="NVDA", newest_first=True)] == ["fill", "order"]
    # later events are noted on the next query, the ticket's symbol still known
    j.record("inbox_resolved", {"status": "approved"}, ticket_id="t-1")
    assert j.events(symbol="MSFT", newest_first=True, limit=1)[0].kind == "inbox_resolved"
    assert j.events(symbol="ZZZ") == []
    first = j.first_id_since(T0 + timedelta(days=1))
    assert first is not None and j.events(after=first - 1)[0].kind == "fill"
    assert j.first_id_since(T0 + timedelta(days=9)) is None


def test_the_symbol_index_is_kept_outside_the_append_only_record(tmp_path):
    path = tmp_path / "j.db"
    j = Journal(path)
    j.record("signal", {"signal": {"symbol": "AAPL"}})
    assert len(j.events(symbol="AAPL")) == 1
    j.close()
    again = Journal(path)  # a second process: the mark is kept, nothing is noted twice
    again.record("signal", {"signal": {"symbol": "AAPL"}})
    assert len(again.events(symbol="AAPL")) == 2
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        again._db.execute("DELETE FROM events")
