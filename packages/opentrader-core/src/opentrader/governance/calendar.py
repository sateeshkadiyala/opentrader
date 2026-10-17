"""The US equity market calendar: NYSE holidays and early closes, computed from the rules.

Holidays are worked out from NYSE's own rules, so the calendar needs no yearly data file:
fixed dates move to Friday when they fall on a Saturday and to Monday on a Sunday, except
New Year's Day, which is not made up on the Friday before. One-off closures (a national day
of mourning, a storm) cannot be predicted; list them in `market_closed_dates` in risk.toml.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import cache
from zoneinfo import ZoneInfo

MARKET_TZ = ZoneInfo("America/New_York")
MARKET_OPEN, MARKET_CLOSE, EARLY_CLOSE = time(9, 30), time(16, 0), time(13, 0)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The nth (1-based) weekday of a month; n = -1 is the last one."""
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    nxt = date(year + month // 12, month % 12 + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _easter(year: int) -> date:
    """Western Easter Sunday (the anonymous Gregorian algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month = (h + m - 7 * n + 114) // 31
    day = (h + m - 7 * n + 114) % 31 + 1
    return date(year, month, day)


def _observed(day: date) -> date:
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


@cache
def holidays(year: int) -> dict[date, str]:
    """Full-day NYSE closures in a year, by date."""
    out = {
        _nth_weekday(year, 1, 0, 3): "Martin Luther King Jr. Day",
        _nth_weekday(year, 2, 0, 3): "Washington's Birthday",
        _easter(year) - timedelta(days=2): "Good Friday",
        _nth_weekday(year, 5, 0, -1): "Memorial Day",
        _observed(date(year, 7, 4)): "Independence Day",
        _nth_weekday(year, 9, 0, 1): "Labor Day",
        _nth_weekday(year, 11, 3, 4): "Thanksgiving Day",
        _observed(date(year, 12, 25)): "Christmas Day",
    }
    new_year = date(year, 1, 1)
    if new_year.weekday() != 5:  # a Saturday New Year's Day is not made up
        out[_observed(new_year)] = "New Year's Day"
    if year >= 2022:
        out[_observed(date(year, 6, 19))] = "Juneteenth"
    return out


@cache
def early_closes(year: int) -> dict[date, str]:
    """Days the market closes at 1 p.m. New York time."""
    closed = holidays(year)
    candidates = {
        date(year, 7, 3): "the day before Independence Day",
        _nth_weekday(year, 11, 3, 4) + timedelta(days=1): "the day after Thanksgiving",
        date(year, 12, 24): "Christmas Eve",
    }
    return {d: why for d, why in candidates.items() if d.weekday() < 5 and d not in closed}


@dataclass(frozen=True)
class MarketSession:
    open: bool
    reason: str = ""  # why it is closed, or "early close" notes


class MarketCalendar:
    def __init__(self, extra_closed: Iterable[date] = ()) -> None:
        self.extra_closed = frozenset(extra_closed)

    def closure(self, day: date) -> str | None:
        """Why the market is shut all day, or None on a trading day."""
        if day.weekday() >= 5:
            return "the weekend"
        if day in self.extra_closed:
            return "a closure listed in market_closed_dates"
        return holidays(day.year).get(day)

    def close_time(self, day: date) -> time:
        return EARLY_CLOSE if day in early_closes(day.year) else MARKET_CLOSE

    def session(self, now: datetime) -> MarketSession:
        """Whether the regular session is open at `now`."""
        local = now.astimezone(MARKET_TZ)
        day = local.date()
        why = self.closure(day)
        if why:
            return MarketSession(False, f"the market is closed for {why}")
        close = self.close_time(day)
        if not MARKET_OPEN <= local.time() < close:
            early = " (early close)" if close != MARKET_CLOSE else ""
            return MarketSession(
                False,
                f"the regular session runs 9:30 to {close.hour}:{close.minute:02d}{early} "
                "New York time",
            )
        return MarketSession(True, "early close at 13:00" if close != MARKET_CLOSE else "")
