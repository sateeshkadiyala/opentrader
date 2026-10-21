"""Small inline SVG charts for the web UI, drawn on the server: no chart library, no script."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from html import escape


def _scale(values: Sequence[float], lo: float, hi: float, top: float, bottom: float) -> list[float]:
    span = (hi - lo) or 1.0
    return [bottom - (v - lo) / span * (bottom - top) for v in values]


def sparkline(values: Sequence[Decimal | float], width: int = 220, height: int = 44) -> str:
    """A bare trend line, rising green or falling red. Empty for fewer than two points."""
    if len(values) < 2:
        return ""
    vals = [float(v) for v in values]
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


def price_chart(
    dates: Sequence[datetime],
    closes: Sequence[Decimal],
    levels: Sequence[tuple[str, Decimal]] = (),
    width: int = 760,
    height: int = 260,
    grid: int = 4,
    size: str = "",
) -> str:
    """Daily closes as a line with a soft fill, a few price gridlines, the first and last
    dates, and dashed lines for `levels` such as the average cost or a stop. `size` is an
    extra class for the svg (see `responsive_chart`)."""
    if len(closes) < 2:
        return '<p class="muted">Not enough price history for a chart.</p>'
    left, right, top, bottom = 8, width - 64, 10, height - 26
    vals = [float(c) for c in closes]
    marks = [float(v) for _, v in levels]
    lo, hi = min(vals + marks), max(vals + marks)
    pad = (hi - lo) * 0.06 or 1.0
    lo, hi = lo - pad, hi + pad
    ys = _scale(vals, lo, hi, top, bottom)
    step = (right - left) / (len(vals) - 1)
    xs = [left + i * step for i in range(len(vals))]
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, ys, strict=True))
    area = f"{left},{bottom} {line} {right},{bottom}"
    tone = "good" if vals[-1] >= vals[0] else "bad"
    extra = f" {size}" if size else ""
    parts = [
        f'<svg class="chart {tone}{extra}" viewBox="0 0 {width} {height}" width="100%" role="img" '
        f'aria-label="price chart">'
    ]
    for k in range(grid):
        price = lo + (hi - lo) * (k + 0.5) / grid
        (y,) = _scale([price], lo, hi, top, bottom)
        parts.append(
            f'<line class="grid" x1="{left}" x2="{right}" y1="{y:.1f}" y2="{y:.1f}"/>'
            f'<text class="axis" x="{right + 6}" y="{y + 4:.1f}">{price:,.2f}</text>'
        )
    parts.append(f'<polygon class="area" points="{area}"/>')
    parts.append(f'<polyline class="line" points="{line}"/>')
    # one line per price, with the names that share it, and labels kept apart
    merged: dict[float, list[str]] = {}
    for name, value in levels:
        merged.setdefault(float(value), []).append(name)
    placed: list[tuple[float, float, str]] = []
    for value, names in sorted(merged.items(), reverse=True):
        (y,) = _scale([value], lo, hi, top, bottom)
        label_y = max(y - 4, placed[-1][1] + 14) if placed else y - 4
        placed.append((y, label_y, f"{' / '.join(names)} {value:,.2f}"))
    for y, label_y, label in placed:
        parts.append(
            f'<line class="level" x1="{left}" x2="{right}" y1="{y:.1f}" y2="{y:.1f}"/>'
            f'<text class="level-label" x="{left + 4}" y="{label_y:.1f}">{escape(label)}</text>'
        )
    parts.append(f'<circle class="dot" cx="{xs[-1]:.1f}" cy="{ys[-1]:.1f}" r="3.5"/>')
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
) -> str:
    """The price chart twice: wide for a desktop, and drawn about a phone's width for a
    phone, so its labels stay readable there instead of shrinking with a scaled-down wide
    chart. The page's CSS shows one of them (`.chart.wide` and `.chart.narrow`)."""
    if len(closes) < 2:
        return price_chart(dates, closes, levels)
    return price_chart(dates, closes, levels, size="wide") + price_chart(
        dates, closes, levels, width=380, height=230, grid=3, size="narrow"
    )
