"""A playbook's rules as a form: the strategy page edits them without anyone opening a file.

The form covers what a trader changes most: what the playbook is for, how the agent trades
(its persona) and the limits it adds on top of the guardrails. Saving writes your own copy,
~/.opentrader/playbooks/NAME/PLAYBOOK.md, which replaces a built-in or plugin playbook of the
same name for every strategy that uses it (the loader reads yours last). Its skills, tools
and model are kept as they were; a playbook folder's own skills are copied along.

A playbook's limits can only tighten the guardrails (risk.toml), whatever is typed here: the
order gate applies them with `RiskLimits.tightened`. A value the guardrails can't take is
refused before anything is written.
"""

from __future__ import annotations

import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import yaml

from .loader import NAME, Playbook, PlaybookError


@dataclass(frozen=True)
class RuleField:
    key: str  # the risk limit
    label: str
    kind: str = "number"  # number | whole | switch


# The limits the form shows, in the order a trader thinks of them.
RULE_FIELDS = (
    RuleField("max_position_pct", "Most of your equity in one position (%)"),
    RuleField("max_risk_per_trade_pct", "Most lost on one trade if its stop is hit (% of equity)"),
    RuleField("max_open_positions", "Most positions open at once", "whole"),
    RuleField("max_order_notional", "Largest single order ($)"),
    RuleField("require_stop_loss", "Every buy needs a stop-loss", "switch"),
    RuleField("market_hours_only", "Only trade in the regular session", "switch"),
)
MAX_TEXT = 20_000  # the persona, in characters
MAX_DESCRIPTION = 300


def read_form(form: Mapping[str, str]) -> tuple[str, str, dict[str, Any]]:
    """(description, persona, risk) from the posted form. A blank number leaves that limit
    to the guardrails; a switch is on only when ticked. Raises PlaybookError."""
    description = " ".join(form.get("description", "").split())[:MAX_DESCRIPTION]
    if not description:
        raise PlaybookError("say in a few words what the rules are for")
    persona = form.get("persona", "").replace("\r\n", "\n").strip()
    if len(persona) > MAX_TEXT:
        raise PlaybookError(f"how the agent trades is limited to {MAX_TEXT:,} characters")
    risk: dict[str, Any] = {}
    for f in RULE_FIELDS:
        raw = form.get(f.key, "").strip().rstrip("%").replace(",", "").lstrip("$")
        if f.kind == "switch":
            if form.get(f.key) == "1":
                risk[f.key] = True
            continue
        if not raw:
            continue
        try:
            value = Decimal(raw)
        except InvalidOperation:
            raise PlaybookError(f"{f.label}: {raw!r} isn't a number") from None
        if not value.is_finite() or value <= 0:
            raise PlaybookError(f"{f.label}: use a number above 0")
        if f.kind == "whole":
            if value != value.to_integral_value():
                raise PlaybookError(f"{f.label}: use a whole number")
            risk[f.key] = int(value)
        else:
            risk[f.key] = float(value) if value != value.to_integral_value() else int(value)
    from ..governance.risk import RiskLimits

    try:
        RiskLimits().tightened(risk)
    except ValueError as exc:
        raise PlaybookError(str(exc)) from None
    return description, persona, risk


def save_rules(
    playbook: Playbook, description: str, persona: str, risk: Mapping[str, Any], home: Path
) -> Path:
    """Write `playbook` with these rules as your own copy under `home`/playbooks. Limits the
    form doesn't show are kept. Returns the PLAYBOOK.md written."""
    if not NAME.fullmatch(playbook.name):
        raise PlaybookError(f"{playbook.name!r} can't name a playbook")
    folder = home / "playbooks" / playbook.name
    source = playbook.path.parent if playbook.path.name == "PLAYBOOK.md" else playbook.path
    if source.resolve() != folder.resolve() and (source / "skills").is_dir():
        shutil.copytree(source / "skills", folder / "skills", dirs_exist_ok=True)
    shown = {f.key for f in RULE_FIELDS}
    kept = {k: v for k, v in playbook.risk.items() if k not in shown}
    meta: dict[str, Any] = {"name": playbook.name, "description": description}
    if playbook.skills is not None:
        meta["skills"] = list(playbook.skills)
    if playbook.tools is not None:
        meta["tools"] = list(playbook.tools)
    if playbook.model:
        meta["model"] = playbook.model
    if kept or risk:
        meta["risk"] = {**kept, **risk}
    folder.mkdir(parents=True, exist_ok=True)
    text = "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True) + "---\n\n"
    path = folder / "PLAYBOOK.md"
    path.write_text(text + persona.strip() + "\n", encoding="utf-8")
    return path


def rule_values(playbook: Playbook) -> dict[str, str]:
    """The form's values for `playbook`: each shown limit as text, blank when unset."""
    out = {}
    for f in RULE_FIELDS:
        value = playbook.risk.get(f.key)
        if f.kind == "switch":
            out[f.key] = "1" if value is True else ""
        else:
            out[f.key] = "" if value is None else f"{value}"
    return out
