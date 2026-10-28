"""The results pages: journal, report, backtests, challenges."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html import escape
from typing import Any

from ...backtest import STRATEGIES, BacktestError, journal_signals, symbols_from
from ...governance.live import is_live_ref
from ...journal import JournalEvent, Results, review_summary, trade_results
from ...journal.challenges import challenges, score, start_challenge
from ..charts import responsive_chart
from .base import AppBase
from .common import (
    JOURNAL_PAGE,
    QUIET_KINDS,
    REPORT_DAYS,
    SYMBOL,
    BacktestRequest,
    Response,
    _back,
    _JournalFilter,
    _price,
    _signed,
    _when,
)
from .parts import (
    _CHALLENGE_WORDS,
    _backtest_result,
    _calendars,
    _challenge_card,
    _day_label,
    _empty,
    _event_id,
    _form_day,
    _pct_cell,
    _short_day,
    _short_list,
    _symbol_link,
    _table,
)


class ResultPages(AppBase):
    """Results: the journal, the report, backtests and challenges."""

    def _run_backtest(self, form: dict[str, str]) -> Response:
        if self.backtest is None or self.backtests is None:
            return _back("/backtest", "Backtests are off in this UI.")
        strategy = form.get("strategy", "")
        try:
            if strategy not in STRATEGIES and strategy != "signals":
                raise BacktestError("Pick a strategy.")
            symbols = symbols_from(form.get("symbols", ""))
            today = datetime.now(UTC).date()
            start = _form_day(form.get("start"), today - timedelta(days=3 * 365))
            end = min(_form_day(form.get("end"), today), today)
            equity = _price(form.get("equity")) or Decimal(100000)
            playbook = form.get("playbook") or None
            if playbook is not None and playbook not in self.playbooks:
                raise BacktestError("That playbook isn't installed.")
            signals = None
            if strategy == "signals":
                signals = journal_signals(self.journal, form.get("source", "")[:100] or None)
            elif not symbols:
                raise BacktestError("Name at least one symbol, such as AAPL.")
            run_id = self.backtest(
                BacktestRequest(
                    strategy,
                    symbols,
                    start,
                    end,
                    equity,
                    form.get("settings", "")[:300],
                    playbook,
                    signals,
                )
            )
        except ValueError as exc:  # BacktestError and StrategyError included
            return _back("/backtest", str(exc))
        except Exception as exc:
            return _back("/backtest", f"The backtest failed: {type(exc).__name__}: {exc}")
        return _back(f"/backtest?run={run_id}", "")

    def _journal(self, query: dict[str, str]) -> tuple[str, str]:
        ticket = query.get("ticket") or None
        if ticket:
            events = self.journal.events(ticket_id=ticket[:40])
            head = (
                f'<p>Everything for ticket {escape(ticket)}. <a href="/journal">All events</a></p>'
            )
            if not events:
                return "Journal", head + _empty(f"Nothing recorded for ticket {ticket}.")
            return "Journal", head + self._event_table(events)
        f = _JournalFilter.read(query, self.journal.kinds())
        # dates become id bounds (events are recorded in time order), so every page is a
        # walk down the primary key, or the symbol index, however long the journal is
        low, high = f.bounds(self.journal)
        newer, older = (_event_id(query.get(k, "")) for k in ("newer", "older"))
        args: dict[str, Any] = {
            "kind": f.kind,
            "symbol": f.symbol,
            "exclude_kinds": () if f.kind or f.everything else sorted(QUIET_KINDS),
        }
        if newer.isdigit():  # the page after an id, read upwards, shown newest first
            after = max(int(newer), low)
            events = self.journal.events(after=after, before=high, limit=JOURNAL_PAGE + 1, **args)
            more_newer = len(events) > JOURNAL_PAGE
            events = list(reversed(events[:JOURNAL_PAGE]))
            more_older = bool(events) and bool(
                self.journal.events(after=low, before=events[-1].id, limit=1, **args)
            )
        else:
            before = int(older) if older.isdigit() else None
            if high is not None:
                before = high if before is None else min(before, high)
            events = self.journal.events(
                after=low, before=before, newest_first=True, limit=JOURNAL_PAGE + 1, **args
            )
            more_older = len(events) > JOURNAL_PAGE
            events = events[:JOURNAL_PAGE]
            more_newer = (
                older.isdigit()
                and bool(events)
                and bool(self.journal.events(after=events[0].id, before=high, limit=1, **args))
            )
        parts = [f.form(), f'<p class="muted">{escape(f.describe())}</p>' if f.active else ""]
        if not events:
            parts.append(
                _empty(
                    "Nothing matches these filters."
                    if f.active
                    else "Nothing in the journal yet. Orders, signals, approvals and halts show "
                    "up here as they happen."
                )
            )
            return "Journal", "\n".join(parts)
        pager = f.pager(events[0].id if more_newer else None, events[-1].id if more_older else None)
        parts += [pager, self._event_table(events), pager]
        return "Journal", "\n".join(p for p in parts if p)

    def _report(self, query: dict[str, str]) -> tuple[str, str]:
        days = REPORT_DAYS.get(query.get("days", "30").strip().lower(), 30)
        since = datetime.now(UTC) - timedelta(days=days) if days > 0 else None
        results = trade_results(self.journal, since=since)
        s = results.summary
        rate = f"{s.win_rate:.0f}%" if s.win_rate is not None else "-"
        pf = f"{s.profit_factor:.2f}" if s.profit_factor is not None else "-"
        avg_r = f"{s.average_r:+.2f}R" if s.average_r is not None else "-"
        window = f"the last {days} days" if since else "all time"
        choices = " · ".join(
            f'<strong class="chosen" aria-current="page">{name}</strong>'
            if n == days
            else f'<a href="/report?days={n}">{name}</a>'
            for n, name in ((7, "7 days"), (30, "30 days"), (0, "all time"))
        )
        parts = [
            f'<p class="windows">Results for {window}. {choices}'
            ' · <a href="/report/challenges">Challenges</a></p>'
        ]
        reviewed = review_summary(self.journal, results, since=since).describe().capitalize()
        if reviewed:
            parts.append(f'<p class="muted reviewed">{escape(reviewed)}.</p>')
        if not s.trades:
            parts.append(
                _empty(
                    f"No closed trades yet in {window}. A trade counts here once its position "
                    "is closed."
                )
            )
            return "Results", "\n".join(parts)
        parts.append(
            _table(
                ["Trades", "Won", "Win rate", "P&L", "Profit factor", "Average R"],
                [[str(s.trades), str(s.wins), rate, _signed(s.pnl), pf, avg_r]],
            )
        )
        parts.append(self._result_charts(results, since))
        parts.append("<h2>Daily P&amp;L</h2>")
        parts.append(_calendars(results, since))
        symbols = results.by_symbol()
        parts.append("<h2>By symbol</h2>")
        parts.append(
            _table(
                ["Symbol", "Trades", "Won", "Win rate", "P&L", "Average R"],
                [
                    [
                        _symbol_link(name),
                        str(g.trades),
                        str(g.wins),
                        f"{g.win_rate:.0f}%" if g.win_rate is not None else "-",
                        _signed(g.pnl),
                        f"{g.average_r:+.2f}R" if g.average_r is not None else "-",
                    ]
                    for name, g in sorted(symbols.items(), key=lambda kv: (-kv[1].pnl, kv[0]))
                ],
                num=(1, 2, 3, 4, 5),
            )
        )
        groups = results.by_playbook()
        if groups:
            parts.append("<h2>By playbook</h2>")
            parts.append(
                _table(
                    ["Playbook", "Trades", "Win rate", "P&L"],
                    [
                        [
                            escape(name or "(none)"),
                            str(g.trades),
                            f"{g.win_rate:.0f}%" if g.win_rate is not None else "-",
                            _signed(g.pnl),
                        ]
                        for name, g in sorted(groups.items(), key=lambda kv: kv[0] or "")
                    ],
                )
            )
        desks = results.by_desk()
        if any(name is not None for name in desks):
            parts.append("<h2>By desk</h2>")
            parts.append(
                _table(
                    ["Desk", "Trades", "Win rate", "P&L"],
                    [
                        [
                            escape(name or "(none)"),
                            str(g.trades),
                            f"{g.win_rate:.0f}%" if g.win_rate is not None else "-",
                            _signed(g.pnl),
                        ]
                        for name, g in sorted(desks.items(), key=lambda kv: kv[0] or "")
                    ],
                )
            )
        if results.trades:
            parts.append("<h2>Recent trades</h2>")
            parts.append(
                _table(
                    ["Closed", "Symbol", "Shares", "Entry", "Exit", "P&L", "R", "Exit by"],
                    [
                        [
                            _when(t.closed_at),
                            escape(t.symbol),
                            f"{t.quantity.normalize():f}",
                            str(t.entry_price),
                            str(t.exit_price),
                            _signed(t.pnl),
                            f"{t.r_multiple:+.2f}" if t.r_multiple is not None else "",
                            escape(t.exit),
                        ]
                        for t in reversed(results.trades[-30:])
                    ],
                )
            )
        return "Results", "\n".join(parts)

    def _challenges(self, query: dict[str, str]) -> tuple[str, str]:
        now = datetime.now(UTC)
        every = challenges(self.journal)
        running = [c for c in every if not c.over(now)]
        snap = self.snapshot() if running else None
        equity = {snap.account.account_ref: snap.account.equity} if snap and snap.account else {}
        parts = [
            '<p class="muted">Practise on paper: set a goal and the rules to reach it by. '
            "Breaking a rule or falling past the drawdown limit fails the challenge at once; "
            "reaching the goal by the end passes it. Only trades opened during it count.</p>"
        ]
        for c in running:
            parts.append(_challenge_card(score(self.journal, c, now, equity.get(c.account_ref))))
        if not running:
            parts.append(self._challenge_form())
        past = [c for c in reversed(every) if c.over(now)]
        if past:
            parts.append("<h2>Past challenges</h2>")
            several = len({c.account_ref for c in every}) > 1
            rows = []
            for c in past:
                s = score(self.journal, c, now)
                result = (
                    f"{_CHALLENGE_WORDS[s.state]}, {s.return_pct:+.2f}% of "
                    f"+{c.goal_pct.normalize():f}%"
                )
                if s.why:
                    result += f'<br><span class="muted">{escape(s.why)}</span>'
                name = escape(c.name)
                if several:
                    name += f'<br><span class="muted">{escape(c.account_ref)}</span>'
                rows.append(
                    [
                        name,
                        f'<span class="nowrap">{_short_day(c.started_at)} to '
                        f"{_short_day(c.end)}</span>",
                        result,
                        f"{s.max_drawdown_pct:.2f}%",
                        str(s.trades.trades),
                    ]
                )
            parts.append(
                _table(["Name", "When", "Result", "Max drawdown", "Trades"], rows, num=(3, 4))
            )
        return "Challenges", "\n".join(parts)

    def _challenge_form(self) -> str:
        mode = self.broker_mode() if self.broker_mode is not None else None
        if mode != "paper":
            why = "a live account" if mode == "live" else "no broker"
            return (
                f'<div class="empty">Challenges run on a paper account, and this desk has {why}. '
                "Start the UI with a paper broker, such as <code>--broker alpaca:paper</code>, "
                "to start one.</div>"
            )
        playbooks = '<option value="">any</option>' + "".join(
            f'<option value="{escape(p)}">{escape(p)}</option>' for p in self.playbooks
        )
        return f"""<h2>Start a challenge</h2>
<form method="post" action="/challenges/start" class="grid">
  <label>Name <input name="name" placeholder="october-swing" maxlength="40" required></label>
  <label>Goal, % gain <input name="goal" inputmode="decimal" value="5"></label>
  <label>Days <input name="days" inputmode="numeric" value="30"></label>
  <label>Max drawdown, % <input name="max_drawdown" inputmode="decimal" value="5"></label>
  <label>Max risk per trade, % <input name="max_risk" inputmode="decimal" value="2"></label>
  <label>Playbook <select name="playbook">{playbooks}</select></label>
  <label class="check"><input type="checkbox" name="stop" value="1" checked> Every buy needs a
    stop-loss</label>
  <button class="primary">Start challenge</button>
</form>
<p class="muted">Leave a limit at 0 to drop that rule. It starts from the paper account's
equity now.</p>"""

    def _start_challenge(self, form: dict[str, str]) -> Response:
        back = "/report/challenges"
        if (self.broker_mode() if self.broker_mode is not None else None) != "paper":
            return _back(back, "Challenges run on a paper account only.")
        snap = self.snapshot()
        if snap.account is None or is_live_ref(snap.account.account_ref):
            return _back(back, f"Can't read the paper account: {snap.error or 'no account'}.")
        playbook = form.get("playbook", "").strip() or None
        if playbook is not None and playbook not in self.playbooks:
            return _back(back, "No such playbook.")
        numbers = "Check the numbers: whole days, percentages 0 to 100."
        try:
            days = int(form.get("days", "").strip())
        except ValueError:
            return _back(back, numbers)
        try:
            goal, drawdown, risk = (
                Decimal(form.get(k, "").strip().rstrip("%") or "0")
                for k in ("goal", "max_drawdown", "max_risk")
            )
            c = start_challenge(
                self.journal,
                name=form.get("name", "")[:60],
                account_ref=snap.account.account_ref,
                starting_equity=snap.account.equity,
                days=days,
                goal_pct=goal,
                max_drawdown_pct=drawdown or None,
                max_risk_pct=risk or None,
                require_stop=form.get("stop") == "1",
                playbook=playbook,
                now=datetime.now(UTC),
            )
        except (ValueError, ArithmeticError) as exc:
            text = str(exc) if isinstance(exc, ValueError) and str(exc)[:1].islower() else ""
            return _back(
                back,
                text.capitalize() + "." if text else numbers,
            )
        return _back(back, f"Started {c.name} from ${c.starting_equity:,.2f}.")

    def _result_charts(self, results: Results, since: datetime | None) -> str:
        """Equity from the journal's daily snapshots, per account, and the realized P&L
        of the closed trades added up, both over the window."""
        cards = []
        snaps = self.journal.events(kind="equity_snapshot", since=since)
        accounts: dict[str, list[JournalEvent]] = {}
        for e in snaps:
            accounts.setdefault(e.account_ref or "", []).append(e)
        for ref, events in sorted(accounts.items(), key=lambda kv: -len(kv[1]))[:2]:
            dates = [e.ts for e in events]
            values = [Decimal(str(e.payload["equity"])) for e in events]
            chart = responsive_chart(
                dates,
                values,
                unit="$",
                name=f"equity of {ref}",
                labels=[_day_label(d) for d in dates],
                empty="Not enough equity snapshots yet for a curve.",
            )
            cards.append(
                f'<div class="card chartbox"><div class="charthead">Equity · {escape(ref)}'
                f'<span class="muted">one snapshot a day the account traded</span></div>'
                f"{chart}</div>"
            )
        trades = sorted(results.trades, key=lambda t: t.closed_at)
        if trades:
            start = since or min(t.opened_at for t in trades)
            dates = [min(start, trades[0].closed_at)] + [t.closed_at for t in trades]
            running, values = Decimal(0), [Decimal(0)]
            for t in trades:
                running += t.pnl
                values.append(running)
            chart = responsive_chart(
                dates,
                values,
                [("break-even", Decimal(0))],
                unit="$",
                name="realized P&L, added up",
                labels=["start"] + [f"{_day_label(t.closed_at)} · {t.symbol}" for t in trades],
                empty="",
            )
            cards.append(
                '<div class="card chartbox"><div class="charthead">Realized P&amp;L'
                '<span class="muted">closed trades, added up</span></div>'
                f"{chart}</div>"
            )
        if not accounts:
            cards.append(
                '<p class="muted">No equity snapshots in this window yet: the order gate '
                "records the account's equity the first time it checks an order each day.</p>"
            )
        return '<div class="charts">' + "".join(cards) + "</div>"

    def _backtest(self, query: dict[str, str]) -> tuple[str, str]:
        if self.backtest is None or self.backtests is None:
            return "Backtest", _empty("Backtests are off in this UI.")
        parts = []
        run = self.backtests.load(query.get("run", "")) if query.get("run") else None
        if run is not None:
            parts.append(_backtest_result(run.data))
        symbol = query.get("s", "").strip().upper()
        last = run.data if run is not None else {}
        chosen = last.get("strategy") or "breakout"
        options = "".join(
            f'<option value="{n}"{" selected" * (n == chosen)}>{n}</option>'
            for n in [*STRATEGIES, "signals"]
        )
        playbooks = '<option value="">none</option>' + "".join(
            f'<option value="{escape(p)}">{escape(p)}</option>' for p in self.playbooks
        )
        symbols = symbol if SYMBOL.match(symbol) else " ".join(last.get("symbols") or [])
        today = datetime.now(UTC).date()
        start = last.get("start") or (today - timedelta(days=3 * 365)).isoformat()
        help_rows = "".join(
            f"<li><strong>{n}</strong>: {escape(cls.summary)} Settings: "
            + ", ".join(f"<code>{k}={d:g}</code> {escape(h)}" for k, (d, h) in cls.params.items())
            + "</li>"
            for n, cls in STRATEGIES.items()
        )
        parts.append(
            f"""<h2>{"Run another" if run else "Test a strategy on history"}</h2>
<p>Sized by your risk limits (and the playbook's, if you pick one), filled at the next day's
open with 5 bps slippage. History, not a forecast.</p>
<form method="post" action="/backtest/run" class="grid">
  <label>Strategy <select name="strategy">{options}</select></label>
  <label>Symbols <input name="symbols" value="{escape(symbols)}" placeholder="AAPL MSFT NVDA"
    maxlength="300"></label>
  <label>From <input name="start" type="date" value="{escape(start)}"></label>
  <label>To <input name="end" type="date" value="{today.isoformat()}"></label>
  <label>Starting equity <input name="equity" inputmode="decimal" value="100000"></label>
  <label>Playbook <select name="playbook">{playbooks}</select></label>
  <label>Settings <input name="settings" placeholder="fast=10 slow=30" maxlength="300"></label>
  <label>Signal source <input name="source" placeholder="for signals: telegram, a group"
    maxlength="100"></label>
  <button class="primary">Run backtest</button>
</form>
<details class="help"><summary>What the strategies do</summary><ul>{help_rows}
<li><strong>signals</strong>: replays the buy and sell calls in your journal (TradingView,
Telegram, Discord or typed in), filtered by source. Symbols may be left blank. Settings:
<code>entry_days=3</code> days a call's entry price may take to fill, <code>max_days=0</code>
sell after this many days.</li></ul></details>"""
        )
        saved = self.backtests.list()[:20]
        if saved:
            parts.append("<h2>Saved runs</h2>")
            parts.append(
                _table(
                    ["Run", "Strategy", "Symbols", "Period", "Return", "Max DD", "Trades"],
                    [
                        [
                            f'<a href="/backtest?run={r.run_id}">{_when(r.saved)}</a>',
                            escape(r.data.get("strategy", "")),
                            escape(_short_list(r.data.get("symbols") or [])),
                            escape(f"{r.data.get('start')} to {r.data.get('end')}"),
                            _pct_cell(r.data.get("return_pct")),
                            _pct_cell(r.data.get("max_drawdown_pct")),
                            str(r.data.get("trade_count", "")),
                        ]
                        for r in saved
                    ],
                    num=(4, 5, 6),
                )
            )
        return "Backtest", "\n".join(parts)
