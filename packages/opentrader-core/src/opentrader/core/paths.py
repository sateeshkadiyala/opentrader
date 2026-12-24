"""Where opentrader keeps its files: `OPENTRADER_HOME`, else ~/.opentrader.

Every path under it (the journal, risk.toml, the UI's login, the secrets file, chats) is built
from `home()`, so a server or a container can keep them all on one volume (`/data`).

A strategy is one way of trading: its own account, playbook, plugins, schedule and chats.
Its files live in `strategy_home()`. The strategy "main" is the home itself, so nothing moves
on disk for someone with one strategy; every other one is a folder,
~/.opentrader/strategies/NAME/. What all strategies share stays in `home()`: keys, risk.toml
(the guardrails), installed plugins and packs, your playbooks and watchlists, the journal
(each entry carries its strategy), the halt switch and logs.

The strategy a command works on is OPENTRADER_STRATEGY, else the one `opentrader strategy
use` picked (~/.opentrader/strategies/current), else main."""

from __future__ import annotations

import errno
import os
import re
import time
from pathlib import Path

# File modes such as 0600 mean something on Linux and macOS. Windows has none: a file in the
# user's own folder is kept from other accounts by the folder's ACL, and os.stat reports only
# whether it is read-only. So mode checks and mode reports apply only where modes do.
MODES_APPLY = os.name == "posix"


def home() -> Path:
    """Where opentrader keeps its files (env OPENTRADER_HOME, default ~/.opentrader)."""
    return Path(os.environ.get("OPENTRADER_HOME") or "~/.opentrader").expanduser()


MAIN = "main"  # the strategy that is the home itself
STRATEGY_ENV = "OPENTRADER_STRATEGY"
STRATEGIES_DIR = "strategies"
CURRENT_FILE = "current"  # strategies/current: the name `opentrader strategy use` picked
STRATEGY_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
RESERVED_NAMES = frozenset({MAIN, CURRENT_FILE, "all"})


class StrategyError(ValueError):
    """A strategy name that isn't one, or one that doesn't exist."""


def check_strategy_name(name: str) -> str:
    """`name` if it can name a strategy folder: lower case letters, digits and dashes."""
    if not STRATEGY_NAME.fullmatch(name):
        raise StrategyError(
            f"{name!r} can't name a strategy: use up to 40 lower case letters, digits and "
            "dashes, starting with a letter or digit (such as swing or options-wheel)"
        )
    return name


def strategies_dir() -> Path:
    return home() / STRATEGIES_DIR


def strategy_names() -> list[str]:
    """Every strategy: main first, then the folders under ~/.opentrader/strategies/."""
    found = []
    try:
        for path in sorted(strategies_dir().iterdir()):
            if path.is_dir() and not path.is_symlink() and STRATEGY_NAME.fullmatch(path.name):
                if path.name not in RESERVED_NAMES:
                    found.append(path.name)
    except OSError:
        pass
    return [MAIN, *found]


def strategy() -> str:
    """The strategy this command works on (see the module's notes)."""
    name = (os.environ.get(STRATEGY_ENV) or "").strip()
    if not name:
        try:
            name = (strategies_dir() / CURRENT_FILE).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            name = ""
    return name or MAIN


def strategy_home(name: str | None = None) -> Path:
    """Where a strategy keeps its own files: the home for main, else strategies/NAME/. An
    unknown or badly named strategy raises StrategyError rather than starting an empty one."""
    name = name or strategy()
    if name == MAIN:
        return home()
    check_strategy_name(name)
    if name in RESERVED_NAMES:
        raise StrategyError(f"{name!r} is reserved; pick another name")
    folder = strategies_dir() / name
    if not folder.is_dir() or folder.is_symlink():
        raise StrategyError(
            f"there is no strategy {name!r}; `opentrader strategy list` shows them, "
            f"`opentrader strategy new {name}` makes it"
        )
    return folder


def open_no_follow(path: str | os.PathLike[str]) -> int:
    """Open a file for reading, refusing a link (OSError) rather than following it. Windows
    has no O_NOFOLLOW, so there the link is looked for first."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow and os.path.islink(path):
        raise OSError(errno.ELOOP, "a link, not a file", str(path))
    return os.open(path, os.O_RDONLY | nofollow)


# Seconds replace_file keeps trying. Zero off Windows, where a replace never waits on readers.
REPLACE_WAIT = 2.0 if os.name == "nt" else 0.0


def replace_file(tmp: str | os.PathLike[str], path: str | os.PathLike[str]) -> None:
    """`os.replace(tmp, path)`: put a finished file in place in one step. Windows refuses with
    "Access is denied" while anything else (another thread, the UI, a virus scanner) has `path`
    open or is replacing it, which lasts a moment, so there it is tried again until
    REPLACE_WAIT is up. A path that really can't be written still raises PermissionError."""
    deadline = time.monotonic() + REPLACE_WAIT
    pause = 0.001
    while True:
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
        time.sleep(pause)
        pause = min(pause * 2, 0.05)
