"""`opentrader strategy`: the strategies on this computer, making one, and picking the one
commands work on.

A strategy is one way of trading, with its own account, playbook, plugins, schedule and
chats (see core.paths). `main` is the opentrader home as it always was; `strategy new NAME`
makes ~/.opentrader/strategies/NAME/, on the built-in paper account until a template, a
copy of another strategy or `opentrader kits use` gives it another. What every strategy
shares (keys, risk.toml, the journal, installed plugins) stays where it is, so a new
strategy can never loosen a limit. A new strategy always starts on paper money: a copy of a
strategy on a real-money account gets the built-in paper account instead.

`strategy account NAME REF` moves a strategy to another account, a real-money one too: that
alone trades nothing real, since its orders stay blocked until real money is turned on for
that strategy (`opentrader live enable REF --strategy NAME`, or its page).

`strategy archive NAME` moves a strategy's folder to strategies/.archived/, out of every
list, and turns real money off for it; its trades stay in the journal. Main can't be
archived. A new strategy never inherits real money from an archived one of the same name.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..core.paths import (
    CURRENT_FILE,
    MAIN,
    RESERVED_NAMES,
    STRATEGY_ENV,
    StrategyError,
    check_strategy_name,
    strategies_dir,
    strategy,
    strategy_home,
    strategy_names,
)
from ..firstrun import FILLED, SETTING_ENV, settings_of
from ..plugins.desk import DeskFileError, desk_lock, read_desk, write_desk
from ..triggers.config import AutomationConfig
from .common import DEFAULT_BROKER

if TYPE_CHECKING:
    from ..surfaces.strategy_ui import StrategyInfo


def strategy_command(args: argparse.Namespace) -> int:
    what = getattr(args, "strategy_command", None) or "list"
    try:
        if what == "new":
            return new_strategy(
                args.name,
                args.template,
                args.use,
                copy_from=getattr(args, "copy", None),
                account=getattr(args, "account", None),
                journal_path=getattr(args, "journal", None),
            )
        if what == "archive":
            print(archive_strategy(args.name, getattr(args, "journal", None)))
            return 0
        if what == "account":
            for line in set_account(args.name, args.ref, getattr(args, "journal", None)):
                print(line)
            return 0
        if what == "use":
            return use_strategy(args.name)
        if what == "show":
            return show_strategy(args.name or strategy())
        return list_strategies()
    except StrategyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


@contextlib.contextmanager
def working_on(name: str) -> Iterator[None]:
    """Run the body as if the command were for strategy `name`: the defaults the current
    strategy's settings filled in are taken out (the person's own variables stay), and all
    of it is put back after."""
    saved = {var: os.environ.get(var) for var in (STRATEGY_ENV, *SETTING_ENV.values())}
    filled = dict(FILLED)
    for var in SETTING_ENV.values():
        if var in FILLED and os.environ.get(var) == FILLED[var]:
            os.environ.pop(var)  # the last strategy's default, not the person's own
            FILLED.pop(var)
    os.environ[STRATEGY_ENV] = name
    try:
        yield
    finally:
        for var, value in saved.items():
            if value is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = value
        FILLED.clear()
        FILLED.update(filled)


def summary(name: str) -> dict[str, str]:
    """A strategy's account, playbook and kit, as its settings say."""
    settings = settings_of(name)
    out = {}
    for key in ("broker", "playbook", "kit"):
        value = settings.get(key)
        out[key] = value if isinstance(value, str) and value else ""
    out["broker"] = out["broker"] or DEFAULT_BROKER
    return out


def automation_file(name: str) -> Path:
    """Strategy `name`'s automation.toml (OPENTRADER_AUTOMATION for the current one, when
    set)."""
    if os.environ.get("OPENTRADER_AUTOMATION") and name == strategy():
        return Path(os.environ["OPENTRADER_AUTOMATION"]).expanduser()
    return strategy_home(name) / "automation.toml"


def _jobs(name: str) -> AutomationConfig | None:
    path = automation_file(name)
    try:
        return AutomationConfig.load(path)
    except (ValueError, OSError):
        return None


def strategy_info(name: str) -> StrategyInfo:
    """What the strategy page shows of strategy `name`, from its files."""
    from ..backtest.strategies import STRATEGIES
    from ..surfaces.strategy_ui import Job, StrategyInfo
    from ..triggers.config import days_words

    folder = strategy_home(name)
    info = summary(name)
    problems = []
    plugins: tuple[str, ...] | None = None
    try:
        desk = read_desk(folder)
        plugins = None if desk.plugins is None else tuple(sorted(desk.plugins))
    except DeskFileError as exc:
        problems.append(str(exc))
    config = _jobs(name)
    if config is None:
        problems.append("automation.toml can't be read; `opentrader doctor` says why")
        config = AutomationConfig()
    jobs = tuple(
        Job(j.name, f"{j.at:%H:%M} New York, {days_words(j.days)}", j.automation or "")
        for j in config.jobs
    )
    lists = tuple(
        dict.fromkeys(
            [j.watchlist for j in config.jobs if j.watchlist]
            + [s.watchlist for s in config.scans if s.watchlist]
            + [n.watchlist for n in config.news if n.watchlist]
        )
    )
    return StrategyInfo(
        name,
        info["broker"],
        info["playbook"],
        info["kit"],
        plugins,
        jobs,
        tuple(dict.fromkeys(src.ref for src in config.sources)),
        len(config.notifiers),
        lists,
        tuple(problems),
        config.filter,
        tuple(
            f"{src.ref}: {'; '.join(src.filter.describe())}"
            for src in config.sources
            if not src.filter.empty
        ),
        scans=config.scans,
        news=config.news,
        rules=tuple((n, cls.summary) for n, cls in STRATEGIES.items()),
    )


def list_strategies() -> int:
    current = strategy()
    for name in strategy_names():
        info = summary(name)
        mark = "*" if name == current else " "
        parts = [f"account {info['broker']}"]
        if info["playbook"]:
            parts.append(f"{info['playbook']} playbook")
        if info["kit"]:
            parts.append(f"from {info['kit']}")
        print(f"{mark} {name:<16} {', '.join(parts)}")
    if os.environ.get(STRATEGY_ENV):
        print(f"\n{STRATEGY_ENV}={os.environ[STRATEGY_ENV]} picks the strategy for this shell")
    print("\n* the one commands work on; `opentrader strategy use NAME` picks another")
    return 0


def show_strategy(name: str) -> int:
    folder = strategy_home(name)
    info = summary(name)
    print(f"{name}{' (the one commands work on)' if name == strategy() else ''}")
    print(f"  folder:   {folder}")
    print(f"  account:  {info['broker']}")
    print(f"  playbook: {info['playbook'] or 'the default'}")
    if info["kit"]:
        print(f"  started from the {info['kit']} kit (`opentrader kits show {info['kit']}`)")
    try:
        desk = read_desk(folder)
    except DeskFileError as exc:
        print(f"  plugins:  {exc}")
    else:
        if desk.plugins is None:
            print("  plugins:  every installed plugin is on")
        else:
            print(f"  plugins:  {', '.join(sorted(desk.plugins)) or 'none'}")
    config = _jobs(name)
    if config is None:
        print("  schedule: automation.toml can't be read; `opentrader doctor` says why")
    else:
        jobs = ", ".join(j.name for j in config.jobs) or "none"
        sources = ", ".join(s.ref for s in config.sources) or "none"
        print(f"  jobs:     {jobs}")
        print(f"  sources:  {sources}")
    return 0


COPIED = ("settings.toml", "desk.toml", "automation.toml")  # what a copy takes; not chats
ARCHIVE_DIR = ".archived"  # under strategies/: a dot name is never a strategy


def new_strategy(
    name: str,
    template: str | None,
    use: bool,
    copy_from: str | None = None,
    account: str | None = None,
    journal_path: str | None = None,
) -> int:
    for line in make_strategy(name, template, copy_from, account, journal_path):
        print(line)
    if use:
        return use_strategy(name)
    print(f"  work on it with `opentrader strategy use {name}` or `--strategy {name}`")
    return 0


def make_strategy(
    name: str,
    template: str | None = None,
    copy_from: str | None = None,
    account: str | None = None,
    journal_path: str | None = None,
) -> list[str]:
    """Make strategy `name`, from a starter kit (`template`), a copy of another strategy's
    settings, plugins and schedule (`copy_from`), or empty; `account` puts it on that paper
    account. Returns what was done, in lines. Raises StrategyError, and changes nothing
    when the name, the template, the copy or the account is wrong."""
    from ..governance.live import is_live_ref

    check_strategy_name(name)
    if name in RESERVED_NAMES:
        raise StrategyError(f"{name!r} is reserved; pick another name")
    if template and copy_from:
        raise StrategyError("start from a template or a copy, not both")
    folder = strategies_dir() / name
    if folder.exists() or folder.is_symlink():
        raise StrategyError(f"there is already a strategy {name!r} ({folder})")
    if template:
        from .kits import kits

        if template not in kits():
            known = ", ".join(kits()) or "none"
            raise StrategyError(f"no template called {template}; the templates are {known}")
    source = strategy_home(copy_from) if copy_from else None  # says when there's none
    if account:
        account = _account(account)
        if is_live_ref(account):
            raise StrategyError(
                f"{account} is a real-money account; a new strategy starts on paper money, "
                "and real money is turned on later, on purpose"
            )
    strategies_dir().mkdir(parents=True, exist_ok=True)
    folder.mkdir(mode=0o700)
    lines = [f"made the strategy {name} in {folder}"]
    if live_off(name, journal_path):  # a strategy of this name before, archived or deleted by hand
        lines.append("  real money was on for an earlier strategy of this name: now off")
    if source is not None:
        for file in COPIED:
            if (source / file).is_file() and not (source / file).is_symlink():
                shutil.copyfile(source / file, folder / file)
        if copy_from == MAIN:
            # main's settings.toml also holds what every strategy shares: keep only its own
            own = {k: v for k, v in settings_of(MAIN).items() if k in ("kit", "broker", "playbook")}
            (folder / "settings.toml").unlink(missing_ok=True)
            if own:
                _write_own(name, own)
        copied = summary(name)
        if is_live_ref(copied["broker"]):
            _write_own(name, {"broker": DEFAULT_BROKER})
            lines.append(
                f"  {copy_from} trades real money; this copy is on {DEFAULT_BROKER} (paper money)"
            )
        lines.append(f"  copied {copy_from}'s rules, plugins, sources and schedule")
    else:
        # the same plugins on as main has, so a plugin main turned off stays off
        try:
            desk = read_desk(strategy_home(MAIN))
        except DeskFileError as exc:
            lines.append(f"warning: {exc}; every installed plugin starts on")
            desk = read_desk(None)
        if desk.plugins is not None:
            with desk_lock(folder):
                write_desk(folder, desk, [])
    if template:
        from ..kits import KitError
        from .kits import use_kit

        with working_on(name):
            try:
                lines += [f"  {line}" for line in use_kit(template, set_env=False)]
            except KitError as exc:
                lines.append(f"warning: the {template} template wasn't set up: {exc}")
    if account:
        _write_own(name, {"broker": account})
        lines.append(f"  account {account}")
    elif not template and source is None:
        lines.append(
            f"  account {DEFAULT_BROKER} (paper money); `opentrader kits use KIT` sets one up"
        )
    lines.append("  it shares your keys, risk.toml and journal with every other strategy")
    return lines


def _account(text: str) -> str:
    from ..connectors import ConnectorRef

    try:
        return str(ConnectorRef.parse(text.strip()))
    except ValueError as exc:
        raise StrategyError(f"{text!r} isn't an account: {exc}") from None


def _write_own(name: str, changes: dict[str, Any]) -> None:
    from ..firstrun import update_settings

    with working_on(name):
        update_settings(None, **changes)


def _journal_file(journal_path: str | None) -> str | None:
    """The journal real money is turned on in: `journal_path`, else the default one, when
    it exists."""
    if journal_path and journal_path != ":memory:":
        return journal_path
    from .parser import defaults

    default = defaults()[2]
    return default if Path(default).is_file() else None


def live_off(name: str, journal_path: str | None = None) -> list[str]:
    """Turn real money off for strategy `name` on every account. Returns the accounts it
    was on for."""
    from ..governance.live import LiveAccounts
    from ..journal import Journal

    path = _journal_file(journal_path)
    if path is None:
        return []
    live = LiveAccounts(Journal(path, strategy=name))
    refs = [a.account_ref for a in live.all() if a.strategy == name]
    for ref in refs:
        live.disable(ref, strategy=name)
    return refs


def set_account(name: str, ref: str, journal_path: str | None = None) -> list[str]:
    """Put strategy `name` on account `ref`. Moving to a real-money account trades nothing
    real until real money is turned on for this strategy; moving off one turns it off."""
    from ..governance.live import LiveAccounts, is_live_ref
    from ..journal import Journal

    strategy_home(name)  # says when there's no such strategy
    ref = _account(ref)
    old = summary(name)["broker"]
    _write_own(name, {"broker": ref})
    lines = [f"{name} now trades on {ref}"]
    if old != ref and is_live_ref(old):
        path = _journal_file(journal_path)
        if path is not None and LiveAccounts(Journal(path, strategy=name)).disable(
            old, strategy=name
        ):
            lines.append(f"  real money is off for {name} on {old}")
    if is_live_ref(ref):
        lines.append(
            "  a real-money account: its orders stay blocked until you turn real money on for "
            f"this strategy, with `opentrader live enable {ref} --strategy {name}` or its page"
        )
    return lines


def archive_strategy(name: str, journal_path: str | None = None) -> str:
    """Move strategy `name` out of the way, to strategies/.archived/NAME-DATE, and turn
    real money off for it. Its trades stay in the journal. Main can't be archived; an
    archived current strategy hands over to main."""
    if name == MAIN:
        raise StrategyError("main is the opentrader home itself and can't be archived")
    folder = strategy_home(name)
    shelf = strategies_dir() / ARCHIVE_DIR
    shelf.mkdir(mode=0o700, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    target = shelf / f"{name}-{stamp}"
    folder.rename(target)
    current = strategies_dir() / CURRENT_FILE
    try:
        picked = current.read_text(encoding="utf-8").strip()
    except OSError:
        picked = ""
    if picked == name:
        current.unlink(missing_ok=True)
    said = f"archived {name} to {target}; its trades stay in Results"
    refs = live_off(name, journal_path)
    if refs:
        said += f"; real money is off for it on {', '.join(refs)}"
    return said


def use_strategy(name: str) -> int:
    strategy_home(name)  # says when there's no such strategy
    current = strategies_dir() / CURRENT_FILE
    if name == MAIN:
        current.unlink(missing_ok=True)
    else:
        current.write_text(name + "\n", encoding="utf-8")
    print(f"commands now work on the strategy {name}")
    if os.environ.get(STRATEGY_ENV) and os.environ[STRATEGY_ENV] != name:
        print(
            f"note: {STRATEGY_ENV}={os.environ[STRATEGY_ENV]} is set in this shell and wins "
            "until you unset it"
        )
    return 0
