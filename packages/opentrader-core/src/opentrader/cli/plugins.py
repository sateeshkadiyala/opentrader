"""`opentrader plugins`: what is installed, which plugin brought it, and what it can do."""

from __future__ import annotations

import argparse
import sys

from ..connectors.mcp import McpConfigError, load_mcp_config
from ..core.paths import home
from ..playbooks.packs import PackError, installed_packs
from ..plugins import KINDS, Plugin, PluginHost, load_host
from .common import connector_registry, library, mcp_path, team_library

_FROM = {
    "shipped": "comes with opentrader",
    "package": "the {dist} package",
    "pack": "a pack (opentrader pack list)",
    "yours": "your own files in {home}",
}


def plugin_host() -> PluginHost:
    """Every plugin, as the loaders find them today. Problems print as warnings."""
    where = home()
    try:
        packs = installed_packs(where)
    except PackError as exc:
        print(f"warning: {exc}", file=sys.stderr)
        packs = {}
    try:
        servers = load_mcp_config(mcp_path())
    except McpConfigError as exc:
        print(f"warning: {exc}", file=sys.stderr)
        servers = []
    host = load_host(
        connectors=connector_registry(),
        library=library(),
        teams=team_library(),
        home=where,
        packs=packs,
        mcp_servers=servers,
    )
    for err in host.errors:
        print(f"warning: {err}", file=sys.stderr)
    return host


def plugins_command(args: argparse.Namespace) -> int:
    host = plugin_host()
    if getattr(args, "plugins_command", None) == "info":
        return plugin_info(host, args.plugin)
    return list_plugins(host)


def list_plugins(host: PluginHost) -> int:
    for plugin in host.plugins:
        print(f"{plugin.manifest.title}  ({_label(plugin)})")
        if plugin.manifest.summary:
            print(f"  {plugin.manifest.summary}")
        print(f"  brings: {_brings(plugin)}")
        for problem in plugin.problems:
            print(f"  problem: {problem}")
    print("more on one: opentrader plugins info <id>")
    return 0


def plugin_info(host: PluginHost, plugin_id: str) -> int:
    try:
        plugin = host.get(plugin_id)
    except KeyError as exc:
        print(str(exc.args[0]), file=sys.stderr)
        return 1
    m = plugin.manifest
    print(f"{m.title}  ({_label(plugin)})")
    if m.summary:
        print(f"  {m.summary}")
    print(f"  from: {_FROM[plugin.origin].format(dist=plugin.distribution, home=home())}")
    if plugin.synthesized:
        print("  manifest: none; described from what the package declares")
    if plugin.origin == "package":
        print(f"  needs: {m.requires} (this is opentrader {host.version})")
    if m.docs:
        print(f"  docs: {m.docs}")
    print("  what's inside:")
    for part in plugin.parts:
        kind = KINDS[part.kind].title.lower()
        line = f"    {kind} {part.id}"
        if part.kind == "connector":
            ports = ", ".join(part.detail.get("ports", ()))
            modes = " and ".join(part.detail.get("modes", ()))
            line += f": {ports}; {modes}"
        elif part.description:
            line += f": {part.description}"
        if part.overrides:
            line += f" (replaces the one from {part.overrides})"
        print(line)
    if not plugin.parts:
        print("    nothing")
    print("  what it can do:")
    for perm in plugin.permissions():
        mark = {"live": "!!", "code": "! ", "orders": "* "}.get(perm.level, "  ")
        print(f"   {mark} {perm.words}")
    print("  your risk limits, approvals and live trading settings still apply; no plugin")
    print("  can change them")
    for problem in plugin.problems:
        print(f"  problem: {problem}")
    return 0


def _label(plugin: Plugin) -> str:
    bits = [plugin.id]
    if plugin.manifest.version and plugin.origin in ("shipped", "package"):
        bits.append(plugin.manifest.version)
    bits.append("Official" if plugin.official else f"by {plugin.publisher}")
    return ", ".join(bits)


def _brings(plugin: Plugin) -> str:
    if not plugin.parts:
        return "nothing"
    counts: dict[str, list[str]] = {}
    for part in plugin.parts:
        counts.setdefault(part.kind, []).append(part.id)
    out = []
    for kind, ids in counts.items():
        k = KINDS[kind]
        out.append(f"{k.title if len(ids) == 1 else k.plural} {', '.join(ids)}".lower())
    return "; ".join(out)
