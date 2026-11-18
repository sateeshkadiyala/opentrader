"""`opentrader plugins`: what is installed, which plugin brought it, what it can do, and
which are on this desk (`enable` and `disable`); and, for people writing one, the plugin kit
(`new`, `check`, `pack`)."""

from __future__ import annotations

import argparse
import sys

from ..connectors.mcp import McpConfigError
from ..core.paths import home, strategy_home
from ..playbooks.packs import PackError, installed_packs
from ..plugins import KINDS, Plugin, PluginHost, load_host
from ..plugins.desk import desk_lock, desk_path, read_desk, switch, write_desk
from ..plugins.host import YOURS
from .common import connector_registry, extras, library, mcp_servers, team_library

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
        servers = mcp_servers()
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
        extras=extras(),
        on=read_desk(strategy_home()).has,
    )
    for err in host.errors:
        print(f"warning: {err}", file=sys.stderr)
    return host


def plugins_command(args: argparse.Namespace) -> int:
    what = getattr(args, "plugins_command", None)
    if what in ("new", "check", "pack"):
        return plugin_kit_command(args)
    host = plugin_host()
    if what == "info":
        return plugin_info(host, args.plugin)
    if what in ("enable", "disable"):
        return set_on_desk(host, args.plugin, what == "enable")
    return list_plugins(host)


def plugin_kit_command(args: argparse.Namespace) -> int:
    """`opentrader plugins new|check|pack`: for people writing a plugin."""
    from pathlib import Path

    from ..plugins.kit import KitError, build_plugin, check_plugin, new_plugin

    what = args.plugins_command
    try:
        if what == "new":
            ports = [p.strip() for p in args.ports.split(",") if p.strip()]
            folder = new_plugin(args.name, args.kind, Path(args.dir), ports)
            print(f"made {folder}")
            if args.kind == "pack":
                print("  edit its files, then: opentrader plugins check " + str(folder))
            else:
                print(f"  {', '.join(ports)}: an adapter that works in memory, and the contract")
                print("  tests for each port; replace its methods with the real service's calls")
                print(
                    f"  next: cd {folder} && pip install -e '.[test]' && opentrader plugins check"
                )
            return 0
        report = check_plugin(
            Path(args.path), library=library(), teams=team_library(), run_tests=not args.no_tests
        )
        print(f"{report.name} ({'a pack' if report.shape == 'pack' else 'a connector package'})")
        for kind, words in report.lines:
            mark = {"ok": "ok  ", "problem": "fix ", "note": "    "}[kind]
            print(f"  {mark} {words}")
        if report.problems:
            n = len(report.problems)
            print(f"{n} thing{'s' if n != 1 else ''} to fix", file=sys.stderr)
            return 1
        if what == "pack":
            built = build_plugin(
                Path(args.path), Path(args.out) if args.out else None, report=report
            )
            print(f"wrote {built}")
            how = "opentrader pack install" if report.shape == "pack" else "pip install"
            print(f"  people install it with: {how} {built.name}")
        else:
            print("ready: opentrader plugins pack makes the file to share")
        return 0
    except KitError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def set_on_desk(host: PluginHost, plugin_id: str, on: bool) -> int:
    ok, words = switch_plugin(host, plugin_id, on)
    print(words, file=sys.stdout if ok else sys.stderr)
    if ok:
        print(f"saved in {desk_path(strategy_home())}")
    return 0 if ok else 1


def switch_plugin(host: PluginHost, plugin_id: str, on: bool) -> tuple[bool, str]:
    """Put a plugin on this desk, or take it off, in desk.toml: whether it worked, and what
    happened in a sentence or two. It applies to sessions started after."""
    if plugin_id == YOURS:
        return False, "Yours (your own files) is always on the desk."
    try:
        plugin = host.get(plugin_id)
    except KeyError as exc:
        return False, str(exc.args[0])
    title = plugin.manifest.title
    if plugin.on == on:
        return True, f"{title} is already {'on' if on else 'off'} this desk."
    where = strategy_home()  # each strategy turns plugins on and off for itself
    with desk_lock(where):  # read, change and write as one, so two switches can't undo each other
        desk = switch(read_desk(where), plugin.id, on, [p.id for p in host.plugins])
        write_desk(where, desk, [])
    if not on:
        return True, f"{title} is off this desk: its parts don't load in sessions started now."
    words = f"{title} is on this desk for sessions started now."
    if plugin.runs_code:
        words += " Its code runs from now on, with full access to this computer."
    return True, words


def list_plugins(host: PluginHost) -> int:
    for plugin in host.plugins:
        print(f"{plugin.manifest.title}  ({_label(plugin)})")
        if not plugin.on:
            print(f"  off this desk: opentrader plugins enable {plugin.id}")
        if plugin.manifest.summary:
            print(f"  {plugin.manifest.summary}")
        print(f"  brings: {_brings(plugin)}")
        for problem in plugin.problems:
            print(f"  problem: {problem}")
    print(
        "more on one: opentrader plugins info <id>; turn one on or off: plugins enable|disable <id>"
    )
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
    print(
        "  on this desk"
        if plugin.on
        else f"  off this desk (turn it on: opentrader plugins enable {plugin.id})"
    )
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
