"""The results pages: journal, report, backtests, challenges."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html import escape
from typing import Any
from urllib.parse import quote

from ...backtest import STRATEGIES, BacktestError, journal_signals, symbols_from
from ...governance.calendar import MARKET_TZ
from ...governance.live import is_live_ref
from ...journal import JournalEvent, Results, Summary, review_summary, scoped, trade_results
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
    _tile,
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

    def _log(self, query: dict[str, str]) -> tuple[str, str]:
        """Results › Log: every event of this strategy, for audit, with filters. The agent's
        steps (model turns, tool runs) only when asked for."""
        journal = scoped(self.journal)
        ticket = query.get("ticket") or None
        if ticket:
            events = journal.events(ticket_id=ticket[:40])
            head = (
                f"<p>Everything for ticket {escape(ticket)}. "
                f'<a href="/trades/story?ticket={quote(ticket[:40])}">Its story</a> · '
                '<a href="/results/log">Everything</a></p>'
            )
            if not events:
                return "Log", head + _empty(f"Nothing recorded for ticket {ticket}.")
            return "Log", head + self._event_table(events)
        f = _JournalFilter.read(query, journal.kinds())
        # dates become id bounds (events are recorded in time order), so every page is a
        # walk down the primary key, or the symbol index, however long the journal is
        low, high = f.bounds(journal)
        newer, older = (_event_id(query.get(k, "")) for k in ("newer", "older"))
        args: dict[str, Any] = {
            "kind": f.kind,
            "symbol": f.symbol,
            "exclude_kinds": () if f.kind or f.everything else sorted(QUIET_KINDS),
        }
        if newer.isdigit():  # the page after an id, read upwards, shown newest first
            after = max(int(newer), low)
            events = journal.events(after=after, before=high, limit=JOURNAL_PAGE + 1, **args)
            more_newer = len(events) > JOURNAL_PAGE
            events = list(reversed(events[:JOURNAL_PAGE]))
            more_older = bool(events) and bool(
                journal.events(after=low, before=events[-1].id, limit=1, **args)
            )
        else:
            before = int(older) if older.isdigit() else None
            if high is not None:
                before = high if before is None else min(before, high)
            events = journal.events(
                after=low, before=before, newest_first=True, limit=JOURNAL_PAGE + 1, **args
            )
            more_older = len(events) > JOURNAL_PAGE
            events = events[:JOURNAL_PAGE]
            more_newer = (
                older.isdigit()
                and bool(events)
                and bool(journal.events(after=events[0].id, before=high, limit=1, **args))
            )
        parts = [f.form(), f'<p class="muted">{escape(f.describe())}</p>' if f.active else ""]
        if not events:
            parts.append(
                _empty(
                    "Nothing matches these filters."
                    if f.active
                    else "Nothing logged yet. Signals, orders, approvals, settings changes and "
                    "halts show up here as they happen."
                )
            )
            return "Log", "\n".join(parts)
        pager = f.pager(events[0].id if more_newer else None, events[-1].id if more_older else None)
        parts += [pager, self._event_table(events), pager]
        return "Log", "\n".join(p for p in parts if p)

    def _report(self, query: dict[str, str]) -> tuple[str, str]:
        """What's working: P&L, win rate, average win and loss in R and the curves, then by
        strategy, source, symbol and month. This strategy's trades, or every strategy's
        with ?all=1; ?source= or ?strategy= narrows to one, to dig in."""
        days = REPORT_DAYS.get(query.get("days", "30").strip().lower(), 30)
        since = datetime.now(UTC) - timedelta(days=days) if days > 0 else None
        every = query.get("all") == "1" or bool(query.get("strategy"))
        journal = self.journal if every else scoped(self.journal)
        results = trade_results(journal, since=since)
        only_source = query.get("source", "")[:80]
        only_strategy = query.get("strategy", "")[:40]
        if only_source or only_strategy:
            kept = tuple(
                t
                for t in results.trades
                if (not only_source or (t.source or "unknown") == only_source)
                and (not only_strategy or t.strategy == only_strategy)
            )
            results = Results(kept, results.open_lots, results.unmatched_sells)
        s = results.summary
        window = f"the last {days} days" if since else "all time"

        def link(**changes: str) -> str:
            values = {
                "days": str(days),
                "all": "1" if every and not only_strategy else "",
                "source": only_source,
                "strategy": only_strategy,
            }
            values.update(changes)
            return "/results?" + "&amp;".join(f"{k}={quote(v)}" for k, v in values.items() if v)

        choices = " · ".join(
            f'<strong class="chosen" aria-current="page">{name}</strong>'
            if n == days
            else f'<a href="{link(days=str(n))}">{name}</a>'
            for n, name in ((7, "7 days"), (30, "30 days"), (0, "all time"))
        )
        here = escape(self._strategy_title() or "This strategy")
        scope = (
            f'<a href="{link(all="", strategy="")}">{here}</a> · '
            '<strong class="chosen" aria-current="page">All strategies</strong>'
            if every and not only_strategy
            else f'<strong class="chosen" aria-current="page">{here}</strong> · '
            f'<a href="{link(all="1", strategy="")}">All strategies</a>'
        )
        parts = [
            f'<p class="windows">Results for {window}. {choices}'
            f'<span class="sep" aria-hidden="true"></span>{scope}</p>'
        ]
        narrowed = [
            f"source {escape(only_source)}" if only_source else "",
            f"strategy {escape(only_strategy)}" if only_strategy else "",
        ]
        if any(narrowed):
            what = " and ".join(n for n in narrowed if n)
            parts.append(
                f'<p class="flash">Only trades from {what}. '
                f'<a href="{link(source="", strategy="", all="1" if every else "")}">'
                "Show every trade</a></p>"
            )
        reviewed = review_summary(journal, results, since=since).describe().capitalize()
        if reviewed:
            parts.append(f'<p class="muted reviewed">{escape(reviewed)}.</p>')
        if not s.trades:
            parts.append(
                _empty(
                    f"No closed trades yet in {window}. A trade counts here once it is closed; "
                    "open ones are on Trades."
                )
            )
            return "Results", "\n".join(parts)
        parts.append(_result_tiles(results))
        parts.append(self._result_charts(results, since))
        parts.append("<h2>Daily P&amp;L</h2>")
        parts.append(_calendars(results, since))
        groups: list[tuple[str, str, dict[Any, Summary], str]] = []
        strategies = results.by_strategy()
        if every and not only_strategy:
            groups.append(("By strategy", "Strategy", strategies, "strategy"))
        if not only_source:
            groups.append(("By source", "Source", results.by_source(), "source"))
        groups.append(("By symbol", "Symbol", results.by_symbol(), ""))
        months = results.by_month(MARKET_TZ)
        if len(months) > 1:
            groups.append(("By month", "Month", months, ""))
        for title, column, found, key in groups:
            parts.append(f"<h2>{title}</h2>")
            parts.append(_group_table(column, found, key, link))
        for title, column, found in (
            ("By playbook", "Playbook", results.by_playbook()),
            ("By team", "Team", results.by_team()),
        ):
            if len(found) > 1 and any(found):  # only when trades differ in it
                parts.append(f"<h2>{title}</h2>")
                parts.append(_group_table(column, found, "", link))
        parts.append(
            '<p class="muted">Each trade, with its story, is on <a href="/trades">Trades</a>. '
            'Everything that happened is in the <a href="/results/log">Log</a>.</p>'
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
        back = "/results/challenges"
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
        chosen = query.get("rule") or last.get("strategy") or "breakout"  # a scan's Test
        options = "".join(
            f'<option value="{n}"{" selected" * (n == chosen)}>{n}</option>'
            for n in [*STRATEGIES, "signals"]
        )
        book = query.get("playbook") or last.get("playbook") or ""  # a strategy's Test it
        playbooks = '<option value="">none</option>' + "".join(
            f'<option value="{escape(p)}"{" selected" * (p == book)}>{escape(p)}</option>'
            for p in self.playbooks
        )
        symbols = symbol if SYMBOL.match(symbol) else " ".join(last.get("symbols") or [])
        if query.get("symbols"):
            symbols = " ".join(w for w in query["symbols"].upper().split() if SYMBOL.match(w))
        settings = query.get("settings", "")[:300]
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
  <label>Settings <input name="settings" placeholder="fast=10 slow=30" maxlength="300"
    value="{escape(settings)}"></label>
  <label>Signal source <input name="source" placeholder="telegram or a group"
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


def _avg_r(trades: list[Any]) -> Decimal | None:
    rs = [t.r_multiple for t in trades if t.r_multiple is not None]
    return sum(rs, Decimal(0)) / len(rs) if rs else None


def _result_tiles(results: Results) -> str:
    """P&L, win rate, and the average win and loss: in R where the trades had a stop, else
    in dollars."""
    s = results.summary
    wins = [t for t in results.trades if t.pnl > 0]
    losses = [t for t in results.trades if t.pnl < 0]

    def average(group: list[Any], dollars: Decimal | None) -> tuple[str, str]:
        r = _avg_r(group)
        money = _signed(dollars) if dollars is not None else "-"
        return (f"{r:+.2f}R", money) if r is not None else (money, "")

    win_value, win_sub = average(wins, s.average_win)
    loss_value, loss_sub = average(losses, s.average_loss)
    rate = f"{s.win_rate:.0f}%" if s.win_rate is not None else "-"
    tone = "good" if s.pnl >= 0 else "bad"
    pf = f"profit factor {s.profit_factor:.2f}" if s.profit_factor is not None else ""
    trades = f"{s.trades} trade{'s' * (s.trades != 1)}"
    return (
        '<div class="tiles">'
        + _tile("P&amp;L", f'<span class="{tone}">{_signed(s.pnl)}</span>', trades)
        + _tile("Win rate", rate, f"{s.wins} won, {s.losses} lost")
        + _tile("Average win", win_value, escape(win_sub))
        + _tile("Average loss", loss_value, escape(loss_sub or pf))
        + "</div>"
    )


def _group_table(column: str, found: dict[Any, Summary], key: str, link: Any) -> str:
    """One row per strategy, source, symbol, month..., best P&L first. With `key`, a row's
    name opens Results narrowed to it."""
    rows = []
    for name, g in sorted(found.items(), key=lambda kv: (-kv[1].pnl, str(kv[0] or ""))):
        if column == "Symbol":
            label = _symbol_link(name)
        elif key:
            label = f'<a href="{link(**{key: str(name)})}">{escape(str(name))}</a>'
        else:
            label = escape(str(name or "(none)"))
        rows.append(
            [
                label,
                str(g.trades),
                f"{g.win_rate:.0f}%" if g.win_rate is not None else "-",
                _signed(g.pnl, colored=True),
                f"{g.average_r:+.2f}R" if g.average_r is not None else "-",
            ]
        )
    return _table([column, "Trades", "Win rate", "P&L", "Average R"], rows, num=(1, 2, 3, 4))
