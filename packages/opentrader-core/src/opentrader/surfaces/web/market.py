"""The Marketplace page and each plugin's page.

Everything that extends opentrader, as plugins: brokers, market data, signal sources,
notifications, playbooks, and your own files. Search and the category chips are plain GET
forms and links, so the page works without the script. A plugin page says how to connect or
install it, links to the forms that already do that, and puts the plugin on this desk or
takes it off (desk.toml); nothing here installs or removes a package.
"""

from __future__ import annotations

from html import escape
from urllib.parse import urlencode

from ...plugins import KINDS
from ...plugins.kinds import Part
from ...plugins.market import CATEGORIES, Listing, Tone, connect_hint, listings
from ...triggers.config import DAYS, days_words
from .base import AppBase
from .parts import _ADD_PLUGIN, _empty

_LEDE = (
    '<p class="muted">Brokers, market data, signal sources, notifications and playbooks for '
    "your desk. Nothing here can loosen your risk limits, approve an order or turn on live "
    "trading.</p>"
)
_GUARD = (
    '<div class="guard">Your risk limits, approvals and live-trading settings still apply to '
    "everything this plugin does. No plugin can change them.</div>"
)
# a tile colour per Official plugin; anything else gets one from the palette by its id
_COLORS = {
    "alpaca": "#c99700",
    "ibkr": "#c4121f",
    "schwab": "#0080b3",
    "yfinance": "#6001d2",
    "telegram": "#1d8dc4",
    "discord": "#5865f2",
    "slack": "#4a154b",
    "email": "#5f6368",
    "paper": "#1e7b45",
    "csv": "#6d4c41",
    "starter": "#e8710a",
    "yours": "#2f5bd3",
}
_PALETTE = ("#00897b", "#3949ab", "#8e24aa", "#c2185b", "#455a64", "#6d4c41")
_STATE: dict[str, tuple[str, Tone]] = {
    "in use": ("In use on this desk", "good"),
    "installed": ("Installed", ""),
    "off": ("Off this desk", "warn"),
    "not installed": ("Not installed", ""),
    "needs attention": ("Needs attention", "warn"),
}
_LEVEL_CLASS = {"live": "live", "code": "code"}


def _icon(listing_id: str, title: str, big: bool = False) -> str:
    color = _COLORS.get(listing_id) or _PALETTE[sum(map(ord, listing_id)) % len(_PALETTE)]
    cls = "picon big" if big else "picon"
    letter = escape((title[:1] or "?").upper())
    return f'<div class="{cls}" style="background:{color}" aria-hidden="true">{letter}</div>'


def _publisher(item: Listing) -> str:
    tick = ' · <span class="ok">✔ Official</span>' if item.official else ""
    return f'<div class="ppub">{escape(item.publisher)}{tick}</div>'


def _href(plugin_id: str) -> str:
    return "/marketplace/plugin?" + urlencode({"id": plugin_id})


def _card(item: Listing) -> str:
    chips = "".join(
        f'<span class="{tone}">{escape(text)}</span>' if tone else f"<span>{escape(text)}</span>"
        for text, tone in item.chips
    )
    words, tone = _STATE[item.state]
    return (
        f'<a class="pcard" href="{_href(item.id)}"><div class="phead">'
        f'{_icon(item.id, item.title)}<div><div class="pname">{escape(item.title)}</div>'
        f"{_publisher(item)}</div></div>"
        f'<div class="pinside">{escape(item.inside)}</div>'
        f'<div class="ppitch">{escape(item.summary)}</div>'
        f'<div class="pchips">{chips}</div>'
        f'<div class="pstate {tone}">{escape(words)}</div></a>'
    )


class MarketPages(AppBase):
    def _listings(self) -> list[Listing] | None:
        if self.market is None:
            return None
        return listings(self.market.host(), self.market.refs())

    def _marketplace(self, query: dict[str, str]) -> tuple[str, str]:
        found = self._listings()
        if found is None:
            return "Marketplace", _empty("The Marketplace is off in this UI.")
        q = query.get("q", "").strip()[:100]
        chosen = query.get("c", "")
        if chosen not in CATEGORIES and chosen != "installed":
            chosen = ""
        parts = [
            _LEDE,
            '<form method="get" action="/marketplace" class="mkt-search" role="search">'
            f'<input name="q" value="{escape(q)}" placeholder="Search brokers, signals, '
            'playbooks…" aria-label="Search the Marketplace">'
            + (f'<input type="hidden" name="c" value="{escape(chosen)}">' if chosen else "")
            + "<button>Search</button></form>",
        ]
        present = [c for c in CATEGORIES if any(c in i.categories for i in found)]
        links = [("", "All"), *[(c, CATEGORIES[c]) for c in present], ("installed", "Installed")]
        chips = []
        for key, name in links:
            args = {k: v for k, v in (("q", q), ("c", key)) if v}
            href = "/marketplace" + (f"?{urlencode(args)}" if args else "")
            on = ' class="chip on" aria-current="page"' if key == chosen else ' class="chip"'
            chips.append(f'<a{on} href="{escape(href)}">{escape(name)}</a>')
        parts.append(f'<nav class="chips" aria-label="Categories">{"".join(chips)}</nav>')

        shown = [i for i in found if i.matches(q)]
        if chosen == "installed":
            shown = [i for i in shown if i.plugin is not None]
        elif chosen:
            shown = [i for i in shown if chosen in i.categories]
        if not shown:
            parts.append(_empty("Nothing matches that. Try another word, or All."))
            return "Marketplace", "\n".join(parts)
        order = {"in use": 0, "needs attention": 1, "installed": 2, "off": 3, "not installed": 4}
        shown.sort(key=lambda i: (order[i.state], i.title.lower()))
        if chosen or q:
            parts.append(f'<div class="mgrid">{"".join(_card(i) for i in shown)}</div>')
            return "Marketplace", "\n".join(parts)
        in_use = [i for i in shown if i.state == "in use"]
        if in_use:
            parts.append('<h2 class="mkt-sec">On this desk</h2>')
            parts.append(f'<div class="mgrid">{"".join(_card(i) for i in in_use)}</div>')
        for key in CATEGORIES:
            group = [i for i in shown if i.section == key and i.state != "in use"]
            if group:
                parts.append(f'<h2 class="mkt-sec">{escape(CATEGORIES[key])}</h2>')
                parts.append(f'<div class="mgrid">{"".join(_card(i) for i in group)}</div>')
        return "Marketplace", "\n".join(parts)

    def _plugin_page(self, query: dict[str, str]) -> tuple[str, str]:
        found = self._listings()
        back = '<p class="tabs"><a href="/marketplace">← Marketplace</a></p>'
        if found is None:
            return "Marketplace", back + _empty("The Marketplace is off in this UI.")
        item = next((i for i in found if i.id == query.get("id", "")), None)
        if item is None:
            return "Marketplace", back + _empty("There's no plugin by that name here.")
        main = [
            '<div class="pdetail-head">'
            f"{_icon(item.id, item.title, big=True)}<div>{_publisher(item)}"
            f'<div class="pinside">{escape(item.inside)}</div></div></div>',
            f"<p>{escape(item.summary)}</p>" if item.summary else "",
        ]
        if item.problems:
            main.append(
                '<div class="card bad" role="alert"><strong>Needs attention</strong><ul>'
                + "".join(f"<li>{escape(p)}</li>" for p in item.problems)
                + "</ul></div>"
            )
        main.append("<h3>What's inside</h3>")
        inside = []
        for part in item.parts:
            kind = KINDS[part.kind].title
            words = f"<strong>{escape(kind)} {escape(part.id)}</strong>"
            if part.description:
                words += f": {escape(part.description)}"
            if part.overrides:
                words += (
                    f' <span class="muted">(replaces the one from {escape(part.overrides)})</span>'
                )
            inside.append(f"<li>{words}</li>")
        main.append(f'<ul class="plist">{"".join(inside) or "<li>Nothing yet</li>"}</ul>')
        main.append("<h3>What it can do</h3>")
        perms = "".join(
            f'<li class="{_LEVEL_CLASS.get(p.level, "")}">{_code(p.words)}</li>'
            for p in item.permissions
        )
        main.append(f'<ul class="plist">{perms}</ul>')
        main.append(_GUARD)
        main.append(self._on_desk(item))
        main.append(self._set_up(item))
        return item.title, back + (
            f'<div class="pdetail"><div>{"".join(main)}</div>{_facts(item)}</div>'
        )

    def _on_desk(self, item: Listing) -> str:
        """Whether the plugin is on this desk, and the button that changes it."""
        plugin = item.plugin
        if plugin is None or plugin.id == "yours":
            return ""
        on = plugin.on
        out = ["<h3>On this desk</h3>"]
        if on:
            out.append("<p>On this desk: its parts load in every session.</p>")
            if item.state == "in use":
                out.append(
                    '<p class="warn">This desk\'s accounts use it. Taken off, they stop opening '
                    "until you add it back.</p>"
                )
        else:
            out.append("<p>Off this desk: nothing of it loads, and its code never runs.</p>")
            if plugin.runs_code:
                out.append(
                    '<p class="warn">Added, it runs Python code on this computer, with full '
                    "access to it.</p>"
                )
        command = f"opentrader plugins {'disable' if on else 'enable'} {plugin.id}"
        if self.market is None or self.market.switch is None:
            out.append(f"<p>Change it from a terminal: <code>{escape(command)}</code></p>")
            return "".join(out)
        label = "Take off this desk" if on else "Add to this desk"
        out.append(
            '<form method="post" action="/marketplace/desk">'
            f'<input type="hidden" name="id" value="{escape(plugin.id)}">'
            + ('<input type="hidden" name="on" value="0">' if on else _ADD_PLUGIN)
            + f"<button{'' if on else ' class=primary'}>{label}</button></form>"
            '<p class="muted">It applies to chats and sessions started after; restart '
            "<code>opentrader ui</code> for the accounts it has open.</p>"
        )
        return "".join(out)

    def _post_desk(self, form: dict[str, str]) -> tuple[str, str]:
        """Put a plugin on this desk or take it off: where to go back to, and what happened."""
        plugin_id = form.get("id", "")[:80]
        back = _href(plugin_id) if plugin_id else "/marketplace"
        if self.market is None or self.market.switch is None:
            return "/marketplace", "The Marketplace can't change the desk in this UI."
        _, words = self.market.switch(plugin_id, form.get("on") == "1")
        return back, words

    def _set_up(self, item: Listing) -> str:
        out = ["<h3>Set up</h3>"]
        if item.install:
            out.append(
                f"<p>Not installed here. Install it in opentrader's environment, then restart: "
                f"<code>{escape(item.install)}</code></p>"
            )
            return "".join(out)
        hints = [h for p in item.parts if p.kind == "connector" if (h := connect_hint(p))]
        if hints:
            out.append(
                "<p>Connect an account from a terminal (keys go to your system keychain, never "
                'to the agent):</p><ul class="plist">'
                + "".join(f"<li><code>{escape(h)}</code></li>" for h in hints)
                + "</ul>"
            )
        accounts = self._accounts_for({p.id for p in item.parts if p.kind == "connector"})
        if accounts:
            out.append("<p>This desk's accounts:</p>" + accounts)
        kinds = {p.kind for p in item.parts}
        if kinds & {"playbook", "skill", "team"}:
            out.append(
                "<p>Use its playbooks and teams from the chat's picker, or with "
                "<code>opentrader chat --playbook NAME</code> and <code>--team NAME</code>. "
                'Manage them on <a href="/settings/library">Playbooks, skills and packs</a>.</p>'
            )
        if "command" in kinds:
            names = ", ".join(
                f"<code>/{escape(p.id)}</code>" for p in item.parts if p.kind == "command"
            )
            out.append(f"<p>Type {names} in the chat; <code>/help</code> lists every command.</p>")
        if "watchlist" in kinds:
            out.append(
                "<p>The agent reads its watchlists when you ask about them; a command or an "
                "automation can name one. <code>opentrader watchlists</code> lists them.</p>"
            )
        for part in item.parts:
            if part.kind == "automation":
                on = item.plugin is None or item.plugin.on
                out.append(self._automation_form(part, on))
        if "mcp_server" in kinds:
            out.append(
                '<p>Manage servers and their tool tiers on <a href="/settings/mcp">MCP '
                "servers</a>.</p>"
            )
        if any(
            p.kind == "connector" and set(p.detail.get("ports", ())) & {"signals", "notifier"}
            for p in item.parts
        ):
            out.append(
                "<p>Choose where signals come from and where alerts go on <a href="
                '"/settings/automation">Signal sources and jobs</a> and <a href='
                '"/settings/notify">Notifications</a>.</p>'
            )
        if len(out) == 1:
            out.append("<p>Nothing to set up: it's ready to use.</p>")
        return "".join(out)

    def _automation_form(self, part: Part, on: bool) -> str:
        """Add an automation as a job in automation.toml, at the time and days you pick."""
        at = str(part.detail.get("at", ""))
        days = str(part.detail.get("days", "market"))
        command = f"opentrader automations add {part.id}"
        head = f"<h4>Automation {escape(part.id)}</h4><p>{escape(part.description)}</p>"
        if not on:
            return head + "<p>Add the plugin to this desk first.</p>"
        if self.market is None or self.market.add_automation is None:
            return head + f"<p>Add it from a terminal: <code>{escape(command)}</code></p>"
        choices = "".join(
            f'<option value="{d}"{" selected" if d == days else ""}>{days_words(d)}</option>'
            for d in DAYS
        )
        return (
            head + '<form method="post" action="/marketplace/automation" class="grid">'
            f'<input type="hidden" name="automation" value="{escape(part.id)}">'
            f'<label>Job name <input name="name" value="{escape(part.id)}" maxlength="64">'
            "</label>"
            f'<label>At (New York) <input name="at" value="{escape(at)}" maxlength="5" '
            'placeholder="HH:MM"></label>'
            f'<label>Days <select name="days">{choices}</select></label>'
            '<button class="primary">Add automation</button></form>'
            '<p class="muted">It writes a <code>[[jobs]]</code> entry into automation.toml. It '
            "never places an order itself: anything the agent proposes waits in your inbox.</p>"
        )

    def _post_automation(self, form: dict[str, str]) -> tuple[str, str]:
        if self.market is None or self.market.add_automation is None:
            return "/marketplace", "This UI can't add automations."
        name = form.get("automation", "")[:64]
        said = self.market.add_automation(
            name, form.get("name", "")[:64], form.get("at", "")[:5], form.get("days", "")[:10]
        )
        found = self._listings() or []
        owner = next(
            (i for i in found for p in i.parts if p.kind == "automation" and p.id == name), None
        )
        return (_href(owner.id) if owner is not None else "/settings/automation"), said

    def _accounts_for(self, connector_ids: set[str]) -> str:
        if self.connectors is None or not connector_ids:
            return ""
        from .settings import _account_cards

        try:
            views = [v for v in self.connectors.views() if v.ref.partition(":")[0] in connector_ids]
        except Exception:
            return ""
        return "".join(_account_cards(views))


def _code(words: str) -> str:
    """Permission words with `backticks` shown as code."""
    bits = escape(words).split("`")
    return "".join(f"<code>{b}</code>" if i % 2 else b for i, b in enumerate(bits))


def _facts(item: Listing) -> str:
    rows = [("Publisher", escape(item.publisher) + (" (Official)" if item.official else ""))]
    plugin = item.plugin
    if plugin is not None:
        if plugin.manifest.version:
            rows.append(("Version", escape(plugin.manifest.version)))
        where = {
            "shipped": "Comes with opentrader",
            "package": f"The {escape(plugin.distribution or '')} package",
            "pack": "A pack you installed",
            "yours": "Your own files",
        }[plugin.origin]
        rows.append(("From", where))
        if plugin.origin == "package":
            rows.append(("Needs", escape(plugin.manifest.requires)))
    elif item.entry is not None and item.entry.distribution:
        rows.append(("Package", escape(item.entry.distribution)))
    if item.categories:
        rows.append(("Category", escape(", ".join(CATEGORIES.get(c, c) for c in item.categories))))
    if item.docs:
        rows.append(
            ("Docs", f'<a href="{escape(item.docs)}" rel="noreferrer">{escape(item.docs)}</a>')
        )
    body = "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows)
    return f'<aside class="card"><dl class="pfacts">{body}</dl></aside>'
