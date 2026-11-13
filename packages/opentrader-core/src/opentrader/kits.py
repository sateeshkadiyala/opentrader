"""Starter kits: a ready-made desk for one way of trading, so nobody has to assemble nine parts.

A kit is `kits/NAME.toml` in the built-in library. It names a paper account, a playbook, the
plugins it uses, the automations it adds and what else it needs (options turned on, a signal
source, somewhere to send alerts). Using a kit (`opentrader setup --kit NAME`, `opentrader kits
use NAME`, or Use this kit on Get started) does only what can be undone and loosens nothing:

- it saves the kit, its account and its playbook in settings.toml, as defaults the
  environment and every flag still win over;
- it puts the plugins it uses on this desk;
- it adds its automations to automation.toml as jobs (their tickets wait in the inbox).

It never writes risk.toml, standing rules, keys or live settings. What it needs from you
(keys, turning options on, a channel to read) is its readiness checklist: each item worked
out from the real state, with the command that does it, and shown by `opentrader kits`,
`opentrader doctor` and Get started.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .playbooks.loader import BUILTIN_DIR, NAME

KITS_DIR = BUILTIN_DIR / "kits"
KIT_KEYS = {
    "title",
    "summary",
    "order",
    "broker",
    "playbook",
    "plugins",
    "automations",
    "connect",
    "needs",
}
NEEDS = {
    "options": "Turn on options",
    "signals": "Pick who reads each signal",
    "source:discord": "Read a Discord channel",
    "source:telegram": "Read a Telegram group",
    "notify": "Get alerts somewhere",
}
OPTIONAL = {"notify"}  # shown, but a kit is ready without it


class KitError(ValueError):
    pass


@dataclass(frozen=True)
class Kit:
    name: str
    title: str
    summary: str
    broker: str
    path: Path
    playbook: str | None = None
    plugins: tuple[str, ...] = ()
    automations: tuple[str, ...] = ()
    connect: tuple[str, ...] = ()  # accounts to connect besides the broker, such as discord:main
    needs: tuple[str, ...] = ()
    order: int = 99


@dataclass(frozen=True)
class Item:
    """One line of a kit's readiness checklist. `how` is what to run or do; `web` the same
    for the web UI, where it differs."""

    key: str
    title: str
    done: bool
    how: str = ""
    optional: bool = False


@dataclass(frozen=True)
class DeskState:
    """What a kit's checklist is worked out from. Built from the real files and keychain by
    the CLI and the web UI; never a secret, only whether one is there."""

    model: str
    model_missing_key: str | None = None  # the env var the model still needs
    broker: str = "paper"
    connected: Mapping[str, bool] = field(default_factory=dict)  # ref: every key is there
    playbooks: frozenset[str] = frozenset()
    plugins_off: frozenset[str] = frozenset()
    plugins_missing: frozenset[str] = frozenset()  # not installed at all (also off)
    asset_classes: frozenset[str] = frozenset({"equity"})
    jobs_from: frozenset[str] = frozenset()  # automations added as jobs
    sources: frozenset[str] = frozenset()  # connectors [[sources]] reads
    notify: int = 0
    signals: bool = False  # [signals] names a playbook or a team


def load_kits(folder: Path = KITS_DIR) -> dict[str, Kit]:
    kits = [read_kit(p) for p in sorted(folder.glob("*.toml"))] if folder.is_dir() else []
    return {k.name: k for k in sorted(kits, key=lambda k: (k.order, k.name))}


def read_kit(path: Path) -> Kit:
    from .governance.live import is_live_ref

    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise KitError(f"{path}: {exc}") from None
    unknown = set(raw) - KIT_KEYS
    if unknown:
        raise KitError(f"{path}: unknown settings {', '.join(sorted(unknown))}")
    if not NAME.fullmatch(path.stem):
        raise KitError(f"{path}: the name must be lowercase letters, digits and -")
    for key in ("title", "summary", "broker"):
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            raise KitError(f"{path}: needs {key}")
    broker = _ref(raw["broker"].strip(), path)
    if is_live_ref(broker):
        raise KitError(f"{path}: a kit starts on paper; {broker} is a real-money account")
    needs = _names(raw, "needs", path)
    bad = [n for n in needs if n not in NEEDS]
    if bad:
        raise KitError(f"{path}: no need called {bad[0]}; known: {', '.join(NEEDS)}")
    connect = tuple(_ref(r, path) for r in _names(raw, "connect", path))
    if any(is_live_ref(r) for r in connect):
        raise KitError(f"{path}: a kit never connects a real-money account")
    playbook = raw.get("playbook")
    if playbook is not None and not (isinstance(playbook, str) and NAME.fullmatch(playbook)):
        raise KitError(f"{path}: playbook must be a playbook's name")
    order = raw.get("order", 99)
    if not isinstance(order, int) or isinstance(order, bool):
        raise KitError(f"{path}: order must be a whole number")
    return Kit(
        path.stem,
        raw["title"].strip(),
        " ".join(raw["summary"].split()),
        broker,
        path,
        playbook,
        _names(raw, "plugins", path),
        _names(raw, "automations", path),
        connect,
        needs,
        order,
    )


def _ref(text: str, path: Path) -> str:
    from .connectors import ConnectorRef

    try:
        return str(ConnectorRef.parse(text))
    except ValueError as exc:
        raise KitError(f"{path}: {exc}") from None


def _names(raw: Mapping[str, Any], key: str, path: Path) -> tuple[str, ...]:
    value = raw.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise KitError(f"{path}: {key} must be a list of names")
    return tuple(v.strip() for v in value)


def readiness(kit: Kit, state: DeskState) -> list[Item]:
    """The kit's checklist, each item done or not from `state`, in the order to do them."""
    items = [
        Item(
            "model",
            "Pick a model",
            not state.model_missing_key,
            f"set {state.model_missing_key}, or run `opentrader setup` to pick another model"
            if state.model_missing_key
            else f"the agent runs on {state.model}",
        )
    ]
    for plugin in kit.plugins:
        missing = plugin in state.plugins_missing
        items.append(
            Item(
                f"plugin:{plugin}",
                f"Install {plugin}" if missing else f"Put {plugin} on this desk",
                plugin not in state.plugins_off,
                f"`pip install opentrader-{plugin}`, then `opentrader plugins enable {plugin}`"
                if missing
                else f"`opentrader plugins enable {plugin}`",
            )
        )
    for ref in dict.fromkeys((kit.broker, *kit.connect)):
        if ref in state.connected:
            items.append(
                Item(
                    f"keys:{ref}",
                    f"Connect {ref}",
                    state.connected[ref],
                    f"`opentrader connect {ref}`"
                    + (" (or sign in with --oauth)" if ref.startswith("alpaca") else ""),
                )
            )
    items.append(
        Item(
            "broker",
            f"Trade on {kit.broker}",
            state.broker == kit.broker,
            f"`opentrader kits use {kit.name}` makes it the default (or pass --broker)",
        )
    )
    if kit.playbook:
        items.append(
            Item(
                f"playbook:{kit.playbook}",
                f"Have the {kit.playbook} playbook",
                kit.playbook in state.playbooks,
                "it ships with opentrader's starter plugin (`opentrader plugins enable starter` "
                "if it's off); `opentrader playbooks` lists yours",
            )
        )
    for need in kit.needs:
        items.append(_need(need, kit, state))
    for name in kit.automations:
        items.append(
            Item(
                f"automation:{name}",
                f"Add the {name} automation",
                name in state.jobs_from,
                f"`opentrader automations add {name}`",
            )
        )
    return items


def _need(need: str, kit: Kit, state: DeskState) -> Item:
    title = NEEDS[need]
    optional = need in OPTIONAL
    if need == "options":
        return Item(
            need,
            title,
            "option" in state.asset_classes,
            'add "option" to `asset_classes` in risk.toml (Settings → Risk limits); '
            "a kit never changes your limits",
        )
    if need == "signals":
        return Item(
            need,
            title,
            state.signals,
            f'set `playbook = "{kit.playbook or "swing"}"` under `[signals]` in automation.toml',
        )
    if need.startswith("source:"):
        connector = need.split(":", 1)[1]
        return Item(
            need,
            title,
            connector in state.sources,
            f'add a `[[sources]]` entry with `ref = "{connector}:main"` and the chats to read '
            f"(`opentrader chats {connector}:main` lists them), then run `opentrader run`",
        )
    return Item(
        need,
        title,
        state.notify > 0,
        "add a `[[notify]]` destination (`opentrader notify` shows how)",
        optional,
    )


def ready(items: Sequence[Item]) -> tuple[int, int]:
    """(done, needed): optional items don't count against a kit."""
    needed = [i for i in items if not i.optional]
    return sum(1 for i in needed if i.done), len(needed)
