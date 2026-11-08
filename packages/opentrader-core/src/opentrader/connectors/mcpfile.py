"""Setting one MCP tool's tier in mcp.toml, from the web UI's MCP page.

Only a server's `tiers` entry is touched: every other line, comment and server is kept as it
was. The edit goes where the file already keeps tiers (a `tiers = { ... }` line or a
`[servers.NAME.tiers]` table), or a `tiers` line is added at the end of the server's section.
The new text must read back exactly as the old one with that one tier changed, and as a valid
server list, or nothing is written; the file is replaced in one step (a temp file, then a
rename), keeping its permissions. A save is refused if the file changed since it was read.

Which changes are allowed (only stricter, unless confirmed; never exposing hidden tools) is
the caller's rule (see `surfaces/mcp_ui.py`); this module only writes what it is given.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import tomllib
from pathlib import Path
from typing import Any

from ..governance.riskfile import _extent, _write_atomic
from ..tools.registry import Tier
from .mcp import McpConfigError, McpServerConfig

_BARE = re.compile(r"^[A-Za-z0-9_-]+$")
_HEADER = re.compile(r"^\s*\[")


def digest(path: Path) -> str:
    """A fingerprint of the file as it is now ("" when there's none)."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return ""


def set_tier(
    path: Path, server: str, tool: str, tier: Tier, seen: str, plugin: bool = False
) -> None:
    """Write `tool`'s tier under `server`. `seen` is the `digest` of the file when the page
    was shown. For a plugin's server (`plugin`), whose settings live with the plugin, the
    tier goes in a [servers.NAME] section of its own holding only `tiers`, added if there
    isn't one (and the file too)."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        if not plugin:
            raise ValueError(f"{path} is gone") from None
        data = b""
    if (hashlib.sha256(data).hexdigest() if data or not plugin else "") != seen:
        raise ValueError(f"{path} changed since this page was shown. Look again and save.")
    text = data.decode("utf-8").replace("\r\n", "\n")  # a file saved on Windows
    raw = tomllib.loads(text)
    body = raw.get("servers", {}).get(server)
    if not isinstance(body, dict):
        if not plugin:
            raise ValueError(f"no server {server!r} in {path}")
        body = {}
    tiers = dict(body.get("tiers", {}))
    tiers[tool] = tier.value
    expected = copy.deepcopy(raw)
    expected.setdefault("servers", {}).setdefault(server, {})["tiers"] = tiers
    new = _edit(text, server, tool, tiers)
    if new is None and plugin and server not in raw.get("servers", {}):
        gap = "\n" if text.strip() else ""
        new = f"{text.rstrip()}{gap}\n[servers.{_key(server)}]\ntiers = {_inline(tiers)}\n".lstrip()
    try:
        ok = new is not None and tomllib.loads(new) == expected
        section = expected["servers"][server]
        if plugin:
            ok = ok and set(section) == {"tiers"}
        else:
            McpServerConfig.from_mapping(server, section)
    except (tomllib.TOMLDecodeError, McpConfigError):
        ok = False
    if not ok or new is None:
        raise ValueError(
            f"couldn't change {path} safely (its layout is unusual), so nothing was written. "
            f'Add {_key(tool)} = "{tier.value}" to {server}\'s tiers by hand'
        )
    _write_atomic(path, new, prefix=".mcp-")


def _key(name: str) -> str:
    return name if _BARE.match(name) else json.dumps(name)


def _inline(tiers: dict[str, Any]) -> str:
    return "{ " + ", ".join(f"{_key(k)} = {json.dumps(v)}" for k, v in tiers.items()) + " }"


def _header(server: str, sub: str = "") -> re.Pattern[str]:
    name = rf'(?:{re.escape(server)}|"{re.escape(server)}")'
    rest = rf"\s*\.\s*{sub}" if sub else ""
    return re.compile(rf"^\s*\[\s*servers\s*\.\s*{name}{rest}\s*\]\s*(?:#.*)?$")


def _edit(text: str, server: str, tool: str, tiers: dict[str, Any]) -> str | None:
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    own = _header(server)
    table = _header(server, "tiers")
    start = next((i for i, line in enumerate(lines) if own.match(line.rstrip("\r\n"))), None)
    sub = next((i for i, line in enumerate(lines) if table.match(line.rstrip("\r\n"))), None)
    if sub is not None:  # [servers.NAME.tiers]: change or add the tool's own line
        end = _section_end(lines, sub)
        key = re.compile(rf"^(\s*)(?:{re.escape(tool)}|{re.escape(json.dumps(tool))})(\s*=\s*)")
        for i in range(sub + 1, end):
            m = key.match(lines[i])
            if m:
                last, comment = _extent(lines, i, m.end())
                lines[i : last + 1] = [f"{lines[i][: m.end()]}{json.dumps(tiers[tool])}{comment}\n"]
                return "".join(lines)
        at = _last_content(lines, sub, end)
        lines.insert(at + 1, f"{_key(tool)} = {json.dumps(tiers[tool])}\n")
        return "".join(lines)
    if start is None:
        return None
    end = _section_end(lines, start)
    line = re.compile(r"^(\s*)tiers(\s*=\s*)")
    for i in range(start + 1, end):
        m = line.match(lines[i])
        if m:
            last, comment = _extent(lines, i, m.end())
            lines[i : last + 1] = [f"{lines[i][: m.end()]}{_inline(tiers)}{comment}\n"]
            return "".join(lines)
    at = _last_content(lines, start, end)
    lines.insert(at + 1, f"tiers = {_inline(tiers)}\n")
    return "".join(lines)


def _section_end(lines: list[str], start: int) -> int:
    """The index of the next table header after `start` (or the end)."""
    for i in range(start + 1, len(lines)):
        if _HEADER.match(lines[i]):
            return i
    return len(lines)


def _last_content(lines: list[str], start: int, end: int) -> int:
    """The last line of the section that isn't blank or a comment (the header if none)."""
    for i in range(end - 1, start, -1):
        stripped = lines[i].strip()
        if stripped and not stripped.startswith("#"):
            return i
    return start
