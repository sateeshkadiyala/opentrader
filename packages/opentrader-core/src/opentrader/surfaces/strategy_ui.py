"""What the web UI's strategy pages need from the rest of opentrader, as plain callables.

`opentrader ui` builds a StrategyPanel from the CLI's strategy commands (cli.strategies) and
`opentrader live` (cli.risk), so the pages and the terminal make, copy, archive, move and turn
real money on the same way. A hosted customer's UI gets one without `create`, `archive`,
`set_account` and `go_live`: the operator does that, and hosted desks are paper-only.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Job:
    name: str
    when: str  # "10:00 New York, mondays"
    automation: str = ""  # the automation it came from, if any


@dataclass(frozen=True)
class StrategyInfo:
    """One strategy as its files say: never a secret."""

    name: str
    account: str
    playbook: str = ""  # "" for the default
    kit: str = ""
    plugins: tuple[str, ...] | None = None  # the plugins on; None: every installed one
    jobs: tuple[Job, ...] = ()
    sources: tuple[str, ...] = ()  # the connectors its signal loop reads
    notify: int = 0  # places its alerts go
    watchlists: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()  # files that couldn't be read
    criteria: Any = None  # its [filter], a SignalFilter (None: unread)
    source_filters: tuple[str, ...] = ()  # "discord:main: skip if it mentions yolo"
    scans: tuple[Any, ...] = ()  # its [[scans]], as Scan
    news: tuple[Any, ...] = ()  # its [[news]] feeds, as News
    rules: tuple[tuple[str, str], ...] = ()  # the rules a scan can run: (name, what it does)


@dataclass(frozen=True)
class RealMoney:
    """Whether a strategy trades real money: on its account, and turned on for it."""

    account: str
    live_account: bool  # the account is a real-money one
    on: bool = False  # real money is turned on for this strategy there
    caps: str = ""  # "orders up to $1,000.00, 5 a day"
    since: str = ""  # when it was turned on, "2026-11-22 14:05 UTC"
    flag: str = ""  # the account `opentrader ui --broker` forces, when it isn't this one


@dataclass(frozen=True)
class LiveCheck:
    """A real-money account, as its broker reports it, before the confirm."""

    account: str
    number: str  # what to type: the account number, or "live" when the broker gives none
    equity: str
    cash: str


@dataclass
class StrategyPanel:
    info: Callable[[str], StrategyInfo]
    accounts: Callable[[], Sequence[str]]  # paper accounts to offer a new strategy
    # (name, template, copy_from, account) -> what was done, in lines; raises ValueError
    create: Callable[[str, str | None, str | None, str | None], list[str]] | None = None
    archive: Callable[[str], str] | None = None
    # (playbook, posted form) -> what happened; raises ValueError
    save_rules: Callable[[str, Mapping[str, str]], str] | None = None
    # (strategy, posted form) -> what happened; raises ValueError
    save_filter: Callable[[str, Mapping[str, str]], str] | None = None
    # (strategy, posted form) -> what happened; raises ValueError
    add_scan: Callable[[str, Mapping[str, str]], str] | None = None
    remove_scan: Callable[[str, str], str] | None = None  # (strategy, scan) -> what happened
    add_news: Callable[[str, Mapping[str, str]], str] | None = None  # like add_scan
    remove_news: Callable[[str, str], str] | None = None
    playbook: Callable[[str], Any] = lambda name: None  # a Playbook, or None if not installed
    templates: Callable[[], Sequence[Any]] = lambda: ()  # the starter kits, as Kit
    checklist: Callable[[Any], Sequence[Any]] = lambda kit: ()  # a Kit's Items, for this one
    real_money: Callable[[str], RealMoney | None] = lambda name: None
    # (name, account) -> what was done, in lines; raises ValueError
    set_account: Callable[[str, str], list[str]] | None = None
    account_choices: Callable[[], Sequence[str]] = lambda: ()  # paper and live refs to offer
    # name -> the account as its broker reports it; raises ValueError
    live_check: Callable[[str], LiveCheck] | None = None
    # (name, max order, orders a day, typed confirm) -> what happened; raises ValueError
    go_live: Callable[[str, str, str, str], str] | None = None
    stop_live: Callable[[str], str] | None = None  # name -> what happened
