"""Listings: each plugin as the Marketplace shows it, from the host and the catalog.

This is the one place that turns a plugin into words for a card (what's inside, a few
permission chips, its state), so the web page and anything else that lists plugins agree.
It knows nothing about HTML.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from ..connectors.registry import ConnectorRef
from .catalog import CatalogEntry
from .host import Plugin, PluginHost
from .kinds import KINDS, Part, Permission, permissions

State = Literal["in use", "installed", "off", "not installed", "needs attention"]
Tone = Literal["", "good", "bad", "warn"]

CATEGORIES: dict[str, str] = {
    "brokers": "Brokers",
    "market-data": "Market data",
    "signals": "Signals",
    "notifications": "Notifications",
    "playbooks": "Playbooks",
    "research": "Research",
    "automations": "Automations",
    "yours": "Yours",
}

_PORT_WORDS = {
    "broker": "broker",
    "market_data": "market data",
    "signals": "signals",
    "notifier": "notifications",
    "research": "research",
    "charting": "charts",
}
_ASSETS = {"equity": "stocks", "option": "options", "crypto": "crypto"}
# A card shows a few of these; the plugin page shows every permission in full.
_CHIPS: dict[str, tuple[str, Tone]] = {
    "orders": ("proposes orders", "warn"),
    "quotes": ("reads quotes", ""),
    "signals": ("reads your chats", ""),
    "messages": ("sends messages", ""),
    "tightens": ("tightens limits", "good"),
    "persona": ("adds instructions", ""),
    "knowhow": ("adds know-how", ""),
    "agents": ("runs specialists", ""),
    "program": ("runs a program", "bad"),
    "network": ("connects out", ""),
    "research": ("looks things up", ""),
}
_EXAMPLE_ACCOUNT = {"telegram-user": "me", "email": "me", "slack": "desk"}


@dataclass(frozen=True)
class Listing:
    id: str
    title: str
    publisher: str
    official: bool
    summary: str
    categories: tuple[str, ...]
    inside: str
    chips: tuple[tuple[str, Tone], ...]
    state: State
    parts: tuple[Part, ...]
    permissions: tuple[Permission, ...]
    plugin: Plugin | None = None  # None: in the catalog, not installed
    entry: CatalogEntry | None = None
    docs: str | None = None
    problems: tuple[str, ...] = ()

    @property
    def section(self) -> str:
        """The one section a listing sits in on the All view, so it shows once."""
        return self.categories[0] if self.categories else "yours"

    @property
    def install(self) -> str | None:
        return self.entry.install if self.entry is not None and self.plugin is None else None

    def matches(self, query: str) -> bool:
        q = query.strip().lower()
        if not q:
            return True
        words = [self.title, self.id, self.summary, self.inside, self.publisher]
        words += [p.id for p in self.parts] + [CATEGORIES.get(c, c) for c in self.categories]
        words += [text for text, _ in self.chips]
        return all(any(term in w.lower() for w in words) for term in q.split())


def listings(host: PluginHost, refs: Iterable[str] = ()) -> list[Listing]:
    """Every installed plugin, then every Official one that isn't installed. `refs` are the
    accounts this desk uses (`alpaca:paper`), which mark their plugins as in use."""
    used = set()
    for ref in refs:
        try:
            used.add(ConnectorRef.parse(ref).connector)
        except ValueError:
            continue
    out = [_installed(p, used) for p in host.plugins]
    out += [_available(e) for e in host.available()]
    return out


def _installed(plugin: Plugin, used: set[str]) -> Listing:
    parts = tuple(plugin.parts)
    state: State = "installed"
    if not plugin.on:
        state = "off"
    elif plugin.problems:
        state = "needs attention"
    elif any(p.kind == "connector" and p.id in used for p in parts):
        state = "in use"
    categories = plugin.manifest.categories or (("yours",) if plugin.origin != "package" else ())
    perms = tuple(plugin.permissions())
    return Listing(
        id=plugin.id,
        title=plugin.manifest.title,
        publisher=plugin.publisher,
        official=plugin.official,
        summary=plugin.manifest.summary,
        categories=categories,
        inside=inside(parts),
        chips=chips(parts),
        state=state,
        parts=parts,
        permissions=perms,
        plugin=plugin,
        docs=plugin.manifest.docs,
        problems=tuple(plugin.problems),
    )


def _available(entry: CatalogEntry) -> Listing:
    perms: dict[str, Permission] = {
        "code": Permission(
            "code", "Runs Python code on this computer, with full access to it", "code"
        )
    }
    for part in entry.parts:
        for perm in permissions(part):
            perms.setdefault(perm.key, perm)
    order = {"live": 0, "code": 1, "orders": 2, "info": 3}
    return Listing(
        id=entry.id,
        title=entry.title,
        publisher="opentrader",
        official=True,
        summary=entry.summary,
        categories=entry.categories,
        inside=inside(entry.parts),
        chips=chips(entry.parts),
        state="not installed",
        parts=entry.parts,
        permissions=tuple(sorted(perms.values(), key=lambda p: order[p.level])),
        entry=entry,
        docs=entry.docs,
    )


def inside(parts: Sequence[Part]) -> str:
    """What's inside, in a few words: "Broker · market data · stocks, options · paper and
    live" for a connector, "1 playbook · 1 team · 2 skills" for a bundle."""
    connectors = [p for p in parts if p.kind == "connector"]
    if connectors and len(connectors) == len(parts):
        roles: list[str] = []
        assets: list[str] = []
        modes: set[str] = set()
        broker = False
        for part in connectors:
            for port in part.detail.get("ports", ()):
                word = _PORT_WORDS.get(port, port)
                if word not in roles:
                    roles.append(word)
            for a in part.detail.get("asset_classes", ()):
                if _ASSETS.get(a, a) not in assets:
                    assets.append(_ASSETS.get(a, a))
            if "broker" in part.detail.get("ports", ()):
                broker = True
                modes |= set(part.detail.get("modes", ()))
        roles.sort(
            key=lambda w: list(_PORT_WORDS.values()).index(w) if w in _PORT_WORDS.values() else 9
        )
        bits = [", ".join(roles).capitalize()]
        if assets and (broker or "market data" in roles):
            order = list(_ASSETS.values())
            bits.append(
                ", ".join(sorted(assets, key=lambda a: order.index(a) if a in order else 9))
            )
        if broker:
            bits.append(
                "paper and live"
                if modes >= {"paper", "live"}
                else "live only"
                if modes == {"live"}
                else "paper only"
            )
        return " · ".join(bits)
    counts: dict[str, int] = {}
    for part in parts:
        counts[part.kind] = counts.get(part.kind, 0) + 1
    words = []
    for kind, n in counts.items():
        k = KINDS[kind]
        words.append(f"{n} {k.title.lower() if n == 1 else k.plural.lower()}")
    return " · ".join(words) or "Nothing yet"


def chips(parts: Sequence[Part]) -> tuple[tuple[str, Tone], ...]:
    """At most three permission chips for a card. Real money gets the red one: "live only"
    when the account can only be real money, "can trade real money" otherwise."""
    out: list[tuple[str, Tone]] = []
    modes: set[str] = set()
    for part in parts:
        if part.kind == "connector" and "broker" in part.detail.get("ports", ()):
            modes |= set(part.detail.get("modes", ()))
    if modes == {"live"}:
        out.append(("real money only", "bad"))
    elif "live" in modes:
        out.append(("can trade real money", "bad"))
    seen: set[str] = set()
    for part in parts:
        for perm in permissions(part):
            if perm.key in _CHIPS and perm.key not in seen:
                seen.add(perm.key)
                out.append(_CHIPS[perm.key])
    return tuple(out[:3])


def connect_hint(part: Part) -> str | None:
    """The command that connects this connector, or None when it needs nothing."""
    d = part.detail
    if not (d.get("secrets") or d.get("oauth")):
        return None
    if "broker" in d.get("ports", ()):
        account = "paper" if "paper" in d.get("modes", ()) else "live"
    else:
        account = _EXAMPLE_ACCOUNT.get(part.id, "main")
    return f"opentrader connect {part.id}:{account}"
