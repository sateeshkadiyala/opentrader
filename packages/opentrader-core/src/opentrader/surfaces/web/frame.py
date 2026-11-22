"""The frame around every page: the strategy switcher, the four tabs, the status line.

A trader works on one strategy at a time (see core.paths). The sidebar says which, in its
colour, with PAPER or LIVE beside it, and switches to another: the page stays the same tab.
Four tabs cover the work: Home, Signals, Trades and Results. Marketplace and Settings sit
below them. The status line on top of each page says whether the market is open, whether the
signal loop runs, and whether trading is allowed, with Stop all trading always one press away.
"""

from __future__ import annotations

import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from html import escape

from ...governance.calendar import MarketSession
from ..chat import shorten
from ..runner import RunnerState
from .common import _count
from .parts import _RESUME_ASK, _back_field

# Each tab: its address, its name, and the pages that belong to it.
TABS = (
    ("/", "Home", ("/", "/start")),
    ("/signals", "Signals", ("/signals", "/activity")),
    ("/trades", "Trades", ("/trades", "/trades/story", "/symbol")),
    ("/results", "Results", ("/results", "/results/log", "/results/challenges", "/backtest")),
)
FOOT = (("/marketplace", "Marketplace"), ("/settings", "Settings"))

# The pages inside a tab, shown as a row of links under the status line.
SUBTABS = {
    "Signals": (
        ("/signals", "Signals"),
        ("/activity", "Sources and loop"),
    ),
    "Results": (
        ("/results", "Results"),
        ("/results/log", "Log"),
        ("/results/challenges", "Challenges"),
        ("/backtest", "Test on the past"),
    ),
}

# Addresses that moved: they still work, and send the browser on.
MOVED = {
    "/inbox": "/signals",  # the inbox is the top of Signals now
    "/journal": "/results/log",  # the journal is Results › Log; a trade's events, its story
    "/report": "/results",
    "/report/challenges": "/results/challenges",
}

# A paper strategy's colour, picked by its name so it stays the same. Live is always red.
COLOURS = ("#0f6e66", "#6d3fc4", "#2f5bd6", "#a15c07", "#1e7b45", "#9b2c6f")
LIVE_COLOUR = "#b42318"


@dataclass(frozen=True)
class StrategyCard:
    """One strategy, as the switcher shows it."""

    name: str
    account: str  # its account ref, such as alpaca:paper
    live: bool = False
    waiting: int = 0  # tickets in its inbox

    @property
    def title(self) -> str:
        return self.name.replace("-", " ").capitalize()

    @property
    def letter(self) -> str:
        return self.name[:1].upper()

    @property
    def colour(self) -> str:
        if self.live:
            return LIVE_COLOUR
        return COLOURS[zlib.crc32(self.name.encode()) % len(COLOURS)]


@dataclass
class Strategies:
    """What the frame needs to know of the strategies: the one this UI shows, every one
    (with its account and inbox), and how to switch, which `opentrader ui` sets once its
    server runs (None: this UI can't switch, as in tests)."""

    current: Callable[[], str]
    cards: Callable[[], Sequence[StrategyCard]]
    switch: Callable[[str], str | None] | None = None  # None when done, else why not
    # build this strategy's UI again (after its account changed); None when done, else why not
    reload: Callable[[], str | None] | None = None


def tab_of(path: str) -> str | None:
    """The tab a page belongs to."""
    for _href, name, pages in TABS:
        if path in pages:
            return name
    return None


def nav(path: str, waiting: int, settings: bool) -> str:
    """The four tabs, then Marketplace and Settings."""
    here = tab_of(path)
    links = []
    for href, name, _pages in TABS:
        badge = ""
        if name == "Signals" and waiting:
            label = f"{_count(waiting, 'signal')} waiting for you"
            badge = f'<span class="badge" aria-label="{label}" title="{label}">{waiting}</span>'
        cls = ' class="here" aria-current="page"' if name == here else ""
        links.append(f'<a href="{href}"{cls}><span>{name}</span>{badge}</a>')
    links.append('<span class="nav-gap" aria-hidden="true"></span>')
    for href, name in FOOT:
        chosen = path == href or path.startswith(href + "/") or (href == "/settings" and settings)
        cls = ' class="foot here" aria-current="page"' if chosen else ' class="foot"'
        links.append(f'<a href="{href}"{cls}><span>{name}</span></a>')
    return "".join(links)


def _tile(card: StrategyCard) -> str:
    return (
        f'<span class="mark" style="background:{card.colour}" aria-hidden="true">'
        f"{escape(card.letter)}</span>"
    )


def _mode_pill(card: StrategyCard | None, mode: str | None) -> str:
    """PAPER or LIVE, from the opened broker (and the strategy's account); "no broker" when
    it couldn't be opened."""
    live = (card is not None and card.live) or mode == "live"
    if mode is None:
        return '<span class="pill none" title="The broker could not be opened">no broker</span>'
    return '<span class="pill live">LIVE</span>' if live else '<span class="pill">PAPER</span>'


def switcher(strategies: Strategies | None, mode: str | None, back: str) -> str:
    """The strategy this UI shows, and the menu that switches to another. Without
    strategies (a test's app), just the name and the account's mode."""
    if strategies is None:
        return f'<div class="brand"><strong>opentrader</strong>{_mode_pill(None, mode)}</div>'
    current = strategies.current()
    cards = list(strategies.cards())
    card = next((c for c in cards if c.name == current), None) or StrategyCard(current, "")
    pill = _mode_pill(card, mode)
    head = (
        f'{_tile(card)}<span class="who"><strong>{escape(card.title)}</strong>'
        f'<span class="sub">{escape(card.account or "no account")}</span></span>{pill}'
    )
    items = []
    for c in cards:
        mine = c.name == current
        tag = '<span class="pill live">LIVE</span>' if c.live else '<span class="pill">PAPER</span>'
        waiting = ""
        if c.waiting:
            label = f"{_count(c.waiting, 'signal')} waiting"
            waiting = f'<span class="badge" aria-label="{label}" title="{label}">{c.waiting}</span>'
        body = (
            f'{_tile(c)}<span class="who"><strong>{escape(c.title)}</strong>'
            f'<span class="sub">{escape(c.account)}</span></span>{waiting}{tag}'
        )
        if mine or strategies.switch is None:
            current_attr = ' aria-current="true"' if mine else ""
            items.append(f'<li><span class="item{" here" * mine}"{current_attr}>{body}</span></li>')
        else:
            items.append(
                f'<li><form method="post" action="/strategy/use">{_back_field(back)}'
                f'<button class="item" name="name" value="{escape(c.name)}" '
                f'aria-label="Switch to {escape(c.title)}">{body}</button></form></li>'
            )
    new = (
        '<p class="new"><a href="/strategy">Strategy page</a>'
        '<a href="/strategy/new">New strategy</a></p>'
    )
    return (
        '<details class="switcher"><summary aria-label="Strategy: switch to another">'
        f'{head}</summary><div class="menu" role="group" aria-label="Switch strategy">'
        f"<ul>{''.join(items)}</ul>{new}</div></details>"
    )


def _loop_words(loop: RunnerState | None) -> str:
    if loop is None:
        return ""
    summary = loop.summary
    if summary == "running":
        failed = loop.last_failure
        if failed:
            return (
                f'<a href="/activity" class="seg" title="{escape(shorten(failed, 300))}">'
                '<span class="dot warn"></span>Last signal failed: '
                f'<span class="why">{escape(shorten(failed, 60))}</span></a>'
            )
        return '<a href="/activity" class="seg"><span class="dot good"></span>Agent ready</a>'
    return (
        '<a href="/activity" class="seg"><span class="dot bad"></span>'
        f"Signal loop {'off' if summary == 'off' else 'stopped'}</a>"
    )


def status_line(session: MarketSession, loop: RunnerState | None, halted: bool, back: str) -> str:
    """The line on top of every page: market, agent, trading, a symbol box and the switch."""
    market = (
        '<span class="seg"><span class="dot good"></span>Market open'
        f"{' · ' + escape(session.reason) if session.reason else ''}</span>"
        if session.open
        else '<span class="seg"><span class="dot muted"></span>Market closed</span>'
    )
    if halted:
        trading = '<span class="seg bad"><span class="dot bad"></span>Trading stopped</span>'
        button = (
            f'<form method="post" action="/resume" class="stopper">{_back_field(back)}'
            f"{_RESUME_ASK}<button>Resume trading</button></form>"
        )
    else:
        trading = '<span class="seg"><span class="dot good"></span>Trading allowed</span>'
        button = (
            f'<form method="post" action="/halt" class="stopper">{_back_field(back)}'
            '<button class="danger" title="Blocks every new order, in every strategy, until '
            'you resume">Stop all trading</button></form>'
        )
    find = (
        '<form method="get" action="/symbol" class="search" role="search"><input name="s" '
        'placeholder="Find a symbol" maxlength="10" aria-label="Symbol to open" '
        'autocomplete="off"><button class="small" aria-label="Open symbol">Go</button></form>'
    )
    return (
        f'<div class="statusline{" stopped" * halted}" role="status">'
        f'<div class="segs">{market}{_loop_words(loop)}{trading}</div>{find}{button}</div>'
    )


def subtabs(path: str) -> str:
    """The pages of this page's tab, when it has more than one."""
    group = SUBTABS.get(tab_of(path) or "")
    if not group:
        return ""
    links = "".join(
        f'<a href="{href}"{" class=here aria-current=page" if href == path else ""}>{name}</a>'
        for href, name in group
    )
    return f'<nav class="subtabs" aria-label="{escape(tab_of(path) or "")}">{links}</nav>'
