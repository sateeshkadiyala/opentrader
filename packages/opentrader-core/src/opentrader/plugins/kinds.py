"""Part kinds: the things a plugin can bring, each described once.

A kind says what a part of it is called, whether it is code, and what it lets opentrader do,
in words a trader reads before turning it on. Every surface (`opentrader plugins`, the
Marketplace, doctor) shows parts through these, so a new kind is one entry here rather than
a change to each screen.

Permissions are computed from what a part is, never declared by the plugin: a connector with
a broker port can propose orders whatever its manifest says, and a skill can only add words.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

Level = Literal["info", "orders", "live", "code"]


@dataclass(frozen=True)
class Permission:
    key: str
    words: str
    level: Level = "info"


@dataclass(frozen=True)
class Part:
    kind: str
    id: str
    title: str
    description: str = ""
    detail: Mapping[str, Any] = field(default_factory=dict)
    overrides: str | None = None  # the plugin whose part of the same name this one replaces


@dataclass(frozen=True)
class PartKind:
    name: str
    title: str
    plural: str
    code: bool  # a part of this kind runs code (or starts a program)
    permissions: Callable[[Part], list[Permission]]


def _connector(part: Part) -> list[Permission]:
    d = part.detail
    ports = set(d.get("ports", ()))
    out: list[Permission] = []
    if "broker" in ports:
        out.append(
            Permission(
                "orders",
                "Proposes orders on your account; each one goes through your risk limits and "
                "your approval",
                "orders",
            )
        )
        if "live" in d.get("modes", ()):
            out.append(
                Permission(
                    "live",
                    "Can trade real money, once you turn it on with `opentrader live enable`",
                    "live",
                )
            )
        out.append(Permission("account", "Reads your balances, positions and orders"))
    if "market_data" in ports:
        out.append(Permission("quotes", "Reads quotes and price history"))
    if "signals" in ports:
        out.append(Permission("signals", "Reads messages in the chats or channels you pick"))
    if "notifier" in ports:
        out.append(Permission("messages", "Sends you messages"))
    if ports & {"research", "charting"}:
        out.append(Permission("research", "Looks things up for the agent"))
    if d.get("secrets") or d.get("oauth"):
        out.append(Permission("keys", "Uses keys you save with `opentrader connect`"))
    return out


def _playbook(part: Part) -> list[Permission]:
    d = part.detail
    out = [Permission("persona", "Adds instructions the agent follows")]
    if d.get("risk"):
        out.append(Permission("tightens", "Tightens your risk limits: " + ", ".join(d["risk"])))
    if d.get("model"):
        out.append(Permission("model", f"Runs the agent on {d['model']}"))
    if d.get("tools") is not None:
        out.append(Permission("tools", "Limits the agent to its own list of tools"))
    return out


def _skill(part: Part) -> list[Permission]:
    return [Permission("knowhow", "Adds know-how the agent can read when it needs it")]


def _team(part: Part) -> list[Permission]:
    models = part.detail.get("models", ())
    roles = part.detail.get("roles", ())
    words = f"Runs {len(roles)} specialist agent{'s' if len(roles) != 1 else ''}"
    if models:
        words += " on " + ", ".join(models)
    return [Permission("agents", words + "; specialists only read, they never trade")]


def _mcp_server(part: Part) -> list[Permission]:
    d = part.detail
    out: list[Permission] = []
    if d.get("command"):
        out.append(
            Permission("program", f"Starts a program on this computer: {d['command']}", "code")
        )
    if d.get("url"):
        out.append(Permission("network", f"Connects to {d['url']}"))
    out.append(
        Permission(
            "tools",
            "Gives the agent its tools; each call asks you first unless you set a tier",
        )
    )
    return out


def _command(part: Part) -> list[Permission]:
    return [Permission("command", f"Adds /{part.id} to chat; it sends a prompt you can read")]


def _watchlist(part: Part) -> list[Permission]:
    n = part.detail.get("count", 0)
    return [Permission("watchlist", f"Adds a watchlist of {n} symbol{'s' if n != 1 else ''}")]


def _automation(part: Part) -> list[Permission]:
    when = part.detail.get("when", "on a schedule")
    return [
        Permission(
            "schedule",
            f"Runs the agent {when}, once you add it; anything it proposes waits in your inbox",
        )
    ]


KINDS: dict[str, PartKind] = {}


def register_kind(kind: PartKind) -> None:
    if kind.name in KINDS:
        raise ValueError(f"part kind {kind.name!r} is already registered")
    KINDS[kind.name] = kind


for _kind in (
    PartKind("connector", "Connector", "connectors", True, _connector),
    PartKind("playbook", "Playbook", "playbooks", False, _playbook),
    PartKind("skill", "Skill", "skills", False, _skill),
    PartKind("team", "Team", "teams", False, _team),
    PartKind("mcp_server", "MCP server", "MCP servers", True, _mcp_server),
    PartKind("command", "Command", "commands", False, _command),
    PartKind("watchlist", "Watchlist", "watchlists", False, _watchlist),
    PartKind("automation", "Automation", "automations", False, _automation),
):
    register_kind(_kind)


def permissions(part: Part) -> list[Permission]:
    return KINDS[part.kind].permissions(part)
