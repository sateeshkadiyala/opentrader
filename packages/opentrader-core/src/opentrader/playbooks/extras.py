"""Commands, watchlists and automations: three kinds of plain-text part, read from folders the
way skills and playbooks are (the built-in library, plugins, then `~/.opentrader`; later ones
replace earlier ones by name). None of them is code, and none can place an order: what they
start goes through the same agent, risk limits and approvals as anything you type.

A **command** is `commands/NAME.md`: front matter with a `description` (and optionally an
`args` hint and a `watchlist`), then the prompt. In chat, `/NAME words` sends that prompt with
`{args}` replaced by the words (or the words added at the end when the prompt has no
`{args}`), and `{watchlist}` by the watchlist's symbols.

A **watchlist** is `watchlists/NAME.toml`: a `description` and `symbols = ["AAPL", ...]`. The
agent reads it with the `get_watchlist` tool, and a command or a job can name one.

An **automation** is `automations/NAME.toml`: a job template (`description`, `at`, `days`,
`prompt`, and optionally `playbook` and `watchlist`). It does nothing until you add it with
`opentrader automations add NAME`, which writes a `[[jobs]]` entry into automation.toml,
marked with the plugin it came from. automation.toml stays the one file the loop reads.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import time
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any

from ..triggers.config import DAYS, days_words
from .loader import BUILTIN_DIR, NAME, PlaybookError, _plugin_folder, split_front_matter

COMMANDS = "commands"
WATCHLISTS = "watchlists"
AUTOMATIONS = "automations"
SUFFIX = {COMMANDS: ".md", WATCHLISTS: ".toml", AUTOMATIONS: ".toml"}
COMMAND_KEYS = {"description", "args", "watchlist"}
WATCHLIST_KEYS = {"description", "symbols"}
AUTOMATION_KEYS = {"description", "at", "days", "prompt", "playbook", "watchlist"}
MAX_PROMPT = 8000
MAX_SYMBOLS = 500
# a stock, an option contract (AAPL250117C00150000), a share class (BRK.B), a pair (BTC/USD)
SYMBOL = re.compile(r"[A-Z][A-Z0-9]{0,20}([./-][A-Z0-9]{1,10})?")
BUILTIN_PLUGIN = "starter"  # the shipped plugin the built-in library belongs to


class ExtraError(PlaybookError):
    pass


@dataclass(frozen=True)
class Watchlist:
    name: str
    description: str
    symbols: tuple[str, ...]
    path: Path
    source: str = "builtin"

    def line(self) -> str:
        return f"Watchlist {self.name}: {', '.join(self.symbols)}"


@dataclass(frozen=True)
class Command:
    name: str
    description: str
    prompt: str
    path: Path
    args: str = ""  # a hint such as "SYMBOL": the command needs words after it
    watchlist: str | None = None
    source: str = "builtin"

    def usage(self) -> str:
        return f"/{self.name} {self.args}".rstrip()


@dataclass(frozen=True)
class Automation:
    name: str
    description: str
    at: time
    prompt: str
    path: Path
    days: str = "market"
    playbook: str | None = None
    watchlist: str | None = None
    source: str = "builtin"
    plugin: str | None = None  # the plugin it came from; None when it is yours

    def when(self) -> str:
        return f"{self.at:%H:%M} New York, {days_words(self.days)}"


@dataclass
class Extras:
    commands: dict[str, Command] = field(default_factory=dict)
    watchlists: dict[str, Watchlist] = field(default_factory=dict)
    automations: dict[str, Automation] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def add_folder(self, root: Path, source: str, plugin: str | None = None) -> None:
        readers: list[tuple[str, Callable[[Path, str], Any], dict[str, Any]]] = [
            (COMMANDS, read_command, self.commands),
            (WATCHLISTS, read_watchlist, self.watchlists),
            (AUTOMATIONS, read_automation, self.automations),
        ]
        for kind, read, into in readers:
            folder = root / kind
            if not folder.is_dir():
                continue
            for path in sorted(folder.glob(f"*{SUFFIX[kind]}")):
                if path.name.startswith("."):
                    continue
                try:
                    part = read(path, source)
                except (ExtraError, OSError, UnicodeDecodeError, TypeError, ValueError) as exc:
                    self.errors.append(str(exc))
                    continue
                if isinstance(part, Automation):
                    part = replace(part, plugin=plugin)
                into[part.name] = part

    def drop(self, off: Callable[[str, str], object]) -> None:
        """Take out the parts whose plugin is off (`off(kind_dir, name)` names it)."""
        for kind, found in (
            (COMMANDS, self.commands),
            (WATCHLISTS, self.watchlists),
            (AUTOMATIONS, self.automations),
        ):
            for name in [n for n in found if off(kind, n)]:
                del found[name]

    def help(self) -> str:
        """Every command on this desk, one per line, for /help."""
        if not self.commands:
            return (
                "No commands on this desk; a pack can bring some, or add "
                "~/.opentrader/commands/NAME.md"
            )
        width = max(len(c.usage()) for c in self.commands.values())
        lines = [
            f"  {c.usage():<{width}}  {c.description}" for _, c in sorted(self.commands.items())
        ]
        return "commands:\n" + "\n".join(lines)

    def expand(self, text: str) -> str | None:
        """The prompt for chat text that starts with /NAME, or None when it isn't a command.
        Raises ExtraError, with what to type instead, for a command that doesn't fit."""
        if not text.startswith("/"):
            return None
        if text.strip().lower() in HELP_WORDS:
            raise CommandHelp(self.help())
        word, *rest = text[1:].split(maxsplit=1) or [""]
        name, args = word.lower(), (rest[0].strip() if rest else "")
        command = self.commands.get(name)
        if command is None:
            known = ", ".join(f"/{n}" for n in sorted(self.commands)) or "none"
            raise ExtraError(f"no command /{name} (yours: {known})")
        if command.args and not args:
            raise ExtraError(f"type it as {command.usage()}")
        prompt = command.prompt
        if "{args}" in prompt:
            prompt = prompt.replace("{args}", args)
        elif args:
            prompt = f"{prompt}\n\n{args}"
        if command.watchlist:
            listed = self.watchlists.get(command.watchlist)
            if listed is None:
                raise ExtraError(f"/{name} needs the {command.watchlist} watchlist, which is off")
            if "{watchlist}" in prompt:
                prompt = prompt.replace("{watchlist}", ", ".join(listed.symbols))
            else:
                prompt = f"{prompt}\n\n{listed.line()}"
        return prompt[:MAX_PROMPT]


def load_extras(
    home: Path | None = None,
    *,
    eps: Iterable[EntryPoint] | None = None,
    builtin: str | None = BUILTIN_PLUGIN,
    plugin_of: Callable[[EntryPoint], str | None] = lambda ep: None,
    pack_of: Callable[[str, str], str | None] = lambda kind, name: None,
) -> Extras:
    """The built-in ones (`builtin` is the plugin they belong to; None when it is off), each
    plugin's from the entry points, then yours. `pack_of(kind_dir, name)` names the pack that
    installed one of yours, so an automation added from it is marked with that pack."""
    extras = Extras()
    if builtin:
        extras.add_folder(BUILTIN_DIR, "builtin", builtin)
    for ep in eps or ():
        try:
            extras.add_folder(_plugin_folder(ep), f"plugin {ep.name}", plugin_of(ep))
        except Exception as exc:  # one broken plugin must not break the rest
            extras.errors.append(f"plugin {ep.name}: {type(exc).__name__}: {exc}")
    if home is not None:
        before = dict(extras.automations)
        extras.add_folder(home, "yours")
        for name, auto in extras.automations.items():
            if auto is not before.get(name):
                extras.automations[name] = replace(auto, plugin=pack_of(AUTOMATIONS, name))
    return extras


HELP_WORDS = ("/", "/help", "/commands")
RESERVED_COMMANDS = ("help", "commands")


class CommandHelp(ExtraError):
    """Not an error: /help, whose text is the list of commands."""


def read_command(path: Path, source: str = "builtin") -> Command:
    try:
        meta, body = split_front_matter(path.read_text(encoding="utf-8"), path)
    except PlaybookError as exc:
        raise ExtraError(str(exc)) from None
    _keys(meta, COMMAND_KEYS, path)
    if path.stem in RESERVED_COMMANDS:
        raise ExtraError(f"{path}: /{path.stem} is opentrader's own; name the file something else")
    args = _opt_text(meta, "args", path) or ""
    if not body:
        raise ExtraError(f"{path}: the prompt after the front matter is empty")
    if len(body) > MAX_PROMPT:
        raise ExtraError(f"{path}: the prompt is over {MAX_PROMPT} characters")
    return Command(
        _file_name(path),
        _desc(meta, path),
        body,
        path,
        args,
        _opt_name(meta, "watchlist", path),
        source,
    )


def read_watchlist(path: Path, source: str = "builtin") -> Watchlist:
    meta = _toml(path)
    _keys(meta, WATCHLIST_KEYS, path)
    raw = meta.get("symbols")
    if not isinstance(raw, list) or not raw or not all(isinstance(s, str) for s in raw):
        raise ExtraError(f'{path}: symbols must be a list, such as ["AAPL", "MSFT"]')
    if len(raw) > MAX_SYMBOLS:
        raise ExtraError(f"{path}: at most {MAX_SYMBOLS} symbols")
    symbols: list[str] = []
    for s in raw:
        symbol = s.strip().upper()
        if not SYMBOL.fullmatch(symbol):
            raise ExtraError(f"{path}: {s[:40]!r} isn't a symbol")
        if symbol not in symbols:
            symbols.append(symbol)
    description = meta.get("description", "")
    if not isinstance(description, str):
        raise ExtraError(f"{path}: description must be text")
    return Watchlist(_file_name(path), description.strip(), tuple(symbols), path, source)


def read_automation(path: Path, source: str = "builtin") -> Automation:
    meta = _toml(path)
    _keys(meta, AUTOMATION_KEYS, path)
    prompt = meta.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ExtraError(f"{path}: needs a prompt")
    if len(prompt) > MAX_PROMPT:
        raise ExtraError(f"{path}: the prompt is over {MAX_PROMPT} characters")
    try:
        at = parse_at(meta.get("at"))
    except ValueError as exc:
        raise ExtraError(f"{path}: {exc}") from None
    days = meta.get("days", "market")
    if days not in DAYS:
        raise ExtraError(
            f"{path}: days must be market, weekdays, daily, or a weekday such as fridays"
        )
    return Automation(
        _file_name(path),
        _desc(meta, path),
        at,
        prompt.strip(),
        path,
        days,
        _opt_name(meta, "playbook", path),
        _opt_name(meta, "watchlist", path),
        source,
    )


def parse_at(value: Any) -> time:
    try:
        at = time.fromisoformat(str(value or ""))
    except ValueError:
        raise ValueError("at must be HH:MM, New York time") from None
    if at.second or at.microsecond or at.tzinfo:
        raise ValueError("at must be HH:MM, New York time")
    return at


def _toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ExtraError(f"{path}: {exc}") from None


def _file_name(path: Path) -> str:
    if not NAME.fullmatch(path.stem):
        raise ExtraError(f"{path}: the name must be lowercase letters, digits and -")
    return path.stem


def _keys(meta: Mapping[str, Any], allowed: set[str], path: Path) -> None:
    unknown = set(meta) - allowed
    if unknown:
        raise ExtraError(f"{path}: unknown settings {', '.join(sorted(map(str, unknown)))}")


def _desc(meta: Mapping[str, Any], path: Path) -> str:
    description = meta.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ExtraError(f"{path}: needs a description")
    return description.strip()


def _opt_text(meta: Mapping[str, Any], key: str, path: Path) -> str | None:
    value = meta.get(key)
    if value is not None and not isinstance(value, str):
        raise ExtraError(f"{path}: {key} must be text")
    return value.strip() if value else None


def _opt_name(meta: Mapping[str, Any], key: str, path: Path) -> str | None:
    value = _opt_text(meta, key, path)
    if value is not None and not NAME.fullmatch(value):
        raise ExtraError(f"{path}: {key} {value!r} must be lowercase letters, digits and -")
    return value
