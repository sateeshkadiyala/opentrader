"""Changing risk.toml from the web UI, with the same parsing, checks and hard caps as loading it.

`plan_change` reads the file, applies what the user typed and checks the result with
`RiskLimits.from_mapping` (so a value past a hard cap, or one that isn't a number, is refused
exactly as it would be on load). It says which changes loosen a limit, using
`RiskLimits.tightened`, the rule a playbook's limits follow: a change that `tightened` would
not keep is a loosening. The caller asks before saving those.

`save` writes the file atomically and keeps its comments, its layout and every key it does
not change: only the value on a changed key's line is replaced, and keys the file didn't
have are added at the end. If the edited text wouldn't read back as the same limits (an
unusual layout), the file is written out fresh from the values instead, without comments.

`allow_live` can be turned off here but never back on: live trading is turned on from the
terminal (`opentrader live enable`, which asks for the account number).

The reviewer's settings are `reviewer_model` and `reviewer_mode` here and in the form, and
the file's `[reviewer]` table (`model`, `mode`) on disk. Turning the reviewer off, or
switching it from block to advise, loosens it; picking another model does not.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, fields
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..core.models import AssetClass
from ..core.paths import replace_file
from .reviewer import Reviewer
from .risk import REVIEWER_KEYS, RiskLimits

LIVE_FROM_TERMINAL = (
    "Live trading can't be turned back on from the browser. Set allow_live = true in "
    "risk.toml yourself; each live account also needs `opentrader live enable`."
)
_KEY_LINE = re.compile(r"^(\s*)([A-Za-z0-9_-]+)(\s*=\s*)(.*)$")
_TABLE_LINE = re.compile(r"^\s*\[\s*([A-Za-z0-9_.-]+)\s*\]\s*(#.*)?$")


@dataclass(frozen=True)
class Change:
    name: str
    old: str
    new: str
    looser: bool


@dataclass(frozen=True)
class RiskPlan:
    """What a save would do: the file's values now, the values after, and each change."""

    current: RiskLimits
    limits: RiskLimits
    file_values: Mapping[str, Any]  # what the file says now, as read
    changes: tuple[Change, ...]

    @property
    def loosens(self) -> tuple[Change, ...]:
        return tuple(c for c in self.changes if c.looser)


def read_file(path: Path) -> dict[str, Any]:
    """The file's settings, as `RiskLimits.load` reads them; {} when there's no file."""
    if not path.exists():
        return {}
    with path.open("rb") as fh:
        return tomllib.load(fh)


def form_value(limits: RiskLimits, name: str) -> str:
    """A limit as the form shows it: true/false, a number, or a comma-separated list."""
    value = getattr(limits, name)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, frozenset):
        return ", ".join(sorted(str(v.value if isinstance(v, AssetClass) else v) for v in value))
    if isinstance(value, Decimal):
        return f"{value.normalize():f}"
    return str(value)


def editable() -> list[str]:
    return [f.name for f in fields(RiskLimits)]


def plan_change(path: Path, typed: Mapping[str, str]) -> RiskPlan:
    """Check what the user typed against risk.toml now. Raises ValueError, with the same
    words as loading the file, when the result isn't valid."""
    file_values = read_file(path)
    current = RiskLimits.from_mapping(file_values)
    names = set(editable())
    unknown = set(typed) - names
    if unknown:
        raise ValueError(f"unknown risk settings: {', '.join(sorted(unknown))}")
    wanted = dict(file_values)
    for name, text in typed.items():
        if form_value(current, name) == text.strip():
            continue  # untouched: keep the file's own spelling
        if name in REVIEWER_KEYS:
            table = dict(wanted.get("reviewer") or {})
            table[REVIEWER_KEYS[name]] = _parse(current, name, text)
            wanted["reviewer"] = table
        else:
            wanted[name] = _parse(current, name, text)
    limits = RiskLimits.from_mapping(wanted)
    if current.allow_live is False and limits.allow_live:
        raise ValueError(LIVE_FROM_TERMINAL)
    changes = []
    for name in editable():
        old, new = getattr(current, name), getattr(limits, name)
        if old == new:
            continue
        changes.append(
            Change(
                name,
                form_value(current, name),
                form_value(limits, name),
                _looser(current, name, limits),
            )
        )
    return RiskPlan(current, limits, file_values, tuple(changes))


def save(path: Path, plan: RiskPlan) -> bool:
    """Write the planned limits. Refuses (ValueError) when the file changed since the plan
    was made. Returns False when the comments couldn't be kept and the file was written
    afresh."""
    if read_file(path) != dict(plan.file_values):
        raise ValueError("risk.toml changed since you made these changes. Look again and save.")
    lines = {_key(c.name): _literal(plan.limits, c.name) for c in plan.changes}
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    text = _edit(old, lines)
    kept = True
    try:
        if RiskLimits.from_mapping(tomllib.loads(text)) != plan.limits:
            raise ValueError
    except (ValueError, tomllib.TOMLDecodeError):
        kept = False
        values = {
            **{k: _literal_raw(v) for k, v in plan.file_values.items() if k != "reviewer"},
            **{f"reviewer.{k}": _literal_raw(v) for k, v in _table(plan.file_values).items()},
            **lines,
        }
        top = [f"{k} = {v}\n" for k, v in values.items() if "." not in k]
        table = [f"{k.split('.', 1)[1]} = {v}\n" for k, v in values.items() if "." in k]
        text = "# risk limits, written by the opentrader web UI\n" + "".join(top)
        if table:
            text += "\n[reviewer]\n" + "".join(table)
    if RiskLimits.from_mapping(tomllib.loads(text)) != plan.limits:
        raise ValueError("couldn't write risk.toml so it reads back the same; nothing saved")
    _write_atomic(path, text)
    return kept


# -- helpers --------------------------------------------------------------------------------


def _key(name: str) -> str:
    """Where a setting lives in the file: reviewer_model is `model` in [reviewer]."""
    return f"reviewer.{REVIEWER_KEYS[name]}" if name in REVIEWER_KEYS else name


def _table(file_values: Mapping[str, Any]) -> Mapping[str, Any]:
    table = file_values.get("reviewer")
    return table if isinstance(table, Mapping) else {}


def _parse(current: RiskLimits, name: str, text: str) -> Any:
    """The typed text as the TOML value it stands for, for `from_mapping` to check."""
    default = getattr(current, name)
    text = text.strip()
    if isinstance(default, str):
        return text
    if isinstance(default, bool):
        if text not in ("true", "false"):
            raise ValueError(f"{name} must be true or false")
        return text == "true"
    if isinstance(default, Decimal | int):
        return text  # from_mapping reads numbers written as text, and checks them
    items = [t for t in re.split(r"[,\s]+", text) if t]
    if name == "asset_classes":
        return [t.lower() for t in items]
    return items


def _wait(limits: RiskLimits) -> float:
    return Reviewer().timeout_for(limits.reviewer_model, limits.reviewer_timeout_seconds)


def _looser(current: RiskLimits, name: str, limits: RiskLimits) -> bool:
    """Whether the new value is one a playbook couldn't set: tightening keeps the stricter
    of two values, so a change it wouldn't keep loosens the limit. The reviewer's model is
    the exception: another model is a change, not a loosening, unless it is waited for longer
    (an Ollama one, on the automatic wait); none at all is one."""
    if name == "reviewer_model":
        if not current.reviewer_model:
            return False  # turning it on
        return not limits.reviewer_model or _wait(limits) > _wait(current)
    if name == "reviewer_timeout_seconds":  # a longer wait leaves fewer tickets unchecked
        return _wait(limits) > _wait(current)
    if name == "reviewer_mode":
        return current.reviewer_mode == "block" and limits.reviewer_mode != "block"
    try:
        stricter = current.tightened({name: _raw(limits, name)})
    except ValueError:  # allow lists that no longer overlap: the new one allows something new
        return True
    return getattr(stricter, name) != getattr(limits, name)


def _raw(limits: RiskLimits, name: str) -> Any:
    value = getattr(limits, name)
    if isinstance(value, frozenset):
        return sorted(str(v.value if isinstance(v, AssetClass) else v) for v in value)
    if isinstance(value, Decimal):
        return f"{value:f}"
    return value


def _literal(limits: RiskLimits, name: str) -> str:
    return _literal_raw(_raw(limits, name))


def _literal_raw(value: Any) -> str:
    """A value as TOML."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, Decimal | str) and re.fullmatch(r"\d+(\.\d+)?", str(value)):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, list | tuple):
        return "[" + ", ".join(_literal_raw(v) for v in value) + "]"
    return json.dumps(str(value))


def _edit(text: str, values: Mapping[str, str]) -> str:
    """`text` with each key's value replaced, comments and layout kept. A key in a table is
    named `table.key`. New top-level keys go before the first table (or at the end), new
    table keys at the end of their table, or in a new table at the end."""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    done: set[str] = set()
    table_ends: dict[str, int] = {}  # where each table's last line is in `out`, to add keys
    first_table: int | None = None
    table = ""
    i = 0
    while i < len(lines):
        line = lines[i]
        header = _TABLE_LINE.match(line.rstrip("\r\n"))
        if header is not None:
            table = header.group(1)
            if first_table is None:
                first_table = len(out)
            out.append(line)
            table_ends[table] = len(out)
            i += 1
            continue
        m = _KEY_LINE.match(line.rstrip("\r\n"))
        full = "" if m is None else f"{table}.{m.group(2)}" if table else m.group(2)
        if m is None or full not in values or full in done:
            out.append(line)
            i += 1
            if table and line.strip() and not line.lstrip().startswith("#"):
                table_ends[table] = len(out)
            continue
        indent, key, eq = m.group(1), m.group(2), m.group(3)
        end, comment = _extent(lines, i, len(indent) + len(key) + len(eq))
        newline = "\n" if lines[end].endswith("\n") else ""
        out.append(f"{indent}{key}{eq}{values[full]}{comment}{newline}")
        done.add(full)
        if table:
            table_ends[table] = len(out)
        i = end + 1
    if out and not out[-1].endswith("\n"):
        out[-1] += "\n"
    rest = [k for k in values if k not in done]
    new_tables: dict[str, list[str]] = {}
    for k in rest:
        name, _, key = k.rpartition(".")
        if name and name in table_ends:
            at = table_ends[name]
            out.insert(at, f"{key} = {values[k]}\n")
            for other, end in table_ends.items():
                if end >= at and other != name:
                    table_ends[other] = end + 1
            table_ends[name] = at + 1
        elif name:
            new_tables.setdefault(name, []).append(f"{key} = {values[k]}\n")
    top = [f"{k} = {values[k]}\n" for k in rest if "." not in k]
    if top:
        at = first_table if first_table is not None else len(out)
        while first_table is not None and at > 0 and not out[at - 1].strip():
            at -= 1  # after the last setting, not after the blank line before the table
        out[at:at] = top
    for name, keys in new_tables.items():
        out.extend([("\n" if out else "") + f"[{name}]\n", *keys])
    return "".join(out)


def _extent(lines: list[str], start: int, offset: int) -> tuple[int, str]:
    """Where the value that starts on line `start` (at `offset`) ends, and the comment after
    it on its last line (with the spaces before it)."""
    for end in range(start, min(len(lines), start + 500)):
        value = lines[start][offset:] + "".join(lines[start + 1 : end + 1])
        value = value.rstrip("\r\n")
        try:
            whole = tomllib.loads(f"v = {value}")["v"]
        except tomllib.TOMLDecodeError:
            continue
        last = value.splitlines()[-1] if value.splitlines() else value
        head = value[: len(value) - len(last)]
        for at in [m.start() for m in re.finditer("#", last)]:
            try:
                if tomllib.loads(f"v = {head}{last[:at]}")["v"] == whole:
                    cut = last[:at]
                    spaces = cut[len(cut.rstrip()) :]
                    return end, spaces + last[at:]
            except tomllib.TOMLDecodeError:
                continue
        return end, ""
    return start, ""


def _write_atomic(path: Path, text: str, prefix: str = ".risk-") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    fd, tmp = tempfile.mkstemp(prefix=prefix, suffix=".toml", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        replace_file(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
