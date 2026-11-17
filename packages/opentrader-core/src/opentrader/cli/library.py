"""`playbooks`, `skills`, `pack` and `teams`: what the agent can be told to be."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ..connectors.mcp import McpConfigError, tier_overlays
from ..core.paths import home
from ..governance.risk import RiskLimits
from ..playbooks import Library
from ..playbooks.packs import (
    conflicts,
    export_pack,
    fetch_pack,
    install_pack,
    installed_packs,
    looser,
    printable,
    read_pack,
    remove_pack,
)
from ..triggers.alerts import safe_error
from .common import _confirm, every_automation_path, library, mcp_path, mcp_servers, team_library


def list_playbooks() -> int:
    lib = library()
    if not lib.playbooks:
        print("no playbooks installed")
        return 0
    width = max(len(n) for n in lib.playbooks)
    for pb in sorted(lib.playbooks.values(), key=lambda p: p.name):
        print(f"  {pb.name:<{width}}  {pb.description}  [{pb.source}]")
        if pb.risk:
            limits = ", ".join(f"{k} = {json.dumps(v)}" for k, v in pb.risk.items())
            print(f"  {'':<{width}}  tighter limits: {limits}")
    print("use one with: opentrader chat --playbook <name>")
    print(f"add your own in {home() / 'playbooks'}/<name>/PLAYBOOK.md")
    return 0


def list_skills() -> int:
    lib = library()
    if not lib.skills:
        print("no skills installed")
        return 0
    width = max(len(n) for n in lib.skills)
    for skill in sorted(lib.skills.values(), key=lambda s: s.name):
        print(f"  {skill.name:<{width}}  {skill.description}  [{skill.source}]")
    print(f"add your own in {home() / 'skills'}/<name>/SKILL.md")
    return 0


def pack_command(args: argparse.Namespace) -> int:
    what = args.pack_command or "list"
    where = home()
    try:
        if what == "list":
            return list_packs(where)
        if what == "remove":
            removed, kept = remove_pack(args.name, where, every_automation_path())
            print(f"removed {args.name}: " + (", ".join(removed) or "nothing was left to remove"))
            if kept:
                print(
                    f"kept {', '.join(kept)}: you changed or added files there since the "
                    "install, so they're yours now; delete them yourself if you don't want them"
                )
            return 0
        if what == "export":
            data = export_pack(
                library(),
                team_library(),
                name=args.name,
                description=args.description or "",
                playbooks=args.playbook or (),
                skills=args.skill or (),
                team_names=args.team or (),
            )
            out = Path(args.output or f"{args.name}.zip").expanduser()
            if out.exists() and not args.force:
                print(f"error: {out} exists; --force writes over it", file=sys.stderr)
                return 2
            with read_pack(data, Library(), label=str(out)) as pack:  # as others will see it
                described = pack.describe()
            out.write_bytes(data)  # only once it reads back as a pack
            print("\n".join(described))
            print(f"wrote {out}; anyone can check it with `opentrader pack show {out.name}`")
            return 0
        source = args.source
        data = fetch_pack(source) if "://" in source else Path(source).expanduser().read_bytes()
        with read_pack(data, library(), team_library(), label=source) as pack:
            print("\n".join(pack.describe()))
            if what == "show":
                return 0
            taken = conflicts(pack, where)
            base = RiskLimits.load(Path(args.risk) if args.risk else None)
            try:
                servers = mcp_servers(warn=lambda text: None)
            except McpConfigError:
                servers = []  # `opentrader mcp list` says what's wrong with mcp.toml
            update = pack.name in installed_packs(where)
            overlays = tier_overlays(mcp_path())
            loosens = looser(pack, library(), team_library(), base, servers, update, overlays)
            if loosens:
                print(f"{pack.name} loosens what you use now (your risk.toml still applies):")
                print("\n".join(printable(f"  {line}") for line in loosens))
                if args.yes and not args.allow_looser:
                    print(
                        "error: it loosens limits, so --yes alone doesn't install it; add "
                        "--allow-looser once you've read the above",
                        file=sys.stderr,
                    )
                    return 1
                if not args.yes and not _confirm(f"install {pack.name} with these? [y/N] "):
                    print("nothing installed")
                    return 1
            question = f"install {pack.name}? [y/N] "
            if taken and args.replace:
                question = (
                    f"install {pack.name} over {', '.join(taken)}? What it replaces is deleted "
                    "for good: `pack remove` won't bring it back. [y/N] "
                )
            if not args.yes and not _confirm(question):
                print("nothing installed")
                return 1
            paths = install_pack(pack, where, source=source, replace=args.replace)
    except (ValueError, OSError) as exc:
        print(f"error: {safe_error(str(exc))}", file=sys.stderr)
        return 2
    print(f"installed {pack.name} into {where}: {', '.join(paths)}")
    print("`opentrader pack remove " + pack.name + "` takes it out again")
    return 0


def list_packs(where: Path) -> int:
    packs = installed_packs(where)
    if not packs:
        print("no packs installed; `opentrader pack install FILE_OR_LINK` adds one")
        return 0
    for name, e in sorted(packs.items()):
        print(printable(f"  {name}  {e.get('description', '')}"))
        print(
            printable(f"    from {e.get('source', '?')} on {str(e.get('installed_at', ''))[:10]}")
        )
        print(printable(f"    {', '.join(e.get('paths', [])) or '(nothing left)'}"))
    return 0


def list_teams() -> int:
    lib = team_library()
    if not lib.teams:
        print("no teams installed")
        return 0
    width = max(len(n) for n in lib.teams)
    for team in sorted(lib.teams.values(), key=lambda d: d.name):
        pad = " " * width
        print(f"  {team.name:<{width}}  {team.description}  [{team.source}]")
        lead = team.model or "the session's model"
        book = f", {team.playbook} playbook" if team.playbook else ""
        print(f"  {pad}  lead trader on {lead}{book}")
        for role in team.roles:
            model = role.model or "the lead's model"
            print(f"  {pad}  {role.name} on {model}: {role.summary()}")
            print(f"  {pad}    tools: {', '.join(role.tools) or 'none'}")
    print("use one with: opentrader chat --team <name>")
    print(f"add your own in {home() / 'teams'}/<name>.toml")
    return 0
