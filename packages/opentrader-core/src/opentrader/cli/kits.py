"""`opentrader kits`: the starter kits, their readiness checklists, and setting one up."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Iterable
from pathlib import Path

from ..connectors import ConnectorRef
from ..connectors.credentials import credential_sources
from ..core.paths import home, strategy_home
from ..firstrun import FILLED, KitSteps, from_settings, load_settings, update_settings
from ..governance.risk import RiskLimits
from ..governance.usage import hosted
from ..kits import DeskState, Item, Kit, KitError, load_kits, readiness, ready
from ..plugins.desk import read_desk
from ..surfaces.chat import missing_key
from ..triggers.config import AutomationConfig
from ..triggers.jobsfile import JobsFileError, add_job
from .common import (
    DEFAULT_BROKER,
    DEFAULT_MODEL,
    automation_path,
    connector_registry,
    extras,
    library,
    plugin_ids,
)
from .extras import automation_job


def kits() -> dict[str, Kit]:
    try:
        return load_kits()
    except KitError as exc:  # a broken shipped kit is a bug; say so rather than hide it
        print(f"warning: {exc}", file=sys.stderr)
        return {}


def _ref(text: str) -> str:
    try:
        return str(ConnectorRef.parse(text))
    except ValueError:
        return text


def desk_state(found: Iterable[Kit] = ()) -> DeskState:
    """This desk as the kits' checklists see it: files, keychain and settings as they are."""
    found = list(found)
    model = os.environ.get("OPENTRADER_MODEL") or DEFAULT_MODEL
    registry = connector_registry()
    connected: dict[str, bool] = {}
    for ref in {_ref(r) for k in found for r in (k.broker, *k.connect)}:
        parsed = ConnectorRef.parse(ref)
        try:
            desc = registry.get(parsed.connector).descriptor
        except Exception:  # off this desk or not installed: its plugin item says so
            connected[ref] = False
            continue
        if not desc.auth_fields:
            continue  # needs no keys: no checklist item
        rows = credential_sources(desc, parsed.account)
        connected[ref] = all(source for f, source in rows if f.required)
    desk = read_desk(strategy_home())
    installed = plugin_ids()
    missing = {p for k in found for p in k.plugins if p not in installed}
    off = {p for k in found for p in k.plugins if not desk.has(p)} | missing
    risk = os.environ.get("OPENTRADER_RISK") or str(home() / "risk.toml")
    try:
        classes = {str(a) for a in RiskLimits.load(Path(risk)).asset_classes}
    except (ValueError, OSError):
        classes = {"equity"}
    try:
        config = AutomationConfig.load(automation_path())
    except (ValueError, OSError):
        config = AutomationConfig()
    return DeskState(
        model=model,
        model_missing_key=missing_key(model),
        broker=_ref(os.environ.get("OPENTRADER_BROKER") or DEFAULT_BROKER),
        connected=connected,
        playbooks=frozenset(library().playbooks),
        plugins_off=frozenset(off),
        plugins_missing=frozenset(missing),
        asset_classes=frozenset(classes),
        jobs_from=frozenset(j.automation for j in config.jobs if j.automation),
        sources=frozenset(s.ref.split(":", 1)[0] for s in config.sources),
        notify=len(config.notifiers),
        signals=bool(config.signal_playbook or config.signal_team),
    )


def checklist(kit: Kit) -> list[Item]:
    return readiness(kit, desk_state([kit]))


def chosen_kit() -> str | None:
    value = load_settings().get("kit")
    return value if isinstance(value, str) and value else None


def use_kit(name: str, set_env: bool = True) -> list[str]:
    """Set kit `name` up: its plugins on this desk, its account and playbook as defaults, its
    automations added as jobs. Returns what changed, in words. Raises KitError."""
    found = kits()
    kit = found.get(name)
    if kit is None:
        raise KitError(f"no starter kit called {name}; the kits are {', '.join(found)}")
    said: list[str] = [f"{kit.title}: {kit.summary}"]
    try:  # first, so a settings.toml that can't be read stops it before anything changes
        update_settings(kit=kit.name, broker=kit.broker, playbook=kit.playbook)
    except ValueError as exc:  # it isn't written over
        raise KitError(str(exc)) from None
    state = desk_state([kit])
    off = state.plugins_off - state.plugins_missing
    if state.plugins_missing:
        said.append(f"install {', '.join(sorted(state.plugins_missing))} first; see the checklist")
    if off and hosted():
        said.append(f"its plugins {', '.join(sorted(off))} are off; the operator adds them")
    elif off:
        from .plugins import plugin_host, switch_plugin

        for plugin in sorted(off):
            ok, words = switch_plugin(plugin_host(), plugin, True)
            said.append(words if ok else f"couldn't add {plugin}: {words}")
    said.append(f"account {kit.broker}" + (f", {kit.playbook} playbook" if kit.playbook else ""))
    for var, value in (("OPENTRADER_BROKER", kit.broker), ("OPENTRADER_PLAYBOOK", kit.playbook)):
        current = os.environ.get(var)
        if current and from_settings(var):
            current = None  # an earlier kit's default, from settings.toml: this one replaces it
            os.environ.pop(var, None)
            FILLED.pop(var, None)
        if current and value and _ref(current) != _ref(value):
            said.append(f"{var} is set to {current}, which still wins over the kit")
        elif value and not current and set_env:
            os.environ[var] = value  # this process too, so setup's check uses it
            FILLED[var] = value
    state = desk_state([kit])
    for auto in kit.automations:
        if auto in state.jobs_from:
            continue
        try:
            job = automation_job(extras(), auto, None, None, None)
            add_job(automation_path(), job)
            said.append(f"added the {auto} automation as a job; its tickets wait in your inbox")
        except (ValueError, JobsFileError) as exc:
            said.append(f"couldn't add the {auto} automation: {exc}")
    return said


def left(name: str) -> list[str]:
    kit = kits().get(name)
    if kit is None:
        return []
    return [f"{i.title}: {_plain(i.how)}" for i in checklist(kit) if not i.done]


def _plain(how: str) -> str:
    return how.replace("`", "")


def kit_steps() -> KitSteps:
    return KitSteps(
        choices=lambda: [(k.name, k.title, k.summary) for k in kits().values()],
        use=use_kit,
        left=left,
    )


def print_checklist(kit: Kit, out: Callable[[str], None] = print) -> tuple[int, int]:
    items = checklist(kit)
    done, needed = ready(items)
    out(f"{kit.title} ({kit.name}): {done} of {needed} ready")
    for i in items:
        mark = "ok  " if i.done else ("--  " if i.optional else "todo")
        extra = " (optional)" if i.optional and not i.done else ""
        out(f"  {mark} {i.title}{extra}" + ("" if i.done else f": {_plain(i.how)}"))
    return done, needed


def kits_command(args: argparse.Namespace) -> int:
    what = getattr(args, "kits_command", None)
    if what == "use":
        try:
            for line in use_kit(args.kit):
                print(line)
        except KitError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print()
        print_checklist(kits()[args.kit])
        return 0
    found = kits()
    if what == "show":
        kit = found.get(args.kit)
        if kit is None:
            print(f"error: no starter kit called {args.kit}", file=sys.stderr)
            return 2
        print(kit.summary)
        print_checklist(kit)
        return 0
    current = chosen_kit()
    for kit in found.values():
        here = "  (yours)" if kit.name == current else ""
        print(f"{kit.name}{here}: {kit.title}")
        print(f"  {kit.summary}")
    if current in found:
        print()
        print_checklist(found[current])
    else:
        print("\nset one up with `opentrader kits use NAME`; nothing it does loosens your limits")
    return 0
