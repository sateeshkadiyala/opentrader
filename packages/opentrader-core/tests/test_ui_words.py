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


def test_prices_below_a_cent_keep_their_digits():
    assert _price_words(Decimal("0.00001234")) == "0.0000123"
    assert _price_words(Decimal("0.5")) == "0.5"
    assert _price_words(Decimal("0")) == "0"
    assert _price_words(Decimal("-0.00001")) == "-0.00001"
    assert _price_words(Decimal("NaN")) == "NaN"


def test_a_step_of_a_round_power_of_ten_has_no_extra_place():
    assert [w for _, w in _ticks(0.29, 0.33, 4, "$")] == ["$0.30", "$0.31", "$0.32"]
    assert [w for _, w in _ticks(0.1, 0.3, 4, "")] == ["0.15", "0.20", "0.25"]


def test_a_bad_quote_does_not_break_the_chart():
    from opentrader.surfaces.charts import price_chart, sparkline

    assert _ticks(float("nan"), 1, 4, "") == []
    assert _ticks(0, float("inf"), 4, "") == []
    days = [datetime(2026, 10, d, tzinfo=UTC) for d in (26, 27, 28, 29)]
    closes = [Decimal("10"), Decimal("NaN"), Decimal("11"), Decimal("Infinity")]
    chart = price_chart(days, closes, [("stop", Decimal("9"))], labels=["a", "b", "c", "d"])
    assert "<svg" in chart and "nan" not in chart.lower() and "inf" not in chart.lower()
    assert "<svg" in sparkline(closes)
    assert "Not enough" in price_chart(days, [Decimal("NaN")] * 3 + [Decimal(1)])


def test_a_chats_rename_box_gets_the_whole_card_on_a_phone():
    from opentrader.surfaces.web.assets import _CSS

    assert ".table.stack td:has(form.rename)" in _CSS
    assert ".table.stack form.rename input { flex: 1; width: auto; }" in _CSS
