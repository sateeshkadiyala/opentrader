"""What the web UI's strategy pages need from the rest of opentrader, as plain callables.

`opentrader ui` builds a StrategyPanel from the CLI's strategy commands (cli.strategies), so
the pages and the terminal make, copy and archive strategies the same way. A hosted
customer's UI gets one without `create` and `archive`: the operator does that.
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


@dataclass
class StrategyPanel:
    info: Callable[[str], StrategyInfo]
    accounts: Callable[[], Sequence[str]]  # paper accounts to offer a new strategy
    # (name, template, copy_from, account) -> what was done, in lines; raises ValueError
    create: Callable[[str, str | None, str | None, str | None], list[str]] | None = None
    archive: Callable[[str], str] | None = None
    # (playbook, posted form) -> what happened; raises ValueError
    save_rules: Callable[[str, Mapping[str, str]], str] | None = None
    playbook: Callable[[str], Any] = lambda name: None  # a Playbook, or None if not installed
    templates: Callable[[], Sequence[Any]] = lambda: ()  # the starter kits, as Kit
    checklist: Callable[[Any], Sequence[Any]] = lambda kit: ()  # a Kit's Items, for this one
