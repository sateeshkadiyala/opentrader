from datetime import UTC, date, datetime

import pytest

from opentrader.governance.calendar import MARKET_TZ, MarketCalendar, early_closes, holidays

# NYSE's published holiday calendars.
NYSE_2025 = {
    date(2025, 1, 1),
    date(2025, 1, 20),
    date(2025, 2, 17),
    date(2025, 4, 18),
    date(2025, 5, 26),
    date(2025, 6, 19),
    date(2025, 7, 4),
    date(2025, 9, 1),
    date(2025, 11, 27),
    date(2025, 12, 25),
}
NYSE_2026 = {
    date(2026, 1, 1),
    date(2026, 1, 19),
    date(2026, 2, 16),
    date(2026, 4, 3),
    date(2026, 5, 25),
    date(2026, 6, 19),
    date(2026, 7, 3),  # Independence Day falls on a Saturday
    date(2026, 9, 7),
    date(2026, 11, 26),
    date(2026, 12, 25),
}


def test_holidays_match_the_published_nyse_calendars():
    assert set(holidays(2025)) == NYSE_2025
    assert set(holidays(2026)) == NYSE_2026
    assert set(early_closes(2025)) == {date(2025, 7, 3), date(2025, 11, 28), date(2025, 12, 24)}
    assert set(early_closes(2026)) == {date(2026, 11, 27), date(2026, 12, 24)}


def test_weekend_holidays_move_except_new_years_day():
    assert date(2027, 6, 18) in holidays(2027)  # Juneteenth on a Saturday
    assert date(2027, 7, 5) in holidays(2027)  # Independence Day on a Sunday
    assert date(2027, 12, 24) in holidays(2027)  # Christmas on a Saturday
    # New Year's Day 2022 was a Saturday; the market was open on Friday Dec 31, 2021.
    assert date(2021, 12, 31) not in holidays(2021) and date(2022, 1, 1) not in holidays(2022)
    assert not any(d.month == 6 and d.day in (19, 20) for d in holidays(2021))


def ny(*args):
    return datetime(*args, tzinfo=MARKET_TZ).astimezone(UTC)


@pytest.mark.parametrize(
    ("when", "is_open", "says"),
    [
        (ny(2026, 10, 15, 12, 0), True, ""),
        (ny(2026, 10, 15, 9, 29), False, "9:30 to 16:00"),
        (ny(2026, 10, 17, 12, 0), False, "weekend"),
        (ny(2026, 11, 26, 12, 0), False, "Thanksgiving"),
        (ny(2026, 11, 27, 12, 30), True, "early close"),
        (ny(2026, 11, 27, 13, 30), False, "13:00 (early close)"),
    ],
)
def test_session(when, is_open, says):
    session = MarketCalendar().session(when)
    assert session.open is is_open and says in session.reason


def test_one_off_closures_can_be_added():
    calendar = MarketCalendar([date(2026, 10, 15)])
    assert not calendar.session(ny(2026, 10, 15, 12, 0)).open
