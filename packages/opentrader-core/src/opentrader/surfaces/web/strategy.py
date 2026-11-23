"""The strategy page ("How does this strategy work?") and New strategy.

The strategy page is the one the switcher opens for the strategy this UI shows: its ready
checklist, where every open item is a button to the page that does it; its rules as a form;
its account, sources, schedule and add-ons; Test on the past; real money; Duplicate and
Archive. New strategy starts another from a template (a starter kit), a copy of one you
have, or empty, always on paper money. Neither page ever changes the guardrails or keys.
"""

from __future__ import annotations

from html import escape
from urllib.parse import quote, urlencode

from ...core.paths import MAIN, strategy_names
from ...governance.live import is_live_ref
from ...kits import Item, Kit
from ...playbooks.rules import RULE_FIELDS, rule_values
from ..chat import missing_key
from ..strategy_ui import RealMoney, StrategyInfo
from .base import AppBase
from .common import Response, _back, _count
from .frame import StrategyCard
from .parts import _GO_LIVE, _NEW_STRATEGY

# What an open checklist item's button says and where it goes, by the item's key (or its
# prefix, before the colon).
_DO = {
    "model": ("Pick a model", "/start"),
    "plugin": ("Add it", "/marketplace/plugin?id={}"),
    "keys": ("Connect", "/settings/connectors"),
    "broker": ("Use its account", "/start"),
    "playbook": ("Find it", "/marketplace"),
    "options": ("Turn on options", "/settings/risk"),
    "signals": ("Pick who reads them", "/settings/automation"),
    "source": ("Add a source", "/settings/automation"),
    "notify": ("Send alerts", "/settings/notify"),
    "automation": ("Add it", "/marketplace"),
    "account": ("Connect", "/settings/connectors"),
    "ideas": ("Add a source", "/settings/automation"),
}


def _button(item: Item) -> str:
    kind, _, rest = item.key.partition(":")
    label, href = _DO.get(item.key) or _DO.get(kind) or ("Open", "/start")
    href = href.format(quote(rest)) if "{}" in href else href
    return f'<a class="btn" href="{escape(href)}">{escape(label)}</a>'


class StrategyPages(AppBase):
    """/strategy, /strategy/new and what they post."""

    def _here(self) -> str:
        return self.strategies.current() if self.strategies is not None else MAIN

    def _strategy_page(self, query: dict[str, str]) -> tuple[str, str]:
        panel = self.strategy_pages
        name = self._here()
        title = StrategyCard(name, "").title
        if panel is None:
            return title, '<div class="empty">Strategy pages are off in this UI.</div>'
        try:
            info = panel.info(name)
        except ValueError as exc:
            return title, f'<p class="bad">{escape(str(exc))}</p>'
        live = is_live_ref(info.account)
        pill = '<span class="pill live">LIVE</span>' if live else '<span class="pill">PAPER</span>'
        kit = self._kit_of(info)
        summary = f'<span class="muted">{escape(kit.summary)}</span>' if kit is not None else ""
        parts = [f'<div class="strat-head">{pill}{summary}</div>']
        parts += [f'<p class="bad">{escape(p)}</p>' for p in info.problems]
        parts.append(self._ready(info, kit))
        parts.append('<div class="strat-grid">')
        parts.append(self._rules_card(info))
        parts.append(self._filter_card(info))
        parts.append(self._scans_card(info))
        parts.append(self._news_card(info))
        parts.append(self._where_card(info))
        parts.append(self._test_card(info))
        parts.append("</div>")
        parts.append(self._money_card(info, query))
        return title, "\n".join(parts)

    def _kit_of(self, info: StrategyInfo) -> Kit | None:
        if not info.kit or self.strategy_pages is None:
            return None
        try:
            return next((k for k in self.strategy_pages.templates() if k.name == info.kit), None)
        except Exception:  # noqa: BLE001 - the page works without it
            return None

    def _ready(self, info: StrategyInfo, kit: Kit | None) -> str:
        """The ready checklist: the template's, else what every strategy needs."""
        try:
            panel = self.strategy_pages
            items = list(panel.checklist(kit)) if kit is not None and panel else []
        except Exception:  # noqa: BLE001 - the generic list instead
            items = []
        if not items:
            items = self._generic_items(info)
        needed = [i for i in items if not i.optional]
        done = sum(1 for i in needed if i.done)
        pct = int(100 * done / len(needed)) if needed else 100
        rows = []
        for i in items:
            if i.done:
                continue
            extra = ' <span class="muted">(optional)</span>' if i.optional else ""
            rows.append(f"<li><span>{escape(i.title)}{extra}</span>{_button(i)}</li>")
        body = (
            f'<ul class="todo">{"".join(rows)}</ul>'
            if rows
            else '<p class="good">Ready. Ideas that come in wait for you in Signals.</p>'
        )
        return (
            f'<section class="card ready" aria-labelledby="ready-h"><div class="ready-head">'
            f'<h2 id="ready-h">Ready: {done} of {len(needed)}</h2>'
            f'<span class="meter" role="progressbar" aria-valuemin="0" aria-valuemax="100" '
            f'aria-valuenow="{pct}" aria-label="ready"><span style="width:{pct}%"></span></span>'
            f"</div>{body}</section>"
        )

    def _generic_items(self, info: StrategyInfo) -> list[Item]:
        snap = self.snapshot()
        model_ok = True
        if self.chat is not None:
            state = self.chat.state()
            model_ok = not missing_key(state.uses or state.model)
        return [
            Item("account", f"Trade on {info.account}", snap.account is not None),
            Item("model", "Pick a model", model_ok),
            Item(
                "ideas",
                "Something to bring ideas: a source or a schedule",
                bool(info.sources or info.jobs or info.scans or info.news),
            ),
            Item("notify", "Get alerts somewhere", info.notify > 0, optional=True),
        ]

    def _rules_card(self, info: StrategyInfo) -> str:
        panel = self.strategy_pages
        assert panel is not None
        head = '<h2 id="rules-h">Rules: how the agent decides</h2>'
        if not info.playbook:
            return (
                f'<section class="card rules" aria-labelledby="rules-h">{head}<p>No playbook: '
                "the agent follows your guardrails alone. Start a strategy from a template on "
                '<a href="/strategy/new">New strategy</a> to get one.</p></section>'
            )
        book = panel.playbook(info.playbook)
        if book is None:
            return (
                f'<section class="card rules" aria-labelledby="rules-h">{head}<p class="bad">'
                f"The {escape(info.playbook)} playbook isn't installed or is off. "
                '<a href="/marketplace">Find it in the Marketplace</a>.</p></section>'
            )
        values = rule_values(book)
        fields = []
        for f in RULE_FIELDS:
            if f.kind == "switch":
                checked = " checked" if values[f.key] else ""
                fields.append(
                    f'<label class="check"><input type="checkbox" name="{f.key}" value="1"'
                    f"{checked}> {escape(f.label)}</label>"
                )
            else:
                fields.append(
                    f'<label>{escape(f.label)}<input name="{f.key}" '
                    f'value="{escape(values[f.key])}" inputmode="decimal" maxlength="12" '
                    'placeholder="your guardrails"></label>'
                )
        users = [
            StrategyCard(n, "").title
            for n in self._names()
            if n != info.name and self._playbook_of(n) == info.playbook
        ]
        shared = (
            f'<p class="muted">Also used by {escape(", ".join(users))}: a change applies there '
            "too.</p>"
            if users
            else ""
        )
        save = (
            '<button class="primary">Save rules</button>'
            if panel.save_rules is not None
            else '<span class="muted">Rules are read-only in this UI.</span>'
        )
        return f"""<section class="card rules" aria-labelledby="rules-h">
<div class="card-head">{head}<a href="/strategy/rules">View as text</a></div>
<form method="post" action="/strategy/rules" class="rules-form">
<input type="hidden" name="playbook" value="{escape(book.name)}">
<label>What these rules are for<input name="description" value="{escape(book.description)}"
  maxlength="300" required></label>
{"".join(fields)}
<details><summary>How the agent trades</summary><textarea name="persona" rows="12"
  aria-label="How the agent trades">{escape(book.persona)}</textarea></details>
<p class="muted">Rules can only be stricter than your <a href="/settings/risk">guardrails</a>;
a blank limit leaves it to them.</p>{shared}
{save}</form></section>"""

    def _names(self) -> list[str]:
        try:
            return strategy_names()
        except OSError:
            return [self._here()]

    def _playbook_of(self, name: str) -> str:
        assert self.strategy_pages is not None
        try:
            return self.strategy_pages.info(name).playbook
        except ValueError:
            return ""

    def _filter_card(self, info: StrategyInfo) -> str:
        """Your criteria for which ideas reach the agent: the strategy's [filter], as a form
        when this UI can save it."""
        panel = self.strategy_pages
        criteria = info.criteria
        head = '<h2 id="filter-h">Ideas it looks at</h2>'
        said = criteria.describe() if criteria is not None else []
        summary = (
            f'<p class="muted">{escape("; ".join(said)[:1].upper() + "; ".join(said)[1:])}. '
            "Ideas it leaves out show as Skipped in Signals, and never reach the agent.</p>"
            if said
            else '<p class="muted">Every idea your sources send reaches the agent. Narrow it '
            "down here: what's left out shows as Skipped in Signals and costs nothing.</p>"
        )
        extra = "".join(
            f'<p class="muted small">{escape(line)}</p>' for line in info.source_filters
        )
        if panel is None or panel.save_filter is None or criteria is None:
            return (
                f'<section class="card filter" aria-labelledby="filter-h">{head}{summary}'
                f"{extra}</section>"
            )
        sides = criteria.sides
        buy = " checked" if not sides or any(s.value == "buy" for s in sides) else ""
        sell = " checked" if not sides or any(s.value == "sell" for s in sides) else ""

        def field(key: str, label: str, value: str, hint: str = "") -> str:
            return (
                f'<label>{escape(label)}<input name="{key}" value="{escape(value)}" '
                f'maxlength="400" placeholder="{escape(hint)}" autocomplete="off"></label>'
            )

        def price(value: object) -> str:
            return "" if value is None else f"{value}"

        body = "".join(
            [
                field("symbols", "Only these symbols", ", ".join(sorted(criteria.symbols)), "any"),
                field(
                    "skip_symbols", "Never these symbols", ", ".join(sorted(criteria.skip_symbols))
                ),
                '<fieldset class="sides"><legend>Take</legend>'
                f'<label class="check"><input type="checkbox" name="side_buy" value="1"{buy}> '
                "Buys</label>"
                f'<label class="check"><input type="checkbox" name="side_sell" value="1"{sell}>'
                " Sells</label></fieldset>",
                field("keywords", "Must mention one of", ", ".join(criteria.keywords), "breakout"),
                field("skip_keywords", "Skip if it mentions", ", ".join(criteria.skip_keywords)),
                '<div class="pair">',
                field("min_price", "Lowest price ($)", price(criteria.min_price)),
                field("max_price", "Highest price ($)", price(criteria.max_price)),
                "</div>",
            ]
        )
        return (
            f'<section class="card filter" aria-labelledby="filter-h">{head}{summary}{extra}'
            '<form method="post" action="/strategy/filter" class="rules-form">'
            f'{body}<p class="muted small">Commas between words. A filter only narrows what '
            "the agent sees: your guardrails still check every order.</p>"
            "<div><button>Save filter</button></div></form></section>"
        )

    def _scans_card(self, info: StrategyInfo) -> str:
        """Its [[scans]]: a backtest rule run on symbols after each close, each hit an idea."""
        panel = self.strategy_pages
        head = '<h2 id="scans-h">Scans: rules run on your symbols</h2>'
        rows = []
        for scan in info.scans:
            test = "/backtest?" + urlencode(
                {
                    "rule": scan.rule,
                    "symbols": " ".join(scan.symbols),
                    "settings": " ".join(f"{k}={v:g}" for k, v in scan.settings),
                }
            )
            remove = ""
            if panel is not None and panel.remove_scan is not None:
                remove = (
                    '<form method="post" action="/strategy/scan/remove" class="inline">'
                    f'<input type="hidden" name="name" value="{escape(scan.name)}">'
                    f'<button aria-label="Take out the {escape(scan.name)} scan">Take out'
                    "</button></form>"
                )
            rows.append(
                f"<li><span><strong>{escape(scan.name)}</strong>: {escape(scan.describe())}"
                f'</span><span class="acts"><a href="{escape(test)}">Test on the past</a>'
                f"{remove}</span></li>"
            )
        listed = (
            f'<ul class="todo">{"".join(rows)}</ul>'
            if rows
            else '<p class="muted">None yet. A scan runs a backtest rule on your symbols after '
            "each close; when the rule would buy, that's an idea for the agent.</p>"
        )
        if panel is None or panel.add_scan is None:
            return f'<section class="card scans" aria-labelledby="scans-h">{head}{listed}</section>'
        options = "".join(
            f'<option value="{escape(n)}">{escape(n)}: {escape(about)}</option>'
            for n, about in info.rules
        )
        lists = "".join(f'<option value="{escape(w)}">' for w in info.watchlists)
        form = f"""<details{" open" * (not rows)}><summary>Add a scan</summary>
<form method="post" action="/strategy/scan" class="rules-form">
<label>Name<input name="name" required maxlength="40" pattern="[a-z0-9][a-z0-9-]*"
  placeholder="breakouts" autocomplete="off"></label>
<label>Rule<select name="rule">{options}</select></label>
<label>Symbols<input name="symbols" maxlength="400" placeholder="AAPL, MSFT, NVDA"
  autocomplete="off"></label>
<label>Or a watchlist<input name="watchlist" list="scan-lists" maxlength="40"
  autocomplete="off"></label><datalist id="scan-lists">{lists}</datalist>
<div class="pair"><label>At (New York)<input name="at" type="time" value="16:15"></label>
<label>Settings<input name="settings" maxlength="200" placeholder="lookback=20"
  autocomplete="off"></label></div>
<p class="muted small">Runs on market days, on each symbol's daily bars. A hit is an idea:
your filter, the agent and your approval still come before any order.</p>
<div><button>Add scan</button></div></form></details>"""
        return (
            f'<section class="card scans" aria-labelledby="scans-h">{head}{listed}{form}</section>'
        )

    def _news_card(self, info: StrategyInfo) -> str:
        """Its [[news]] feeds: headlines about its symbols, each one an idea to judge."""
        panel = self.strategy_pages
        head = '<h2 id="news-h">News it reads</h2>'
        rows = []
        for feed in info.news:
            remove = ""
            if panel is not None and panel.remove_news is not None:
                remove = (
                    '<form method="post" action="/strategy/news/remove" class="inline">'
                    f'<input type="hidden" name="name" value="{escape(feed.name)}">'
                    f'<button aria-label="Take out the {escape(feed.name)} news feed">Take out'
                    "</button></form>"
                )
            rows.append(
                f"<li><span><strong>{escape(feed.name)}</strong>: {escape(feed.describe())}"
                f'</span><span class="acts">{remove}</span></li>'
            )
        listed = (
            f'<ul class="todo">{"".join(rows)}</ul>'
            if rows
            else '<p class="muted">None yet. A news feed reads headlines about your symbols; '
            "the agent judges each one, and you approve any trade.</p>"
        )
        if panel is None or panel.add_news is None:
            return f'<section class="card scans" aria-labelledby="news-h">{head}{listed}</section>'
        lists = "".join(f'<option value="{escape(w)}">' for w in info.watchlists)
        forms = "".join(
            f'<label class="check"><input type="checkbox" name="form_{f}" value="1"'
            f"{' checked' * (f == '8-K')}> {f}</label>"
            for f in ("8-K", "4")
        )
        form = f"""<details{" open" * (not rows)}><summary>Add a news feed</summary>
<form method="post" action="/strategy/news" class="rules-form">
<label>Name<input name="name" required maxlength="40" pattern="[a-z0-9][a-z0-9-]*"
  placeholder="wire" autocomplete="off"></label>
<label>From<select name="from"><option value="alpaca">Alpaca news (your Alpaca keys)</option>
<option value="sec">SEC filings (EDGAR)</option><option value="rss">An RSS or Atom feed</option>
</select></label>
<label>Symbols<input name="symbols" maxlength="400" placeholder="AAPL, MSFT, NVDA"
  autocomplete="off"></label>
<label>Or a watchlist<input name="watchlist" list="news-lists" maxlength="40"
  autocomplete="off"></label><datalist id="news-lists">{lists}</datalist>
<label>Must mention one of (optional)<input name="keywords" maxlength="400"
  placeholder="guidance, upgrade" autocomplete="off"></label>
<label>RSS: the feed's address<input name="url" type="url" maxlength="400"
  placeholder="https://example.com/feed.xml" autocomplete="off"></label>
<fieldset class="sides"><legend>SEC: forms</legend>{forms}</fieldset>
<label>SEC: your name and email (the SEC asks for them)<input name="user_agent"
  maxlength="120" placeholder="Jane Doe jane@example.com" autocomplete="off"></label>
<p class="muted small">Read every few minutes. Headlines older than an hour are left alone,
and at most 10 an hour reach the agent; the rest show as Skipped.</p>
<div><button>Add news feed</button></div></form></details>"""
        return (
            f'<section class="card scans" aria-labelledby="news-h">{head}{listed}{form}</section>'
        )

    def _where_card(self, info: StrategyInfo) -> str:
        jobs = ", ".join(f"{j.name} ({j.when})" for j in info.jobs) or "None"
        sources = ", ".join(info.sources) or "None"
        plugins = "Every installed add-on" if info.plugins is None else ", ".join(info.plugins)
        model = ""
        if self.chat is not None:
            state = self.chat.state()
            model = state.uses or state.model or ""
        rows = [
            ("Account", f'{escape(info.account)} · <a href="/settings/connectors">Accounts</a>'),
            ("Sources", f'{escape(sources)} · <a href="/settings/automation">Add</a>'),
            ("Schedule", f'{escape(jobs)} · <a href="/marketplace">Add</a>'),
            ("Watchlists", escape(", ".join(info.watchlists) or "None")),
            ("Agent", f'{escape(model or "no model")} · <a href="/settings">Settings</a>'),
            ("Add-ons on", f'{escape(plugins or "None")} · <a href="/marketplace">Marketplace</a>'),
            (
                "Alerts",
                f"{_count(info.notify, 'place') if info.notify else 'Nowhere'} · "
                '<a href="/settings/notify">Alerts</a>',
            ),
        ]
        body = "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows)
        return (
            '<section class="card where" aria-labelledby="where-h"><h2 id="where-h">Account, '
            f'sources and schedule</h2><dl class="facts">{body}</dl></section>'
        )

    def _test_card(self, info: StrategyInfo) -> str:
        head = '<h2 id="test-h">Test on the past</h2>'
        if self.backtest is None or self.backtests is None:
            return (
                f'<section class="card" aria-labelledby="test-h">{head}<p class="muted">'
                "Backtests are off in this UI.</p></section>"
            )
        href = "/backtest" + (f"?playbook={quote(info.playbook)}" if info.playbook else "")
        last = ""
        for run in self.backtests.list():
            if not info.playbook or run.data.get("playbook") == info.playbook:
                d = run.data
                ret = d.get("return_pct")
                dd = d.get("max_drawdown_pct")
                words = f"{d.get('trade_count', 0)} trades"
                if ret is not None:
                    words += f", {float(ret):+.1f}%"
                if dd is not None:
                    words += f", worst drop {float(dd):.1f}%"
                last = (
                    f'<p>Last run {run.saved:%b %d}: <a href="/backtest?run={run.run_id}">'
                    f"{escape(words)}</a></p>"
                )
                break
        what = f"the {escape(info.playbook)} rules" if info.playbook else "a strategy"
        return (
            f'<section class="card" aria-labelledby="test-h"><div class="card-head">{head}'
            f'<a class="btn primary" href="{escape(href)}">Test it</a></div>'
            f'<p class="muted">Runs {what} on past prices, sized by your limits. Nothing is '
            f"sent to the broker.</p>{last}</section>"
        )

    def _money_card(self, info: StrategyInfo, query: dict[str, str]) -> str:
        """Real money for this strategy: its state, moving it to another account, turning
        real money on (check the account, then type its number) or off, Duplicate and
        Archive."""
        panel = self.strategy_pages
        state = None
        if panel is not None:
            try:
                state = panel.real_money(info.name)
            except Exception:  # noqa: BLE001 - the card says what it can
                state = None
        on = state is not None and state.on
        body = [f'<p class="muted">{self._money_words(info, state)}</p>']
        if state is not None and state.flag:
            body.append(
                f'<p class="bad">This UI was started with --broker {escape(state.flag)}, which '
                "it trades on instead of this strategy's account.</p>"
            )
        if panel is not None and state is not None:
            if on and panel.stop_live is not None:
                body.append(
                    '<form method="post" action="/strategy/live" class="inline">'
                    '<input type="hidden" name="on" value="0">'
                    '<button class="danger">Turn real money off</button></form>'
                )
            elif state.live_account and panel.go_live is not None:
                body.append(self._go_live_form(info, query))
            if panel.set_account is not None:
                body.append(self._move_form(info, state.account))
        actions = [f'<a class="btn" href="/strategy/new?copy={quote(info.name)}">Duplicate</a>']
        if info.name != MAIN and panel is not None and panel.archive is not None:
            actions.append(
                '<details class="archive"><summary class="btn">Archive</summary>'
                '<form method="post" action="/strategy/archive" class="confirm-row">'
                f'<input type="hidden" name="name" value="{escape(info.name)}">'
                f"<span>Put {escape(StrategyCard(info.name, '').title)} away? Its trades stay "
                "in Results, real money turns off for it, and its files move to "
                "strategies/.archived.</span>"
                '<button class="danger">Archive it</button></form></details>'
            )
        cls = "card money on" if on else "card money"
        return (
            f'<section class="{cls}" aria-labelledby="money-h"><div class="money-body">'
            f'<h2 id="money-h">Real money</h2>{"".join(body)}</div>'
            f'<div class="acts">{"".join(actions)}</div></section>'
        )

    @staticmethod
    def _money_words(info: StrategyInfo, state: RealMoney | None) -> str:
        account = escape(state.account if state is not None else info.account)
        if state is None or not state.live_account:
            return (
                f"Off. This strategy trades paper money on {account}. To trade real money, "
                "move it to a real-money account below, then turn real money on for it. Your "
                "other strategies don't change."
            )
        if not state.on:
            return (
                f"Off. {account} is a real-money account, but real money is off for this "
                "strategy, so its orders are blocked. Turning it on asks you to type the "
                "account's number; your other strategies don't change."
            )
        return (
            f"On since {escape(state.since)}. {account} trades real money: "
            f"{escape(state.caps)}, inside your guardrails. Every order asks you first; a "
            "standing rule, an unattended run or a Telegram tap never approves one."
        )

    def _go_live_form(self, info: StrategyInfo, query: dict[str, str]) -> str:
        """Step one: the caps, then Check the account (it opens the broker). Step two, once
        checked: what the broker says, and type its number to turn real money on."""
        panel = self.strategy_pages
        max_order = escape(query.get("max", "1000")[:12])
        per_day = escape(query.get("per_day", "5")[:4])
        caps = (
            f'<label>Largest order ($)<input name="max" value="{max_order}" inputmode="decimal" '
            'maxlength="12" required></label>'
            f'<label>Orders a day<input name="per_day" value="{per_day}" inputmode="numeric" '
            'maxlength="4" required></label>'
        )
        if query.get("live") != "check" or panel is None or panel.live_check is None:
            return (
                '<form method="get" action="/strategy" class="golive">'
                f'<input type="hidden" name="live" value="check">{caps}'
                "<button>Check the account</button></form>"
            )
        try:
            check = panel.live_check(info.name)
        except ValueError as exc:
            return f'<p class="bad">Can\'t turn it on: {escape(str(exc))}.</p>'
        number = escape(check.number)
        return (
            '<form method="post" action="/strategy/live" class="golive confirm">'
            f"{_GO_LIVE}"
            '<input type="hidden" name="on" value="1">'
            f"<p><strong>{escape(check.account)} is a REAL-MONEY account: {number}</strong>. "
            f"Equity {escape(check.equity)}, cash {escape(check.cash)}.</p>"
            '<ul class="plain"><li>Each order is at most the largest order below, and one of '
            "at most that many a day, on top of your guardrails.</li>"
            "<li>Each order asks you first: tick Real money to approve it.</li>"
            "<li>A standing rule, an unattended run or a Telegram tap never approves one."
            "</li></ul>"
            f"{caps}"
            f'<label>Type {number} to turn it on<input name="typed" autocomplete="off" '
            'maxlength="40" required></label>'
            '<button class="danger">Turn real money on</button> '
            '<a class="btn" href="/strategy">Cancel</a></form>'
        )

    def _move_form(self, info: StrategyInfo, account: str) -> str:
        panel = self.strategy_pages
        try:
            choices = list(panel.account_choices()) if panel is not None else []
        except Exception:  # noqa: BLE001 - just the one it has
            choices = []
        if account not in choices:
            choices.insert(0, account)
        options = "".join(
            f'<option value="{escape(c)}"{" selected" * (c == account)}>{escape(c)}'
            f"{' (real money)' if is_live_ref(c) else ''}</option>"
            for c in choices
        )
        return (
            '<form method="post" action="/strategy/account" class="move">'
            '<label>Account<select name="account">'
            f"{options}</select></label><button>Move</button></form>"
        )

    def _rules_text(self, query: dict[str, str]) -> tuple[str, str]:
        panel = self.strategy_pages
        info = panel.info(self._here()) if panel is not None else None
        book = panel.playbook(info.playbook) if panel and info and info.playbook else None
        back = '<p><a href="/strategy">&larr; Strategy</a></p>'
        if book is None:
            return "Rules", back + '<div class="empty">This strategy has no playbook.</div>'
        path = book.path / "PLAYBOOK.md" if book.path.is_dir() else book.path
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            return "Rules", back + f'<p class="bad">Can\'t read it: {escape(str(exc))}</p>'
        where = "yours" if book.source == "yours" else f"from {book.source}"
        return f"{book.name} rules", (
            back + f'<p class="muted">{escape(str(path))} ({escape(where)}). Saving the form '
            "writes your own copy.</p>"
            f'<pre class="filetext">{escape(text)}</pre>'
        )

    def _new_strategy_page(self, query: dict[str, str]) -> tuple[str, str]:
        panel = self.strategy_pages
        if panel is None or panel.create is None:
            return "New strategy", (
                '<div class="empty">This UI can\'t make strategies. In a terminal: '
                "<code>opentrader strategy new NAME --template KIT</code>.</div>"
            )
        copy = query.get("copy", "")[:40]
        names = self._names()
        picked = query.get("from", "") or (f"copy:{copy}" if copy in names else "")
        kits = list(panel.templates())
        if not picked:
            picked = f"kit:{kits[0].name}" if kits else "empty"
        cards = []
        for k in kits:
            cards.append(_choice(f"kit:{k.name}", k.title, k.summary, picked))
        for n in names:
            title = StrategyCard(n, "").title
            cards.append(
                _choice(
                    f"copy:{n}",
                    f"Copy {title}",
                    "Same rules, add-ons, sources and schedule, with its own results.",
                    picked,
                )
            )
        cards.append(
            _choice("empty", "Start empty", "Built-in paper money and no rules yet.", picked)
        )
        accounts = "".join(
            f'<option value="{escape(a)}">{escape(a)}</option>' for a in panel.accounts()
        )
        suggested = copy + "-2" if copy else ""
        return (
            "New strategy",
            f"""<p class="muted">A strategy is one way you trade: its own
account, rules, sources and results. Start from a template; you can change everything after.
</p>
<form method="post" action="/strategy/new" class="newstrat">{_NEW_STRATEGY}
<h2>1. Start from</h2>
<div class="choices" role="radiogroup" aria-label="Start from">{"".join(cards)}</div>
<h2>2. Name and account</h2>
<div class="grid">
<label>Name <input name="name" value="{escape(suggested)}" required maxlength="40"
  pattern="[a-z0-9][a-z0-9-]{{0,39}}" placeholder="options-wheel"
  title="Lower case letters, digits and dashes"></label>
<label>Account <select name="account"><option value="">The template's (or the copy's)
  </option>{accounts}</select></label>
</div>
<p class="muted">Every new strategy starts on paper money; real money is turned on later, from
its page. A template never changes your guardrails or keys.</p>
<div class="acts"><a class="btn" href="/strategy">Cancel</a>
<button class="primary">Create strategy</button></div>
</form>""",
        )

    def _post_strategy(self, path: str, form: dict[str, str]) -> Response:
        panel = self.strategy_pages
        if panel is None:
            return _back("/", "Strategy pages are off in this UI.")
        if path == "/strategy/rules":
            if panel.save_rules is None:
                return _back("/strategy", "Rules are read-only in this UI.")
            try:
                said = panel.save_rules(form.get("playbook", "")[:64], form)
            except ValueError as exc:
                return _back("/strategy", f"Not saved: {exc}.")
            return _back("/strategy", said)
        if path == "/strategy/new":
            if panel.create is None:
                return _back("/strategy/new", "This UI can't make strategies.")
            name = form.get("name", "").strip()[:40]
            start = form.get("from", "empty")[:80]
            kind, _, what = start.partition(":")
            template = what if kind == "kit" else None
            copy_from = what if kind == "copy" else None
            account = form.get("account", "").strip()[:80] or None
            try:
                panel.create(name, template, copy_from, account)
            except ValueError as exc:
                return _back(f"/strategy/new?from={quote(start)}", f"Not made: {exc}.")
            title = StrategyCard(name, "").title
            if self.strategies is not None and self.strategies.switch is not None:
                why = self.strategies.switch(name)
                if why is None:
                    return _back("/strategy", f"Made {title}. This is its page.")
                return _back("/strategy", f"Made {title}, but couldn't open it: {why}")
            return _back("/strategy", f"Made {title}. Switch to it with the strategy menu.")
        if path == "/strategy/filter":
            if panel.save_filter is None:
                return _back("/strategy", "The filter is read-only in this UI.")
            try:
                said = panel.save_filter(self._here(), form)
            except ValueError as exc:
                return _back("/strategy", f"Not saved: {exc}.")
            return _back("/strategy", said)
        if path == "/strategy/scan":
            if panel.add_scan is None:
                return _back("/strategy", "Scans are read-only in this UI.")
            try:
                said = panel.add_scan(self._here(), form)
            except ValueError as exc:
                return _back("/strategy", f"Not added: {exc}.")
            return _back("/strategy", said)
        if path == "/strategy/scan/remove":
            if panel.remove_scan is None:
                return _back("/strategy", "Scans are read-only in this UI.")
            try:
                said = panel.remove_scan(self._here(), form.get("name", "")[:40])
            except ValueError as exc:
                return _back("/strategy", f"Not taken out: {exc}.")
            return _back("/strategy", said)
        if path == "/strategy/news":
            if panel.add_news is None:
                return _back("/strategy", "News feeds are read-only in this UI.")
            try:
                said = panel.add_news(self._here(), form)
            except ValueError as exc:
                return _back("/strategy", f"Not added: {exc}.")
            return _back("/strategy", said)
        if path == "/strategy/news/remove":
            if panel.remove_news is None:
                return _back("/strategy", "News feeds are read-only in this UI.")
            try:
                said = panel.remove_news(self._here(), form.get("name", "")[:40])
            except ValueError as exc:
                return _back("/strategy", f"Not taken out: {exc}.")
            return _back("/strategy", said)
        if path == "/strategy/account":
            if panel.set_account is None:
                return _back("/strategy", "This UI can't move strategies.")
            name = self._here()
            try:
                lines = panel.set_account(name, form.get("account", "").strip()[:80])
            except ValueError as exc:
                return _back("/strategy", f"Not moved: {exc}.")
            said = " ".join(line.strip() for line in lines[:2])
            if self.strategies is not None and self.strategies.reload is not None:
                why = self.strategies.reload()
                if why is not None:
                    return _back("/strategy", f"{said}. Restart the UI to use it: {why}")
            return _back("/strategy", f"{said[:1].upper()}{said[1:]}.")
        if path == "/strategy/live":
            name = self._here()
            if form.get("on") == "1":
                if panel.go_live is None:
                    return _back("/strategy", "This UI can't turn real money on.")
                try:
                    said = panel.go_live(
                        name,
                        form.get("max", "")[:12],
                        form.get("per_day", "")[:4],
                        form.get("typed", "")[:40],
                    )
                except ValueError as exc:
                    return _back("/strategy", f"Real money is still off: {exc}.")
                return _back("/strategy", said)
            if panel.stop_live is None:
                return _back("/strategy", "This UI can't change real money.")
            return _back("/strategy", panel.stop_live(name))
        if path == "/strategy/archive":
            if panel.archive is None:
                return _back("/strategy", "This UI can't archive strategies.")
            name = form.get("name", "")[:40]
            if name == self._here() and self.strategies is not None:
                if self.strategies.switch is None:
                    return _back("/strategy", "Switch to another strategy first.")
                why = self.strategies.switch(MAIN)
                if why is not None:
                    return _back("/strategy", f"Not archived: {why}")
            try:
                said = panel.archive(name)
            except ValueError as exc:
                return _back("/strategy", f"Not archived: {exc}.")
            return _back("/", said[:1].upper() + said[1:] + ".")
        return _back("/strategy", "")


def _choice(value: str, title: str, text: str, picked: str) -> str:
    checked = " checked" if value == picked else ""
    return (
        f'<label class="choice"><input type="radio" name="from" value="{escape(value)}"'
        f"{checked}><strong>{escape(title)}</strong><span>{escape(text)}</span></label>"
    )
