"""Teams: a lead trader and the specialists it can consult, read from TOML files.

A team has a **lead trader**, the agent the user talks to and the only one that can propose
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
`teams/`), then `~/.opentrader/teams/NAME.toml`.

Teams used to be called desks; the word now means the workspace. A `desks/` folder is still
read (before `teams/`, so a file in `teams/` wins), and `swing-desk` still finds `swing-team`.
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

BUILTIN_TEAMS = BUILTIN_DIR / "teams"
# the folder names a team file may sit in, oldest first: a later one wins
FOLDERS = ("desks", "teams")
# names teams had when they were desks
RENAMED = {"swing-desk": "swing-team"}
TEAM_KEYS = {"description", "playbook", "model", "roles"}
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


class TeamError(ValueError):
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
class TeamConfig:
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
        """Every model the team calls when the lead runs on `lead`, the lead's first."""
        lead = self.model or lead
        return list(dict.fromkeys([lead, *(r.model or lead for r in self.roles)]))


def _model(value: Any, where: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not MODEL.match(value.strip()):
        raise TeamError(f"{where}: model must be provider:name, such as ollama:qwen3.5")
    return value.strip()


def _role(name: str, raw: Any, where: Path) -> Role:
    at = f"{where}: [roles.{name}]"
    if not ROLE_NAME.fullmatch(name):
        raise TeamError(f"{at}: a role's name must be lowercase letters, digits and _")
    if not isinstance(raw, Mapping):
        raise TeamError(f"{at} must be a table")
    unknown = set(raw) - ROLE_KEYS
    if unknown:
        raise TeamError(f"{at}: unknown keys {', '.join(sorted(unknown))}")
    instructions = raw.get("instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        raise TeamError(f"{at}: needs instructions, the specialist's persona")
    if len(instructions) > MAX_INSTRUCTIONS:
        raise TeamError(f"{at}: instructions are over {MAX_INSTRUCTIONS} characters")
    description = raw.get("description", "")
    if not isinstance(description, str):
        raise TeamError(f"{at}: description must be text")
    tools = raw.get("tools")
    if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
        raise TeamError(f'{at}: tools must be a list of tool names, such as ["get_quote"]')
    for tool in tools:
        if tool in ORDER_TOOLS or tool.startswith(ORDER_WORDS):
            raise TeamError(
                f"{at}: {tool} can place, change or cancel orders; only the lead trader "
                "proposes orders, so a specialist can't have it"
            )
        if tool.startswith("ask_"):
            raise TeamError(f"{at}: {tool} consults another role; specialists can't")
        if "__" in tool:
            raise TeamError(
                f"{at}: {tool} is an MCP tool; specialists only get opentrader's own "
                "read-only tools"
            )
        if tool not in READ_ONLY_TOOLS:
            raise TeamError(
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


def read_team(path: Path, source: str = "builtin") -> TeamConfig:
    """One team file. A bad file raises TeamError naming the file and what is wrong."""
    name = path.stem
    if not NAME.fullmatch(name):
        raise TeamError(f"{path}: the file name {name!r} must be lowercase letters, digits and -")
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise TeamError(f"{path}: not valid TOML: {exc}") from None
    except UnicodeDecodeError:
        raise TeamError(f"{path}: not valid TOML: save it as UTF-8") from None
    unknown = set(data) - TEAM_KEYS
    if unknown:
        raise TeamError(f"{path}: unknown keys {', '.join(sorted(unknown))}")
    description = data.get("description")
    if not isinstance(description, str) or not description.strip():
        raise TeamError(f"{path}: needs a description")
    playbook = data.get("playbook")
    if playbook is not None and (not isinstance(playbook, str) or not NAME.fullmatch(playbook)):
        raise TeamError(f'{path}: playbook must be a playbook\'s name, such as "swing"')
    roles = data.get("roles")
    if not isinstance(roles, Mapping) or not roles:
        raise TeamError(f"{path}: needs at least one specialist, as a [roles.NAME] table")
    if len(roles) > MAX_ROLES:
        raise TeamError(f"{path}: at most {MAX_ROLES} roles")
    return TeamConfig(
        name=name,
        description=" ".join(description.split()),
        roles=tuple(_role(n, r, path) for n, r in roles.items()),
        path=path,
        playbook=playbook or None,
        model=_model(data.get("model"), str(path)),
        source=source,
    )


@dataclass
class TeamLibrary:
    """Every team found, by name, and the files that couldn't be read."""

    teams: dict[str, TeamConfig] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    broken: dict[str, str] = field(default_factory=dict)  # team name: why its file failed

    def add_folder(self, root: Path, source: str) -> None:
        if not root.is_dir():
            return
        for path in sorted(root.glob("*.toml")):
            try:
                team = read_team(path, source)
            except (OSError, TeamError) as exc:
                self.errors.append(str(exc))
                # a broken copy of an earlier team hides it: falling back would quietly run
                # the earlier one's models and tools in place of the ones this file meant
                self.teams.pop(path.stem, None)
                self.broken[path.stem] = str(exc)
                continue
            self.teams[team.name] = team
            self.broken.pop(team.name, None)

    def get(self, name: str) -> TeamConfig:
        if name not in self.teams and name not in self.broken:
            name = RENAMED.get(name, name)
        try:
            return self.teams[name]
        except KeyError:
            known = ", ".join(sorted(self.teams)) or "none"
            if name in self.broken:  # the file is there but broken: say why, not "unknown"
                raise TeamError(self.broken[name]) from None
            raise TeamError(f"unknown team {name!r} (installed: {known})") from None


def load_teams(
    home: Path | None = None, *, eps: Iterable[EntryPoint] | None = None, builtin: bool = True
) -> TeamLibrary:
    library = TeamLibrary()
    if builtin:
        library.add_folder(BUILTIN_TEAMS, "builtin")
    for ep in entry_points(group=ENTRY_POINT_GROUP) if eps is None else eps:
        try:
            for folder in FOLDERS:
                library.add_folder(_plugin_folder(ep) / folder, f"plugin {ep.name}")
        except Exception as exc:  # one broken plugin must not break the rest
            log.warning("failed to load teams from %s: %s", ep.name, exc)
            library.errors.append(f"plugin {ep.name}: {type(exc).__name__}: {exc}")
    if home is not None:
        for folder in FOLDERS:
            library.add_folder(home / folder, "yours")
    return library
