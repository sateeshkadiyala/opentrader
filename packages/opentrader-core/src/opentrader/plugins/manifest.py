"""The plugin manifest, `opentrader-plugin.toml`: what a plugin is and what it brings.

```toml
manifest_version = 1
id = "alpaca"                        # the plugin's id; its parts keep their own ids
title = "Alpaca"
publisher = "opentrader"             # a claim: Official is decided by the host, not by this
version = "0.1.0"                    # optional for a package: its distribution's version
summary = "US stocks, options and crypto, paper or live."
requires = "opentrader>=0.1"         # the host version range, not the port contracts
categories = ["brokers", "market-data"]
docs = "https://docs.alpaca.markets/"
library = "library"                  # optional: a folder with skills/, playbooks/, desks/

[[connectors]]                       # each connector the plugin adds
id = "alpaca"
implements = ["broker@1", "market_data@1"]   # the port contracts it was built against
```

A manifest is data and is read without importing any of the plugin's code. Parsing checks its
shape only; whether its connectors are really there and keep the contracts they name is the
host's job, once the connectors are found.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MANIFEST_FILE = "opentrader-plugin.toml"
MANIFEST_VERSION = 1
PLUGIN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")  # NAME.fullmatch, as part names
CONTRACT = re.compile(r"([a-z_]+)@([1-9][0-9]{0,3})")
_KEYS = {
    "manifest_version",
    "id",
    "title",
    "publisher",
    "version",
    "summary",
    "requires",
    "categories",
    "docs",
    "connectors",
    "library",
}
_CONNECTOR_KEYS = {"id", "implements"}
CATEGORIES = (
    "brokers",
    "market-data",
    "signals",
    "notifications",
    "playbooks",
    "research",
    "automations",
)


class ManifestError(ValueError):
    pass


@dataclass(frozen=True)
class ConnectorEntry:
    id: str
    implements: tuple[str, ...]


@dataclass(frozen=True)
class PluginManifest:
    id: str
    title: str
    publisher: str
    version: str = ""
    summary: str = ""
    requires: str = "opentrader>=0.1"
    categories: tuple[str, ...] = ()
    docs: str | None = None
    connectors: tuple[ConnectorEntry, ...] = ()
    library: str | None = None
    manifest_version: int = MANIFEST_VERSION


def read_manifest(path: Path) -> PluginManifest:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ManifestError(f"{path}: {exc}") from None
    try:
        return parse_manifest(data)
    except ManifestError as exc:
        raise ManifestError(f"{path}: {exc}") from None


def parse_manifest(data: Mapping[str, Any]) -> PluginManifest:
    unknown = sorted(set(data) - _KEYS)
    if unknown:
        raise ManifestError(f"unknown keys: {', '.join(unknown)}")
    version = data.get("manifest_version")
    if version != MANIFEST_VERSION:
        raise ManifestError(
            f"manifest_version {version!r} is not one this opentrader reads "
            f"(it reads {MANIFEST_VERSION})"
        )
    pid = _text(data, "id", required=True)
    if not PLUGIN_ID.fullmatch(pid):
        raise ManifestError(f"id {pid!r} must be lowercase letters, digits and dashes")
    categories = _texts(data, "categories")
    odd = [c for c in categories if c not in CATEGORIES]
    if odd:
        raise ManifestError(f"unknown categories {odd} (known: {', '.join(CATEGORIES)})")
    docs = _text(data, "docs") or None
    if docs is not None and not docs.startswith("https://"):
        raise ManifestError("docs must be an https:// link")
    library = _text(data, "library") or None
    if library is not None and (Path(library).is_absolute() or ".." in Path(library).parts):
        raise ManifestError("library must be a folder inside the plugin")
    return PluginManifest(
        id=pid,
        title=_text(data, "title", required=True),
        publisher=_text(data, "publisher", required=True),
        version=_text(data, "version"),
        summary=_text(data, "summary"),
        requires=_text(data, "requires") or "opentrader>=0.1",
        categories=categories,
        docs=docs,
        connectors=_connectors(data.get("connectors", [])),
        library=library,
    )


def _connectors(raw: Any) -> tuple[ConnectorEntry, ...]:
    if not isinstance(raw, list):
        raise ManifestError("connectors must be a list of [[connectors]] tables")
    out: list[ConnectorEntry] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ManifestError("each [[connectors]] entry must be a table")
        unknown = sorted(set(entry) - _CONNECTOR_KEYS)
        if unknown:
            raise ManifestError(f"unknown keys in [[connectors]]: {', '.join(unknown)}")
        cid = _text(entry, "id", required=True)
        implements = _texts(entry, "implements")
        if not implements:
            raise ManifestError(f"connector {cid!r} must say which ports it implements")
        bad = [c for c in implements if not CONTRACT.fullmatch(c)]
        if bad:
            raise ManifestError(f"connector {cid!r}: {bad} are not like broker@1")
        if any(e.id == cid for e in out):
            raise ManifestError(f"connector {cid!r} is listed twice")
        out.append(ConnectorEntry(cid, implements))
    return tuple(out)


def _text(data: Mapping[str, Any], key: str, *, required: bool = False) -> str:
    value = data.get(key)
    if value is None:
        if required:
            raise ManifestError(f"{key} is required")
        return ""
    if not isinstance(value, str) or (required and not value.strip()):
        raise ManifestError(f"{key} must be text")
    return value.strip()


def _texts(data: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ManifestError(f"{key} must be a list of text")
    return tuple(v.strip() for v in value)


def satisfies(requires: str, version: str) -> bool:
    """Whether `version` of opentrader is in a range like `opentrader>=0.1,<2`."""
    spec = requires.strip()
    if not spec.startswith("opentrader"):
        raise ManifestError(f"requires {requires!r} must name opentrader")
    clauses = [c.strip() for c in spec[len("opentrader") :].split(",") if c.strip()]
    have = _release(version)
    for clause in clauses:
        m = re.fullmatch(r"(>=|<=|==|!=|>|<)\s*([0-9]+(?:\.[0-9]+)*)", clause)
        if m is None:
            raise ManifestError(f"requires {requires!r}: can't read {clause!r}")
        op, want = m.group(1), _release(m.group(2))
        width = max(len(have), len(want))
        a, b = have + (0,) * (width - len(have)), want + (0,) * (width - len(want))
        ok = {
            ">=": a >= b,
            "<=": a <= b,
            "==": a == b,
            "!=": a != b,
            ">": a > b,
            "<": a < b,
        }[op]
        if not ok:
            return False
    return True


def _release(version: str) -> tuple[int, ...]:
    m = re.match(r"[0-9]+(?:\.[0-9]+)*", version.strip())
    if m is None:
        raise ManifestError(f"can't read version {version!r}")
    return tuple(int(p) for p in m.group(0).split("."))
