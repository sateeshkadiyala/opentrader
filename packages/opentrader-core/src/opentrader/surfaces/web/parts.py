"""Tables, tiles, charts and cards the pages are built from."""

from __future__ import annotations

import re
import secrets
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ...backtest import BacktestError
from ...core.models import (
    Account,
    AssetClass,
    Order,
    OrderIntent,
    OrderType,
    Position,
    Quote,
    Side,
)
from ...core.options import (
    describe_contract,
    multiplier,
    resolve_instrument,
    underlying_of,
)
from ...core.spreads import describe_intent, describe_legs, limit_words
from ...governance import riskfile
from ...governance.calendar import MARKET_TZ
from ...governance.live import is_live_ref
from ...governance.risk import HARD_LIMITS, MAX_CRYPTO_STOP_LIMIT_PCT, REVIEWER_KEYS, RiskLimits
from ...journal import JournalEvent, Results
from ...journal.challenges import Score as ChallengeScore
from ...playbooks.packs import (
    PackError,
    installed_packs,
)
from ...tools.registry import Tier
from ...triggers.config import ALERT_KINDS, Notify
from ...triggers.inbox import InboxItem
from ..charts import pnl_calendar, responsive_chart
from ..mcp_ui import ServerView
from .common import _SECRET, SPANS, SYMBOL, Snapshot, _count, _money, _signed


def _table(head: list[str], rows: list[list[str]], num: Sequence[int] = ()) -> str:
    """`rows` hold HTML: callers escape what came from outside. Columns in `num` hold
    numbers and line up on the right."""

    def cls(i: int) -> str:
        return ' class="num"' if i in num else ""

    th = "".join(f"<th{cls(i)}>{escape(h)}</th>" for i, h in enumerate(head))
    # each cell carries its column's name: on a phone the rows stack, label beside value
    labels = [f' data-label="{escape(h)}"' for h in head]
    trs = "".join(
        "<tr>"
        + "".join(
            f"<td{cls(i)}{labels[i] if i < len(labels) else ''}>{c}</td>" for i, c in enumerate(row)
        )
        + "</tr>"
        for row in rows
    )
    return (
        f'<div class="table stack"><table><thead><tr>{th}</tr></thead><tbody>{trs}</tbody>'
        "</table></div>"
    )


def _backtest_trade(t: dict[str, Any]) -> list[str]:
    return [
        f'<span class="nowrap">{escape(t["opened"])}</span>',
        f'<span class="nowrap">{escape(t["closed"])}</span>',
        _symbol_link(t["symbol"]) if SYMBOL.match(t["symbol"]) else "",
        escape(t["quantity"]),
        escape(t["entry"]),
        escape(t["exit"]),
        _signed(Decimal(str(t["pnl"])), colored=True),
        f"{t['r']:+.2f}" if t.get("r") is not None else "",
        escape(t["exit_by"]),
    ]


def _form_day(text: str | None, default: date) -> date:
    text = (text or "").strip()
    if not text:
        return default
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise BacktestError(f"{text!r} is not a date like 2024-01-31") from None


def _pct_cell(value: Any, colored: bool = True) -> str:
    if value is None:
        return "-"
    text = f"{value:+.2f}%"
    return f'<span class="{"good" if value >= 0 else "bad"}">{text}</span>' if colored else text


def _short_list(items: Sequence[str], keep: int = 4) -> str:
    more = len(items) - keep
    return ", ".join(items[:keep]) + (f" +{more}" if more > 0 else "")


def _backtest_result(d: dict[str, Any]) -> str:
    """One saved backtest: headline tiles, the equity curve, why entries were sized or
    skipped, and the trades."""
    s = d.get("summary") or {}
    symbols = d.get("symbols") or []
    links = ", ".join(_symbol_link(x) for x in symbols[:12] if SYMBOL.match(x))
    head = (
        f'<p class="lead"><strong>{escape(d.get("strategy", ""))}</strong> on {links}, '
        f"{escape(str(d.get('start')))} to {escape(str(d.get('end')))} "
        f'<span class="muted">({escape(d.get("settings", ""))})</span></p>'
    )
    bh = d.get("buy_and_hold_pct")
    rate = s.get("win_rate_pct")
    pf, avg_r = s.get("profit_factor"), s.get("average_r")
    tiles = [
        _tile(
            "Return",
            _pct_cell(d.get("return_pct")),
            f"buy and hold {_pct_cell(bh, colored=False)}" if bh is not None else "",
        ),
        _tile(
            "A year",
            _pct_cell(d.get("cagr_pct")),
            f"Sharpe {d['sharpe']:.2f}" if d.get("sharpe") is not None else "",
        ),
        _tile(
            "Max drawdown",
            _pct_cell(d.get("max_drawdown_pct")),
            f"in the market {d.get('exposure_pct') or 0:.0f}% of days",
        ),
        _tile(
            "Trades",
            str(s.get("trades", 0)),
            f"{rate:.0f}% won" if rate is not None else "",
        ),
        _tile(
            "Profit factor",
            f"{pf:.2f}" if pf is not None else "-",
            f"average {avg_r:+.2f}R" if avg_r is not None else "",
        ),
        _tile(
            "Final equity",
            f"${d.get('final_equity') or 0:,.2f}",
            f"from ${d.get('starting_equity') or 0:,.0f}",
        ),
    ]
    parts = [head, f'<div class="tiles">{"".join(tiles)}</div>']
    curve = d.get("equity_curve") or []
    if len(curve) >= 2:
        dates = [datetime.fromisoformat(day) for day, _ in curve]
        values = [Decimal(str(v)) for _, v in curve]
        start_eq = Decimal(str(d.get("starting_equity") or values[0]))
        chart = responsive_chart(dates, values, [("start", start_eq)])
        parts.append(f'<div class="card chartbox">{chart}</div>')
    facts = []
    if d.get("sized_by"):
        facts.append(
            "Sizes set by "
            + ", ".join(f"{escape(k)} ({n})" for k, n in sorted(d["sized_by"].items()))
        )
    if d.get("skipped_entries"):
        facts.append(
            "Entries skipped: "
            + ", ".join(f"{escape(k)} ({n})" for k, n in sorted(d["skipped_entries"].items()))
        )
    if d.get("exits"):
        facts.append(
            "Exits: " + ", ".join(f"{escape(k)} ({n})" for k, n in sorted(d["exits"].items()))
        )
    facts.extend(escape(n) for n in (d.get("notes") or [])[:8])
    if facts:
        parts.append('<ul class="facts">' + "".join(f"<li>{f}</li>" for f in facts) + "</ul>")
    trades = d.get("trades") or []
    if trades:
        columns = ["Opened", "Closed", "Symbol", "Shares", "Entry", "Exit", "P&L", "R", "Exit by"]
        rows = [_backtest_trade(t) for t in reversed(trades[-200:])]
        parts.append("<h2>Latest trades</h2>")
        parts.append(_table(columns, rows[:15], num=(3, 4, 5, 6, 7)))
        if len(rows) > 15:
            parts.append(
                f'<details class="help"><summary>All {len(rows)} trades</summary>'
                f"{_table(columns, rows, num=(3, 4, 5, 6, 7))}</details>"
            )
    else:
        parts.append(_empty("No trades: the strategy never bought in this period."))
    return "\n".join(parts)


def _quote_price(q: Quote | None) -> Decimal | None:
    return (q.last or q.bid or q.ask) if q is not None else None


def _change(last: Decimal, prev: Decimal | None) -> tuple[str, str]:
    """The move from the previous close in words, and its tone (good, bad or "")."""
    if not prev:
        return "", ""
    move = last - prev
    return (
        f"{'+' if move >= 0 else '-'}{abs(move):,.2f} ({move / prev:+.2%})",
        "good" if move >= 0 else "bad",
    )


def _quote_inner(last: Decimal, prev: Decimal | None, quote: Quote | None) -> str:
    change, tone = _change(last, prev)
    stamp = (
        f"as of {quote.ts.astimezone(MARKET_TZ):%b %d %H:%M} New York"
        if quote is not None
        else "last close"
    )
    return (
        f'<span class="big">{last:,.2f}</span> <span class="chg {tone}">{change}</span> '
        f'<span class="muted stamp">{stamp}</span>'
    )


def _span_picker(symbol: str, span: str) -> str:
    links = " · ".join(
        f'<strong class="chosen" aria-current="true">{name}</strong>'
        if name == span
        else f'<a href="/symbol?s={quote(symbol)}&amp;range={name}">{name}</a>'
        for name in SPANS
    )
    return f'<p class="windows ranges" aria-label="Chart range">{links}</p>'


def _day_label(ts: datetime) -> str:
    return ts.astimezone(MARKET_TZ).strftime("%b %d, %Y")


def _calendars(results: Results, since: datetime | None, most: int = 6) -> str:
    """A month grid of realized P&L for each month of the window (newest first), or for
    all time the newest months with a trade closed, and this month."""
    daily = results.by_day(MARKET_TZ)
    today = datetime.now(MARKET_TZ).date()
    if since is not None:
        first = since.astimezone(MARKET_TZ).date()
        months: list[tuple[int, int]] = []
        y, m = today.year, today.month
        while (y, m) >= (first.year, first.month) and len(months) < most:
            months.append((y, m))
            y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    else:
        months = sorted({(d.year, d.month) for d in daily} | {(today.year, today.month)})
        months = months[::-1][:most]
    return (
        '<div class="cals">'
        + "".join(f'<div class="card">{pnl_calendar(y, m, daily, today)}</div>' for y, m in months)
        + "</div>"
    )


def _today_tile(a: Account, snaps: Sequence[JournalEvent], now: datetime) -> str:
    """Today's change, measured from the last close when the broker says what the account was
    worth then. Otherwise from the first equity on record today (the risk gate records one
    at the day's first order), and the tile says when that was: it isn't the open."""
    if a.last_close_equity:
        base, since = a.last_close_equity, "since the last close"
    else:
        today = now.astimezone(MARKET_TZ).date()
        first = None
        for e in snaps:  # newest first: the last one of today is the day's first
            if e.ts.astimezone(MARKET_TZ).date() != today:
                break
            first = e
        if first is None or not Decimal(str(first.payload["equity"])):
            return _tile("Today", "-", "no equity recorded yet today")
        base = Decimal(str(first.payload["equity"]))
        since = f"since {first.ts.astimezone(MARKET_TZ):%H:%M} New York time"
    move = a.equity - base
    return _tile("Today", _signed(move, colored=True), f"{move / base:+.2%} {since}")


_MCP_STATUS = {
    "up": ("good", "up"),
    "down": ("bad", "down"),
    "connecting": ("warn", "connecting"),
    "idle": ("muted", "not connected yet"),
    "new": ("muted", "not connected: added since the UI started"),
}


def _mcp_login_note(login: Any) -> str:
    server = escape(login.server)
    if not login.done:
        link = (
            f' If no browser window opened, <a href="{escape(login.url)}" target="_blank" '
            'rel="noopener noreferrer">open the sign-in page</a>.'
            if login.url
            else ""
        )
        return (
            f'<p class="flash">Signing in to {server}: finish in the browser on this machine. '
            f"It comes back to 127.0.0.1 when you're done.{link}</p>"
        )
    if login.error:
        return f'<p class="flash bad">Sign-in to {server} failed: {escape(_mask(login.error))}</p>'
    return f'<p class="flash">Signed in to {server}. The tokens are in the OS keychain.</p>'


_NOTIFY_APPS = {"telegram": "Telegram", "discord": "Discord", "slack": "Slack", "email": "Email"}


def _notify_card(n: Notify, can_test: bool) -> str:
    """One [[notify]] destination: where it sends, what it gets, its brief, and Send test."""
    app = _NOTIFY_APPS.get(n.connector, n.connector)
    head = (
        f'<div class="mcphead"><strong>{escape(_mask(n.ref))}</strong> '
        f'<span class="pill none">{escape(app)}</span> '
        f'<span class="muted">to {escape(_mask(n.where()))}</span></div>'
    )
    gets = [ALERT_KINDS[k] for k in ALERT_KINDS if k in n.alerts]
    lines = [head, "<ul>"]
    said = f"Gets: {'; '.join(gets)}" if gets else "Gets no alerts"
    lines.append(f"<li>{escape(said)}</li>")
    if n.takes_taps:
        how = "with Approve and Decline buttons" if n.approvals else "to read, without buttons"
        lines.append(f"<li>Tickets {how}</li>")
    elif "tickets" in n.alerts:
        lines.append("<li>Tickets to read, with where to approve them (no buttons)</li>")
    brief = f"{n.brief.at:%H:%M} New York time, {n.brief.days} days" if n.brief else "not sent here"
    lines.append(f"<li>Morning brief: {escape(brief)}</li></ul>")
    if can_test:
        lines.append(
            '<form method="post" action="/settings/notify/test" class="inline">'
            f'<input type="hidden" name="ref" value="{escape(n.ref)}">'
            '<button class="small">Send test</button></form>'
        )
    return f'<div class="card notifydest">{"".join(lines)}</div>'


def _mcp_server(v: ServerView, seen: str) -> str:
    tone, word = _MCP_STATUS.get(v.status, ("muted", v.status))
    name = escape(v.name)
    head = (
        f'<div class="mcphead"><strong>{name}</strong> <span class="{tone}">● {word}</span>'
        f' <span class="muted">{escape(v.transport)}: <code>{escape(_mask(v.where))}</code>'
        "</span></div>"
    )
    actions = []
    hidden = f'<input type="hidden" name="server" value="{name}">'
    if v.status in ("up", "down", "new", "idle"):
        label = "Reconnect" if v.status in ("up", "down") else "Connect"
        actions.append(
            f'<form method="post" action="/settings/mcp/reconnect" class="inline">{hidden}'
            f'<button class="small">{label}</button></form>'
        )
    if v.oauth:
        again = v.signed_in.startswith("signed in")
        actions.append(
            f'<span class="muted">{escape(v.signed_in)}</span>'
            f'<form method="post" action="/settings/mcp/login" class="inline">{hidden}'
            f'<button class="small">{"Sign in again" if again else "Sign in"}</button></form>'
        )
    lines = [head]
    if actions:
        lines.append(f'<div class="mcpacts">{" ".join(actions)}</div>')
    if v.error:
        lines.append(f'<p class="bad">{escape(_mask(v.error))}</p>')
    if v.secrets:
        found = ", ".join(
            f"<code>{escape(n)}</code> "
            + (
                f'<span class="bad">missing: run <code>opentrader mcp secret {name} '
                f"{escape(n)}</code></span>"
                if where == "missing"
                else f'<span class="muted">from {escape(where)}</span>'
            )
            for n, where in v.secrets
        )
        lines.append(f"<p>Secrets: {found}</p>")
    if v.read_only:
        lines.append(
            '<p class="muted">read_only is on: the agent gets only the tools the server marks '
            "read-only. It can't be turned off here."
            + (
                " Robinhood's order tools stay hidden: they would trade real money without "
                "opentrader's risk checks or journal."
                if v.robinhood
                else ""
            )
            + "</p>"
        )
    if v.wildcard is not None:
        lines.append(
            f'<p class="muted">tiers = {{ "*" = "{v.wildcard.value}" }}: every tool without '
            "its own tier runs at that tier.</p>"
        )
    if v.tools:
        rows = [_mcp_tool_row(v, t, seen) for t in v.tools]
        lines.append(_table(["Tool", "Tier", "Change"], rows))
    elif v.status == "up":
        lines.append('<p class="muted">The server lists no tools.</p>')
    return f'<div class="card mcp">{"".join(lines)}</div>'


def _mcp_tool_row(v: ServerView, t: Any, seen: str) -> list[str]:
    name = escape(t.name)
    if t.tier is None:
        return [f"<code>{name}</code>", f'<span class="muted">{escape(t.hidden)}</span>', ""]
    tone = "warn" if t.tier is Tier.TRADE else "good"
    hint = " · the server says it only reads" if t.read_only_hint else ""
    running = (
        f'<br><span class="warn">running as {t.running.value} until reconnected</span>'
        if t.running is not None
        else ""
    )
    tier = (
        f'<strong class="{tone}">{t.tier.value}</strong> '
        f'<span class="muted">{escape(t.source)}{hint}</span>{running}'
    )
    options = "".join(
        f'<option value="{x.value}"{" selected" * (x is t.tier)}>{x.value}</option>'
        for x in (Tier.TRADE, Tier.NOTIFY, Tier.ANALYZE, Tier.READ)
    )
    confirm = (
        _TRUST_BOX if t.can_loosen else '<span class="muted">can only be made stricter here</span>'
    )
    form = (
        '<form method="post" action="/settings/mcp/tier" class="inline tierform">'
        f'<input type="hidden" name="server" value="{escape(v.name)}">'
        f'<input type="hidden" name="tool" value="{name}">'
        f'<input type="hidden" name="seen" value="{escape(seen)}">'
        f'<select name="tier" aria-label="Tier for {name}">{options}</select>'
        f'{confirm}<button class="small">Save</button></form>'
    )
    return [f"<code>{name}</code>", tier, form]


def _settings_tabs(here: str) -> str:
    links = " · ".join(
        f'<strong class="chosen" aria-current="page">{name}</strong>'
        if href == here
        else f'<a href="{href}">{name}</a>'
        for href, name in _SETTINGS
    )
    return f'<p class="windows tabs"><a href="/settings">Settings</a>: {links}</p>'


# the opt-in for browser notifications: the script shows the button where it can work
_NOTIFY_CARD = (
    '<div class="card notify"><strong>Notifications</strong><div class="muted">The tab\'s '
    "title counts what waits for you, as (2) Signals. A browser notification for each new one "
    "too, while a page of this UI is open (a ticket expires if nobody approves it):</div>"
    '<p><button type="button" class="small" data-notify hidden>Notify me of new signals'
    '</button><span class="muted" data-notify-off> Needs JavaScript and a browser that '
    "shows notifications.</span></p></div>"
)


# a short word on what each risk limit does, for the form
_RISK_HELP = {
    "kill_switch": "on blocks every new order",
    "allow_live": "off turns live trading off for every account",
    "asset_classes": "equity, option, crypto",
    "symbols": "allow list; empty allows any symbol",
    "blocked_symbols": "never trade these",
    "market_hours_only": "NYSE regular session only",
    "market_closed_dates": "one-off closures, such as 2027-01-09",
    "max_order_notional": "dollars per order",
    "max_position_pct": "of equity, after the order",
    "max_daily_loss_pct": "of start-of-day equity; blocks new buys",
    "price_band_pct": "limit price from the latest quote",
    "check_quote_age": "refuse old quotes while the market is open",
    "max_spread_pct": "refuse market orders into a wider bid/ask spread",
    "market_gap_pct": "while closed, check market buys this far above the quote",
    "max_risk_per_trade_pct": "of equity, lost if the stop is hit",
    "require_stop_loss": "refuse buys without a stop-loss",
    "max_options_pct": "long option premium, of equity",
    "option_price_band_pct": "limit price from the midpoint",
    "max_crypto_pct": "crypto held and open buys, of equity",
    "crypto_stop_limit_pct": "a crypto stop-limit's limit, below its stop; more than 0, at most "
    f"{MAX_CRYPTO_STOP_LIMIT_PCT}",
    "reviewer_model": "provider:model; empty turns the reviewer off",
    "reviewer_mode": "advise shows its verdict; block also stops a reject",
    "reviewer_timeout_seconds": "0 waits 60s, or 180s for an Ollama model",
}


# what each limit is called on the form; risk.toml's own key shows when you hover it
_RISK_LABELS = {
    "kill_switch": "Kill switch",
    "allow_live": "Live trading",
    "asset_classes": "Asset classes",
    "symbols": "Only these symbols",
    "blocked_symbols": "Blocked symbols",
    "market_hours_only": "Market hours only",
    "market_closed_dates": "Extra closed days",
    "max_order_notional": "Max order size ($)",
    "max_position_pct": "Max position (%)",
    "max_open_positions": "Max open positions",
    "max_orders_per_day": "Max orders a day",
    "max_daily_loss_pct": "Max daily loss (%)",
    "price_band_pct": "Limit price band (%)",
    "check_quote_age": "Check quote age",
    "max_quote_age_minutes": "Max quote age (minutes)",
    "max_spread_pct": "Max spread (%)",
    "market_gap_pct": "Overnight gap (%)",
    "max_risk_per_trade_pct": "Max risk per trade (%)",
    "require_stop_loss": "Require a stop-loss",
    "max_options_pct": "Max options (%)",
    "option_price_band_pct": "Option price band (%)",
    "allow_covered_options": "Allow covered options",
    "allow_same_day_expiry": "Allow same-day expiry",
    "max_crypto_pct": "Max crypto (%)",
    "crypto_stop_limit_pct": "Crypto stop-limit gap (%)",
    "reviewer_model": "Reviewer model",
    "reviewer_mode": "Reviewer mode",
    "reviewer_timeout_seconds": "Reviewer wait (seconds)",
}


def _risk_label(name: str) -> str:
    return _RISK_LABELS.get(name, name.replace("_", " ").capitalize())


def _risk_form(current: RiskLimits, typed: dict[str, str]) -> str:
    numbers: list[str] = []
    switches: list[str] = []
    lists: list[str] = []
    reviewer: list[str] = []
    for name in riskfile.editable():
        value = typed.get(name, riskfile.form_value(current, name))
        words = f'<span title="{name} in risk.toml">{escape(_risk_label(name))}</span>'
        help_text = _RISK_HELP.get(name, "")
        default = getattr(current, name)
        if name == "reviewer_mode":
            options = "".join(
                f"<option{' selected' if value == v else ''}>{v}</option>"
                for v in ("advise", "block")
            )
            reviewer.append(
                f'<label>{words} <select name="{name}">{options}</select>'
                f'<span class="muted">{escape(help_text)}</span></label>'
            )
        elif name == "reviewer_model":
            reviewer.append(
                f'<label>{words} <input name="{name}" value="{escape(value)}" maxlength="120" '
                'placeholder="off, or such as anthropic:claude-haiku-4-5">'
                f'<span class="muted">{escape(help_text)}</span></label>'
            )
        elif isinstance(default, bool):
            if name == "allow_live" and not current.allow_live:
                switches.append(
                    f'<label>{words} <span class="nowrap"><strong>Off</strong></span>'
                    '<span class="muted">turned back on only in risk.toml</span></label>'
                )
                continue
            options = "".join(
                f'<option value="{v}"{" selected" if value == v else ""}>{shown}</option>'
                for v, shown in (("true", "On"), ("false", "Off"))
            )
            switches.append(
                f'<label>{words} <select name="{name}">{options}</select>'
                f'<span class="muted">{escape(help_text)}</span></label>'
            )
        elif isinstance(default, frozenset):
            lists.append(
                f'<label>{words} <input name="{name}" value="{escape(value)}" maxlength="500">'
                f'<span class="muted">{escape(help_text)}</span></label>'
            )
        else:
            cap = HARD_LIMITS.get(name)
            limit = f"at most {cap:,}" if cap is not None else ""
            sub = "; ".join(t for t in (help_text, limit) if t)
            field = (
                f'<label>{words} <input name="{name}" value="{escape(value)}" '
                f'inputmode="decimal" maxlength="20"><span class="muted">{escape(sub)}</span>'
                "</label>"
            )
            (reviewer if name in REVIEWER_KEYS else numbers).append(field)
    return (
        '<form method="post" action="/settings/risk/save" class="riskform">'
        f'<h2>Limits</h2><div class="grid">{"".join(numbers)}</div>'
        f'<h2>Switches</h2><div class="grid">{"".join(switches)}</div>'
        f'<h2>Lists</h2><div class="grid">{"".join(lists)}</div>'
        '<h2>Reviewer</h2><p class="muted">A second model reads each order ticket once the '
        "checks pass, before you approve it. Its reject or silence stops a standing rule "
        "from approving; in block mode its reject also blocks the order. Turning it off, or "
        "from block to advise, asks you to confirm.</p>"
        f'<div class="grid">{"".join(reviewer)}</div>'
        '<p><button class="primary">Save limits</button> '
        '<a href="/settings/risk">Undo my changes</a></p></form>'
    )


def _risk_review(token: str, plan: riskfile.RiskPlan) -> str:
    """The confirm step for a change that loosens a limit: what changes, and a box to tick."""
    rows = [
        [
            escape(_risk_label(c.name)),
            escape(c.old or "none"),
            escape(c.new or "none"),
            '<span class="bad">looser</span>' if c.looser else '<span class="good">tighter</span>',
        ]
        for c in plan.changes
    ]
    n = len(plan.loosens)
    return (
        '<div class="card confirm" role="alert"><p><strong>'
        f"This loosens {_count(n, 'limit')}.</strong> Orders the checks block today could go "
        "through. Nothing is saved until you confirm.</p>"
        f"{_table(['Limit', 'Now', 'New', ''], rows)}"
        '<form method="post" action="/settings/risk/confirm">'
        f'<input type="hidden" name="review" value="{escape(token)}">'
        f"{_LOOSEN_BOX}"
        '<button class="danger">Save the looser limits</button> '
        '<a href="/settings/risk">Cancel</a></form></div>'
    )


def _doctor_lines(lines: Sequence[tuple[str, str]]) -> str:
    tags = {"ok": ("good", "ok"), "warn": ("warn", "warn"), "fail": ("bad", "FAIL")}
    out = []
    for level, text in lines:
        if level == "note":
            out.append(f'<li class="note-line">{escape(text.strip())}</li>')
        else:
            tone, word = tags.get(level, ("muted", level))
            out.append(f'<li><span class="tag {tone}">{word}</span> {escape(text.strip())}</li>')
    return f'<ul class="doctor card">{"".join(out)}</ul>'


def _key_tone(where: str) -> str:
    if where.startswith("not set (optional)") or where == "needs no keys":
        return "muted"
    return "bad" if where.startswith(("not set", "not installed")) else "good"


def _event_id(text: str) -> str:
    """A journal id from the address, or "": ASCII digits, few enough for SQLite (isdigit()
    also takes "²", and int() then fails or overflows the query)."""
    return text if re.fullmatch(r"[0-9]{1,18}", text) else ""


def _remember(store: dict[str, Any], value: Any, keep: int = 20) -> str:
    """Keep `value` under a new token, and only the newest `keep` of them."""
    token = secrets.token_urlsafe(9)
    store[token] = value
    for old in list(store)[:-keep]:
        del store[old]
    return token


def _mask(text: str) -> str:
    """`text` with anything that looks like a key or token blanked out."""
    return _SECRET.sub("••••••", str(text))


def installed_packs_safe(where: Path) -> dict[str, dict[str, Any]]:
    try:
        return installed_packs(where)
    except PackError:
        return {}


_CHALLENGE_WORDS = {
    "running": "Running",
    "passed": "Passed",
    "failed": "Failed",
    "missed": "Missed the goal",
    "stopped": "Stopped early",
}


def _short_day(ts: datetime) -> str:
    """Oct 22: the market's day."""
    day = ts.astimezone(MARKET_TZ)
    return f"{day:%b} {day.day}"


def _challenge_card(s: ChallengeScore) -> str:
    c = s.challenge
    left = max((c.end - datetime.now(UTC)).days, 0)
    state = "Failed" if s.state == "failed" else f"{left} day{'s' * (left != 1)} left"
    tone = "bad" if s.state == "failed" else ("good" if s.goal_reached else "")
    note = ""
    if s.why:
        note = f'<p class="bad">Failed: {escape(s.why)}.</p>'
    elif s.goal_reached:
        note = '<p class="good">Goal reached. Keep to the rules until it ends to pass.</p>'
    more = "".join(f"<li>{escape(b)}</li>" for b in s.breaks[1:])
    trades = (
        f"{s.trades.trades} closed trade{'s' * (s.trades.trades != 1)}, "
        f"{s.trades.wins} won, P&amp;L {_signed(s.trades.pnl)}"
        if s.trades.trades
        else "No closed trades yet"
    )
    rules = "".join(f"<li>{escape(r)}</li>" for r in c.rules(MARKET_TZ))
    return f"""<section class="card challenge">
<h2>{escape(c.name)} <span class="muted">on {escape(c.account_ref)} · {state}</span></h2>
<div class="meter" role="progressbar" aria-label="progress to the goal"
  aria-valuemin="0" aria-valuemax="100" aria-valuenow="{s.progress:.0f}"><span
  class="{tone}" style="width: {s.progress:.0f}%"></span></div>
<p><strong class="{tone}">{s.return_pct:+.2f}%</strong> of +{c.goal_pct.normalize():f}% ·
equity ${s.equity:,.2f} · max drawdown {s.max_drawdown_pct:.2f}% · {trades}</p>
{note}{f'<ul class="bad">{more}</ul>' if more else ""}
<details><summary>Rules</summary><ul>{rules}</ul></details>
<form method="post" action="/challenges/stop"><input type="hidden" name="name"
  value="{escape(c.name)}"><button>Stop challenge</button></form>
</section>"""


def _empty(text: str) -> str:
    return f'<div class="empty">{escape(text)}</div>'


def _tile(label: str, value: str, sub: str = "") -> str:
    """`label` and `sub` hold HTML: callers escape what came from outside."""
    return (
        f'<div class="tile"><div class="label">{label}</div><div class="value">{value}</div>'
        f'<div class="sub">{sub}</div></div>'
    )


def _last(p: Position, quote: Quote | None) -> Decimal | None:
    """What closing would get: the last trade, else the bid for a long, the ask for a short."""
    last = None
    if quote is not None:
        last = quote.last or (quote.bid if p.quantity > 0 else quote.ask)
    if last is None and p.market_value is not None and p.quantity:
        last = p.market_value / p.quantity / multiplier(p.instrument)
    return last


def _stops(snap: Snapshot, symbol: str, long: bool) -> list[Order]:
    exit_side = Side.SELL if long else Side.BUY
    return [
        o
        for o in snap.open_orders
        if o.intent.instrument.symbol == symbol
        and o.intent.side == exit_side
        and o.intent.stop_price is not None
    ]


def _open_risk(snap: Snapshot) -> tuple[Decimal, int]:
    """Dollars lost if every protective stop filled at its price, and how many positions
    have no stop at all."""
    risk, bare = Decimal(0), 0
    for p in snap.positions:
        stops = _stops(snap, p.instrument.symbol, p.quantity > 0)
        if not stops:
            bare += 1
            continue
        last = _last(p, snap.quotes.get(p.instrument.symbol)) or p.avg_price
        stop = stops[0].intent.stop_price
        assert stop is not None
        risk += max((last - stop) * p.quantity, Decimal(0))
    return risk, bare


def _symbol_link(symbol: str) -> str:
    """A link to the symbol's page; an option contract links to its stock's page."""
    inst = resolve_instrument(symbol)
    s = escape(describe_contract(inst))
    return f'<a class="sym" href="/symbol?s={quote(underlying_of(inst))}">{s}</a>'


def _positions(snap: Snapshot, trade: bool = False, add_stop: bool = True) -> str:
    """The positions table. With `trade`, a long without a stop gets Add stop (unless
    `add_stop` is off: a symbol's page has its own), and an option contract a Close (its
    stock's page has the option ticket)."""
    rows = []
    for p in snap.positions:
        symbol = p.instrument.symbol
        last = _last(p, snap.quotes.get(symbol))
        value = pnl = ""
        if last is not None:
            mult = multiplier(p.instrument)
            gain = (last - p.avg_price) * p.quantity * mult
            cost = abs(p.quantity) * p.avg_price * mult
            tone = "good" if gain >= 0 else "bad"
            value = _money(abs(last * p.quantity * mult))
            pct = f'<br><small class="{tone}">{gain / cost:+.2%}</small>' if cost else ""
            pnl = f'<span><span class="{tone}">{_signed(gain)}</span>{pct}</span>'
        stops = _stops(snap, symbol, p.quantity > 0)
        stop = f"{stops[0].intent.stop_price}" if stops else '<span class="bad">none</span>'
        option = p.instrument.option
        page = f"/symbol?s={quote(underlying_of(p.instrument))}"
        exits = p.instrument.asset_class in _EXITS_ON
        if not stops and trade and add_stop and p.quantity > 0 and exits:
            add = f'<a class="btn" href="{page}&amp;exit=stop#exit">Add stop</a>'
            stop = f"<span>{stop} {add}</span>"
        if option is not None:  # an option closes at a limit, on its stock's page
            close = (
                f'<a href="{page}&amp;opt={quote(symbol)}&amp;act=close#optticket">Close</a>'
                if trade
                else ""
            )
        else:
            close = f'<a href="/symbol?s={quote(symbol)}&amp;confirm=close">Close</a>'
        rows.append(
            [
                _symbol_link(symbol),
                f"{p.quantity.normalize():f}",
                f"{p.avg_price:,.2f}",
                f"{last:,.2f}" if last is not None else "",
                value,
                pnl,
                stop,
                close,
            ]
        )
    head = ["Symbol", "Shares", "Average", "Last", "Value", "P&L", "Stop", ""]
    return _table(head, rows, num=(1, 2, 3, 4, 5, 6)).replace(
        '<td data-label=""><a href="/symbol?s=', '<td class="act" data-label=""><a href="/symbol?s='
    )


def _orders(orders: Sequence[Order], back: str, changes: dict[str, str] | None = None) -> str:
    """Open orders with Cancel, and Change stop or Change target on the exit orders in
    `changes` (order id: "stop" or "target")."""
    rows = []
    for o in orders:
        row = _order_row(o)
        what = (changes or {}).get(o.order_id)
        change = ""
        if what:
            page = quote(o.intent.instrument.symbol)
            href = f"/symbol?s={page}&amp;exit={what}&amp;order={quote(o.order_id)}#exit"
            change = f'<a class="btn" href="{href}">Change {what}</a> '
        row.append(
            f'{change}<form method="post" action="/orders/cancel" class="inline">'
            f'<input type="hidden" name="order" value="{escape(o.order_id)}">'
            f'<input type="hidden" name="back" value="{escape(back)}">'
            f"{_LIVE_CANCEL if is_live_ref(o.intent.account_ref) else ''}"
            '<button class="small">Cancel</button></form>'
        )
        rows.append(row)
    head = ["Order", "Side", "Shares", "Symbol", "Type", "Status", ""]
    return _table(head, rows, num=(2,))


def _order_text(item: InboxItem) -> str:
    i = item.intent
    how = limit_words(i) if i.limit_price is not None else i.order_type.value
    return f"{i.side.value.upper()} {i.quantity.normalize():f} {describe_intent(i)} {how}"


def _order_row(o: Order) -> list[str]:
    i = o.intent
    kind = {
        OrderType.MARKET: "market",
        OrderType.LIMIT: limit_words(i),
        OrderType.STOP: f"stop {i.stop_price}",
        OrderType.STOP_LIMIT: f"stop {i.stop_price} limit {i.limit_price}",
    }.get(i.order_type, i.order_type.value)
    return [
        f'<span class="muted">{escape(o.order_id)}</span>',
        escape(i.side.value),
        f"{(i.quantity - o.filled_quantity).normalize():f}",
        _spread_link(i) if i.legs else _symbol_link(i.instrument.symbol),
        escape(kind),
        escape(o.status.value),
    ]


def _spread_link(i: OrderIntent) -> str:
    """A spread as a link to its stock's page, its legs in the hover text."""
    page = quote(underlying_of(i.instrument))
    return (
        f'<a class="sym" href="/symbol?s={page}" title="{escape(describe_legs(i))}">'
        f"{escape(describe_intent(i))}</a>"
    )


_SETTINGS = [
    ("/settings/doctor", "Doctor"),
    ("/settings/rules", "Standing rules"),
    ("/settings/automation", "Signal sources and jobs"),
    ("/settings/notify", "Notifications"),
    ("/settings/risk", "Risk limits"),
    ("/settings/usage", "Model usage"),
    ("/settings/mcp", "MCP servers"),
    ("/settings/library", "Playbooks, skills and packs"),
    ("/settings/connectors", "Connectors"),
]


def _back_field(back: str) -> str:
    return f'<input type="hidden" name="back" value="{escape(back)}">'


_REAL_MONEY = (
    '<label class="live"><input type="checkbox" name="real_money" value="1"> '
    "Real money: this is a live order</label>"
)


# the other boxes that, in remote mode, get a code box beside them (see `_remote_html`)
_LOOSEN_BOX = (
    '<label class="check live"><input type="checkbox" name="confirm" value="1" required> '
    "Yes, loosen these limits</label>"
)


_ADD_PLUGIN = '<input type="hidden" name="on" value="1">'  # Add to this desk: may run code
# New strategy: its template may put plugins on, whose code runs
_NEW_STRATEGY = '<input type="hidden" name="new_strategy" value="1">'
_GO_LIVE = '<input type="hidden" name="go_live" value="1">'
_TRUST_BOX = (
    '<label class="check"><input type="checkbox" name="confirm" value="1"> '
    "Let it run without asking</label>"
)


_TOOL_ASK = '<input type="hidden" name="tool" value="1">'


_RESUME_ASK = '<input type="hidden" name="resume" value="1">'


_LIVE_CANCEL = '<input type="hidden" name="live" value="1">'


_CODE_BOX = (
    '<label class="code">Code from your authenticator app <input name="code" '
    'inputmode="numeric" autocomplete="one-time-code" maxlength="6" size="7" '
    'placeholder="123456"></label>'
)


# positions the web UI adds and changes stops and targets for
_EXITS_ON = (AssetClass.EQUITY, AssetClass.CRYPTO)
