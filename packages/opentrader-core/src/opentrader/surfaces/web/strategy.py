"""The strategy page ("How does this strategy work?") and New strategy.

The strategy page is the one the switcher opens for the strategy this UI shows: its ready
checklist, where every open item is a button to the page that does it; its rules as a form;
its account, sources, schedule and add-ons; Test on the past; real money; Duplicate and
Archive. New strategy starts another from a template (a starter kit), a copy of one you
have, or empty, always on paper money. Neither page ever changes the guardrails or keys.
"""

from __future__ import annotations

from html import escape
from urllib.parse import quote

from ...core.paths import MAIN, strategy_names
from ...governance.live import is_live_ref
from ...kits import Item, Kit
from ...playbooks.rules import RULE_FIELDS, rule_values
from ..chat import missing_key
from ..strategy_ui import StrategyInfo
from .base import AppBase
from .common import Response, _back, _count
from .frame import StrategyCard
from .parts import _NEW_STRATEGY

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
        parts.append(self._where_card(info))
        parts.append(self._test_card(info))
        parts.append("</div>")
        parts.append(self._money_card(info, live))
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
                bool(info.sources or info.jobs),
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

    def _money_card(self, info: StrategyInfo, live: bool) -> str:
        if live:
            words = (
                f"On. {escape(info.account)} trades real money, inside your real-money caps. "
                "Every order still waits for your Approve unless a standing rule says otherwise."
            )
        else:
            words = (
                "Off. This strategy trades paper money. Real money needs a real account "
                "connected and switched on with <code>opentrader live enable</code>, which asks "
                "you to type a confirm. Your other strategies don't change."
            )
        actions = [f'<a class="btn" href="/strategy/new?copy={quote(info.name)}">Duplicate</a>']
        panel = self.strategy_pages
        if info.name != MAIN and panel is not None and panel.archive is not None:
            actions.append(
                '<details class="archive"><summary class="btn">Archive</summary>'
                '<form method="post" action="/strategy/archive" class="confirm-row">'
                f'<input type="hidden" name="name" value="{escape(info.name)}">'
                f"<span>Put {escape(StrategyCard(info.name, '').title)} away? Its trades stay "
                "in Results; its files move to strategies/.archived.</span>"
                '<button class="danger">Archive it</button></form></details>'
            )
        cls = "card money live" if live else "card money"
        return (
            f'<section class="{cls}" aria-labelledby="money-h"><div><h2 id="money-h">Real '
            f'money</h2><p class="muted">{words}</p></div>'
            f'<div class="acts">{"".join(actions)}</div></section>'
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
