"""How the web UI words and rounds things: prices, chart gridlines, journal events."""

from datetime import UTC, datetime
from decimal import Decimal

from opentrader.cli.results import summarize
from opentrader.journal import Journal
from opentrader.surfaces.charts import _ticks
from opentrader.surfaces.chat import _price_words
from opentrader.surfaces.web.common import _event_name


def test_prices_show_cents_and_more_places_below_a_dollar():
    assert _price_words(Decimal("485.6670")) == "485.67"
    assert _price_words(Decimal("10.5")) == "10.50"
    assert _price_words(Decimal("1234.5")) == "1,234.50"
    assert _price_words(Decimal("0.01234")) == "0.0123"


def test_chart_gridlines_sit_on_round_prices():
    assert _ticks(222, 285, 4, "") == [(240, "240"), (260, "260"), (280, "280")]
    assert [w for _, w in _ticks(9.5, 10.6, 4, "")] == ["9.75", "10.00", "10.25", "10.50"]
    assert [w for _, w in _ticks(-500, 300, 4, "$")] == ["-$400", "-$200", "$0", "$200"]
    assert [w for _, w in _ticks(0.012, 0.019, 4, "")] == ["0.014", "0.016", "0.018"]
    assert _ticks(5, 5, 4, "") == []


def test_journal_events_read_as_words():
    assert _event_name("inbox_added") == "added to inbox"
    assert _event_name("risk_check") == "risk check"
    assert _event_name("fill") == "fill"


def test_an_inbox_expiry_is_in_new_york_time():
    journal = Journal(clock=lambda: datetime(2026, 10, 28, 22, 0, tzinfo=UTC))
    journal.record("inbox_added", {"expires_at": "2026-10-29T03:59:00+00:00"})
    [event] = journal.events(kind="inbox_added")
    assert summarize(event) == "in the inbox until Oct 28 23:59 New York time"
