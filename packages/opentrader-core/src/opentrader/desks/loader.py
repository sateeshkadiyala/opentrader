"""Desks: a small team of agents, read from TOML files.

A desk has a **lead trader**, the agent the user talks to and the only one that can propose
orders, and one or more **specialists** the lead can consult. Each specialist (a role) has its
own model, its own instructions, and an allow-list of read-only tools:

```toml
description = "Swing trades with a researcher and a risk manager"
playbook = "swing"                  # optional: applied as --playbook is; it only tightens risk
model = "anthropic:claude-sonnet-5-5"  # optional: the lead's model (else the session's)

[roles.researcher]
model = "openai:gpt-5-mini"         # optional: else the lead's model
description = "Charts, levels and backtests"  # optional: what the lead is told it's for
instructions = "You research one idea at a time ..."
tools = ["get_quote", "get_bars", "backtest"]
```

A role's tools come only from READ_ONLY_TOOLS. Naming a tool that can place, change or
cancel an order, another role's ask_ tool, or an MCP tool is a load error, so a bad file never
reaches a session.

Files are read in order, later ones replacing earlier ones by name: the built-in library
(next to the built-in playbooks), then plugins (the playbooks' entry point group, each folder's
`desks/`), then `~/.opentrader/desks/NAME.toml`.
"""

from __future__ import annotations

import logging
import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from importlib.metadata import EntryPoint, entry_points
from pathlib import Path
from typing import Any

from ..governance.tools import GATE_APPROVED
from ..playbooks.loader import BUILTIN_DIR, ENTRY_POINT_GROUP, NAME, _plugin_folder

log = logging.getLogger(__name__)

BUILTIN_DESKS = BUILTIN_DIR / "desks"
DESK_KEYS = {"description", "playbook", "model", "roles"}
ROLE_KEYS = {"model", "description", "instructions", "tools"}
ROLE_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")  # it becomes a tool name: ask_<role>
MODEL = re.compile(r"^[\w.-]+:[\w.:/@-]{1,100}$")
MAX_ROLES = 6
MAX_INSTRUCTIONS = 8000

# What a specialist may be given: tools that read or compute and change nothing.
READ_ONLY_TOOLS = frozenset(
    {
        "get_quote",
        "get_bars",
        "get_option_expirations",
        "get_option_chain",
        "get_account",
        "get_positions",
        "get_orders",
        "get_risk_limits",
        "get_trade_results",
        "get_challenge",
        "position_size",
        "risk_reward",
        "backtest",
        "load_skill",
        "read_skill_file",
    }
)
# Named here so the error says why, rather than just "not a read-only tool".
ORDER_TOOLS = GATE_APPROVED | {"cancel_order"}
ORDER_WORDS = ("propose", "cancel", "close", "place", "submit", "replace")


class DeskError(ValueError):
    pass


@dataclass(frozen=True)
class Role:
    name: str
    instructions: str
    tools: tuple[str, ...]
    model: str | None = None  # None: the lead's model
    description: str = ""

    @property
    def tool_name(self) -> str:
        return f"ask_{self.name}"

    def summary(self) -> str:
        """What the lead is told the role is for: its description, else the first sentence
        of its instructions."""
        if self.description:
            return self.description
        first = " ".join(self.instructions.split())
        cut = re.split(r"(?<=[.!?])\s", first, maxsplit=1)[0]
        return cut if len(cut) <= 160 else cut[:157].rstrip() + "..."


@dataclass(frozen=True)
class DeskConfig:
    name: str
    description: str
    roles: tuple[Role, ...]
    path: Path
    playbook: str | None = None
    model: str | None = None
    source: str = "builtin"

    def role(self, name: str) -> Role | None:
        return next((r for r in self.roles if r.name == name), None)

    def models(self, lead: str) -> list[str]:
        """Every model the desk calls when the lead runs on `lead`, the lead's first."""
        lead = self.model or lead
        return list(dict.fromkeys([lead, *(r.model or lead for r in self.roles)]))


def _model(value: Any, where: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not MODEL.match(value.strip()):
        raise DeskError(f"{where}: model must be provider:name, such as ollama:qwen3.5")
    return value.strip()


def _role(name: str, raw: Any, where: Path) -> Role:
    at = f"{where}: [roles.{name}]"
    if not ROLE_NAME.fullmatch(name):
        raise DeskError(f"{at}: a role's name must be lowercase letters, digits and _")
    if not isinstance(raw, Mapping):
        raise DeskError(f"{at} must be a table")
    unknown = set(raw) - ROLE_KEYS
    if unknown:
        raise DeskError(f"{at}: unknown keys {', '.join(sorted(unknown))}")
    instructions = raw.get("instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        raise DeskError(f"{at}: needs instructions, the specialist's persona")
    if len(instructions) > MAX_INSTRUCTIONS:
        raise DeskError(f"{at}: instructions are over {MAX_INSTRUCTIONS} characters")
    description = raw.get("description", "")
    if not isinstance(description, str):
        raise DeskError(f"{at}: description must be text")
    tools = raw.get("tools")
    if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
        raise DeskError(f'{at}: tools must be a list of tool names, such as ["get_quote"]')
    for tool in tools:
        if tool in ORDER_TOOLS or tool.startswith(ORDER_WORDS):
            raise DeskError(
                f"{at}: {tool} can place, change or cancel orders; only the lead trader "
                "proposes orders, so a specialist can't have it"
            )
        if tool.startswith("ask_"):
            raise DeskError(f"{at}: {tool} consults another role; specialists can't")
        if "__" in tool:
            raise DeskError(
                f"{at}: {tool} is an MCP tool; specialists only get opentrader's own "
                "read-only tools"
            )
        if tool not in READ_ONLY_TOOLS:
            raise DeskError(
                f"{at}: {tool!r} isn't a read-only tool a specialist can have (they are: "
                + ", ".join(sorted(READ_ONLY_TOOLS))
                + ")"
            )
    return Role(
        name,
        instructions.strip(),
        tuple(dict.fromkeys(tools)),
        _model(raw.get("model"), at),
        " ".join(description.split()),
    )


def read_desk(path: Path, source: str = "builtin") -> DeskConfig:
    """One desk file. A bad file raises DeskError naming the file and what is wrong."""
    name = path.stem
    if not NAME.fullmatch(name):
        raise DeskError(f"{path}: the file name {name!r} must be lowercase letters, digits and -")
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise DeskError(f"{path}: not valid TOML: {exc}") from None
    except UnicodeDecodeError:
        raise DeskError(f"{path}: not valid TOML: save it as UTF-8") from None
    unknown = set(data) - DESK_KEYS
    if unknown:
        raise DeskError(f"{path}: unknown keys {', '.join(sorted(unknown))}")
    description = data.get("description")
    if not isinstance(description, str) or not description.strip():
        raise DeskError(f"{path}: needs a description")
    playbook = data.get("playbook")
    if playbook is not None and (not isinstance(playbook, str) or not NAME.fullmatch(playbook)):
        raise DeskError(f'{path}: playbook must be a playbook\'s name, such as "swing"')
    roles = data.get("roles")
    if not isinstance(roles, Mapping) or not roles:
        raise DeskError(f"{path}: needs at least one specialist, as a [roles.NAME] table")
    if len(roles) > MAX_ROLES:
        raise DeskError(f"{path}: at most {MAX_ROLES} roles")
    return DeskConfig(
        name=name,
        description=" ".join(description.split()),
        roles=tuple(_role(n, r, path) for n, r in roles.items()),
        path=path,
        playbook=playbook or None,
        model=_model(data.get("model"), str(path)),
        source=source,
    )


@dataclass
class DeskLibrary:
    """Every desk found, by name, and the files that couldn't be read."""

    desks: dict[str, DeskConfig] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    broken: dict[str, str] = field(default_factory=dict)  # desk name: why its file failed

    def add_folder(self, root: Path, source: str) -> None:
        if not root.is_dir():
            return
        for path in sorted(root.glob("*.toml")):
            try:
                desk = read_desk(path, source)
            except (OSError, DeskError) as exc:
                self.errors.append(str(exc))
                # a broken copy of an earlier desk hides it: falling back would quietly run
                # the earlier one's models and tools in place of the ones this file meant
                self.desks.pop(path.stem, None)
                self.broken[path.stem] = str(exc)
                continue
            self.desks[desk.name] = desk
            self.broken.pop(desk.name, None)

    def get(self, name: str) -> DeskConfig:
        try:
            return self.desks[name]
        except KeyError:
            known = ", ".join(sorted(self.desks)) or "none"
            if name in self.broken:  # the file is there but broken: say why, not "unknown"
                raise DeskError(self.broken[name]) from None
            raise DeskError(f"unknown desk {name!r} (installed: {known})") from None


def load_desks(home: Path | None = None, *, eps: Iterable[EntryPoint] | None = None) -> DeskLibrary:
    library = DeskLibrary()
    library.add_folder(BUILTIN_DESKS, "builtin")
    for ep in entry_points(group=ENTRY_POINT_GROUP) if eps is None else eps:
        try:
            library.add_folder(_plugin_folder(ep) / "desks", f"plugin {ep.name}")
        except Exception as exc:  # one broken plugin must not break the rest
            log.warning("failed to load desks from %s: %s", ep.name, exc)
            library.errors.append(f"plugin {ep.name}: {type(exc).__name__}: {exc}")
    if home is not None:
        library.add_folder(home / "desks", "yours")
    return library
