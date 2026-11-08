"""Small inline SVG charts for the web UI, drawn on the server: no chart library, and no
script needed. A chart given `labels` also carries each point's position, label and value
(`data-points`), which the UI's own script uses to show the value under the pointer; without
the script it is the same chart, minus that.
"""

from __future__ import annotations

import calendar
import json
import math
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from html import escape
from typing import Any


def _scale(values: Sequence[float], lo: float, hi: float, top: float, bottom: float) -> list[float]:
    span = (hi - lo) or 1.0
    return [bottom - (v - lo) / span * (bottom - top) for v in values]


def sparkline(values: Sequence[Decimal | float], width: int = 220, height: int = 44) -> str:
    """A bare trend line, rising green or falling red. Empty for fewer than two points."""
    vals = [float(v) for v in values if math.isfinite(float(v))]
    if len(vals) < 2:
        return ""
    ys = _scale(vals, min(vals), max(vals), 3, height - 3)
    step = width / (len(vals) - 1)
    points = " ".join(f"{i * step:.1f},{y:.1f}" for i, y in enumerate(ys))
    tone = "good" if vals[-1] >= vals[0] else "bad"
    return (
        f'<svg class="spark {tone}" viewBox="0 0 {width} {height}" width="100%" height="{height}" '
        f'preserveAspectRatio="none" role="img" aria-label="trend">'
        f'<polyline points="{points}" fill="none" stroke="currentColor" stroke-width="2" '
        'vector-effect="non-scaling-stroke" stroke-linejoin="round"/></svg>'
    )


def _amount(value: float, unit: str) -> str:
    return f"-{unit}{-value:,.2f}" if value < 0 else f"{unit}{value:,.2f}"


def _ticks(lo: float, hi: float, about: int, unit: str) -> list[tuple[float, str]]:
    """About `about` round prices between lo and hi (240, 260, 280 rather than 243.38),
    each with its label, to as many places as the step needs."""
    raw = (hi - lo) / (max(about, 1) + 1)
    if not math.isfinite(raw) or raw <= 0:
        return []
    power = math.floor(math.log10(raw))
    mult = next(m for m in (1, 2, 2.5, 5, 10) if m * 10**power >= raw)
    if mult == 10:  # a step of 10**(power+1) needs that power's places, not one more
        mult, power = 1, power + 1
    step = mult * 10**power
    places = 0 if step >= 1 and float(step).is_integer() else max(2, -power + (mult == 2.5))
    first = math.ceil(lo / step)
    ticks = []
    for k in range(first, math.floor(hi / step) + 1):
        price = k * step
        if lo < price < hi:
            sign = "-" if price < 0 else ""
            ticks.append((price, f"{sign}{unit}{abs(price):,.{places}f}"))
    return ticks


def price_chart(
    dates: Sequence[datetime],
    closes: Sequence[Decimal],
    levels: Sequence[tuple[str, Decimal]] = (),
    width: int = 760,
    height: int = 260,
    grid: int = 4,
    size: str = "",
    *,
    stamp: str | None = None,
    labels: Sequence[str] | None = None,
    unit: str = "",
    name: str = "price chart",
    empty: str = "Not enough price history for a chart.",
) -> str:
    """Closes as a line with a soft fill, a few price gridlines, the first and last dates,
    and dashed lines for `levels` such as the average cost or a stop. `size` is an extra
    class for the svg (see `responsive_chart`); `stamp` the strftime for the two dates
    (chosen from the span when None); `labels` one hover label per point; `unit` goes before
    each amount ("$")."""
    # a bad quote (NaN or infinity) has no place on the chart, and would break the scale
    kept = [i for i, c in enumerate(closes) if math.isfinite(float(c))]
    if len(kept) < len(closes):
        dates = [dates[i] for i in kept] if len(dates) == len(closes) else dates
        labels = (
            [labels[i] for i in kept]
            if labels is not None and len(labels) == len(closes)
            else labels
        )
        closes = [closes[i] for i in kept]
    if len(closes) < 2:
        return f'<p class="muted">{escape(empty)}</p>'
    vals = [float(c) for c in closes]
    marks = [float(v) for _, v in levels if math.isfinite(float(v))]
    lo, hi = min(vals + marks), max(vals + marks)
    pad = (hi - lo) * 0.06 or 1.0
    lo, hi = lo - pad, hi + pad
    # room on the right for the longest axis label (about 6.6px a character at 11px)
    longest = max(len(_amount(v, unit)) for v in (lo, hi))
    left, right, top, bottom = 8, width - max(64, int(longest * 6.6) + 10), 10, height - 26
    ys = _scale(vals, lo, hi, top, bottom)
    step = (right - left) / (len(vals) - 1)
    xs = [left + i * step for i in range(len(vals))]
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, ys, strict=True))
    area = f"{left},{bottom} {line} {right},{bottom}"
    tone = "good" if vals[-1] >= vals[0] else "bad"
    extra = f" {size}" if size else ""
    hover = ""
    if labels is not None and len(labels) == len(vals):
        points = [
            [round(x, 1), round(y, 1), label, _amount(v, unit)]
            for x, y, label, v in zip(xs, ys, labels, vals, strict=True)
        ]
        hover = f' data-points="{escape(json.dumps(points, separators=(",", ":")))}"'
    parts = [
        f'<svg class="chart {tone}{extra}" viewBox="0 0 {width} {height}" width="100%" role="img" '
        f'aria-label="{escape(name)}"{hover}>'
    ]
    for price, words in _ticks(lo, hi, grid, unit):
        (y,) = _scale([price], lo, hi, top, bottom)
        parts.append(
            f'<line class="grid" x1="{left}" x2="{right}" y1="{y:.1f}" y2="{y:.1f}"/>'
            f'<text class="axis" x="{right + 6}" y="{y + 4:.1f}">{words}</text>'
        )
    parts.append(f'<polygon class="area" points="{area}"/>')
    parts.append(f'<polyline class="line" points="{line}"/>')
    # one line per price, with the names that share it, and labels kept apart
    merged: dict[float, list[str]] = {}
    for name, value in levels:
        merged.setdefault(float(value), []).append(name)
    placed: list[tuple[float, float, str]] = []
    for at, names in sorted(merged.items(), reverse=True):
        (y,) = _scale([at], lo, hi, top, bottom)
        label_y = max(y - 4, placed[-1][1] + 14) if placed else y - 4
        placed.append((y, label_y, f"{' / '.join(names)} {at:,.2f}"))
    for y, label_y, label in placed:
        parts.append(
            f'<line class="level" x1="{left}" x2="{right}" y1="{y:.1f}" y2="{y:.1f}"/>'
            f'<text class="level-label" x="{left + 4}" y="{label_y:.1f}">{escape(label)}</text>'
        )
    parts.append(f'<circle class="dot" cx="{xs[-1]:.1f}" cy="{ys[-1]:.1f}" r="3.5"/>')
    if hover:  # moved and filled in by the script, under the pointer
        parts.append(
            f'<g class="hover" visibility="hidden"><line class="cross" y1="{top}" '
            f'y2="{bottom}"/><circle class="spot" r="4"/><text class="tip" y="{top + 12}">'
            "</text></g>"
        )
    if stamp is None:
        stamp = "%b %d, %Y" if (dates[-1] - dates[0]).days > 300 else "%b %d"
    for x, anchor, when in ((left, "start", dates[0]), (right, "end", dates[-1])):
        parts.append(
            f'<text class="axis" x="{x}" y="{height - 6}" text-anchor="{anchor}">'
            f"{when.strftime(stamp)}</text>"
        )
    parts.append("</svg>")
    return "".join(parts)


def responsive_chart(
    dates: Sequence[datetime],
    closes: Sequence[Decimal],
    levels: Sequence[tuple[str, Decimal]] = (),
    **options: Any,
) -> str:
    """The price chart twice: wide for a desktop, and drawn about a phone's width for a
    phone, so its labels stay readable there instead of shrinking with a scaled-down wide
    chart. The page's CSS shows one of them (`.chart.wide` and `.chart.narrow`). `options`
    go to `price_chart` (stamp, labels, unit, name, empty)."""
    if len(closes) < 2:
        return price_chart(dates, closes, levels, **options)
    return price_chart(dates, closes, levels, size="wide", **options) + price_chart(
        dates, closes, levels, width=380, height=230, grid=3, size="narrow", **options
    )


def pnl_calendar(
    year: int, month: int, daily: Mapping[date, Decimal], today: date | None = None
) -> str:
    """One month of realized P&L as a grid of days, Monday first: each day with trades
    closed shows its P&L, green or red. A table, so it reads without the colours too."""
    weeks = calendar.Calendar(firstweekday=0).monthdayscalendar(year, month)
    total = sum((v for d, v in daily.items() if (d.year, d.month) == (year, month)), Decimal(0))
    head = "".join(
        f'<th scope="col">{d}</th>' for d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    )
    rows = []
    for week in weeks:
        cells = []
        for n in week:
            if not n:
                cells.append('<td class="pad"></td>')
                continue
            day = date(year, month, n)
            pnl = daily.get(day)
            cls = ["day"]
            if day == today:
                cls.append("today")
            if pnl is None:
                body = ""
            else:
                cls.append("good" if pnl > 0 else "bad" if pnl < 0 else "flat")
                whole = f"-${-pnl:,.0f}" if pnl < 0 else f"${pnl:,.0f}"  # cents in the title
                body = f'<span class="pnl" title="{_amount(float(pnl), "$")}">{whole}</span>'
            cells.append(f'<td class="{" ".join(cls)}"><span class="n">{n}</span>{body}</td>')
        rows.append("<tr>" + "".join(cells) + "</tr>")
    name = date(year, month, 1).strftime("%B %Y")
    tone = "good" if total > 0 else "bad" if total < 0 else "muted"
    return (
        f'<table class="cal"><caption>{name} <span class="{tone}">'
        f"{_amount(float(total), '$')}</span></caption><thead><tr>{head}</tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )
