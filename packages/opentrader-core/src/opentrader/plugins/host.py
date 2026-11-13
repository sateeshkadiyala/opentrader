"""The plugin host: everything that extends opentrader, seen as plugins.

Plugins come from four places, read in this order:

- **shipped** with opentrader: manifests in `plugins/shipped/` (the paper broker, CSV data,
  email and the starter playbooks);
- **packages**: Python distributions with an `opentrader.connectors` or `opentrader.playbooks`
  entry point, described by the `opentrader-plugin.toml` next to their module (a package
  without one gets a manifest made up from its metadata, marked as such);
- **packs** installed with `opentrader pack install`, one plugin each;
- **Yours**: your own skills, playbooks and teams in `~/.opentrader`, and the servers in your
  mcp.toml.

The host is read-only for now. The loaders keep finding what they found before (connector
registry, playbook library, team library, mcp.toml), and the host works out which plugin each
part came from, checks every manifest against what was really found (port contracts, the
opentrader version it needs), and says what each plugin can do. Finding a manifest never
imports a plugin's code.

**Official** is decided here, never by a manifest: a plugin is Official when the catalog that
ships with opentrader (`catalog.json`) lists its id, from the same distribution (or shipped
inside opentrader), with the same manifest hash. A package that only says
`publisher = "opentrader"` is shown as unverified.
"""

from __future__ import annotations

import importlib.util
import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from importlib.metadata import EntryPoint, PackageNotFoundError, entry_points
from importlib.metadata import version as dist_version
from pathlib import Path
from typing import Literal

from ..connectors.registry import ENTRY_POINT_GROUP as CONNECTORS_GROUP
from ..connectors.registry import ConnectorRegistry
from ..core.ports import PORT_VERSIONS, Port, port_contract
from ..playbooks.extras import SUFFIX as FILE_KINDS
from ..playbooks.loader import ENTRY_POINT_GROUP as PLAYBOOKS_GROUP
from ..playbooks.loader import Library
from .catalog import Catalog, CatalogEntry, load_catalog, manifest_hash
from .kinds import KINDS, Part, Permission, permissions
from .manifest import (
    CONTRACT,
    MANIFEST_FILE,
    PLUGIN_ID,
    ConnectorEntry,
    ManifestError,
    PluginManifest,
    read_manifest,
    satisfies,
)

# the folders team files sit in (desks/ from before teams were renamed), as teams.loader reads them
TEAM_DIRS = ("desks", "teams")

log = logging.getLogger(__name__)

PACKAGE_ROOT = Path(__file__).resolve().parent.parent  # the `opentrader` package
SHIPPED_DIR = Path(__file__).resolve().parent / "shipped"
YOURS = "yours"
REGENERATE = "python -m opentrader.plugins.build_catalog"
PUBLISHER = "opentrader"

Origin = Literal["shipped", "package", "pack", "yours"]


@dataclass(frozen=True)
class PackageSource:
    """An installed distribution that plugs into opentrader, found from its metadata."""

    distribution: str
    version: str
    root: Path | None  # the folder of its module, where opentrader-plugin.toml lives
    entry_points: tuple[str, ...] = ()  # names, as the loaders label what they found


@dataclass
class Plugin:
    manifest: PluginManifest
    origin: Origin
    official: bool = False
    distribution: str | None = None
    root: Path | None = None
    synthesized: bool = False  # no manifest: made up from what the package declares
    parts: list[Part] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    on: bool = True  # on this desk (desk.toml); one that is off was never imported

    @property
    def id(self) -> str:
        return self.manifest.id

    @property
    def publisher(self) -> str:
        if self.official:
            return PUBLISHER
        if self.manifest.publisher.lower() == PUBLISHER:
            return "unverified"
        return self.manifest.publisher

    @property
    def runs_code(self) -> bool:
        return self.origin == "package" or any(KINDS[p.kind].code for p in self.parts)

    def permissions(self) -> list[Permission]:
        out: dict[str, Permission] = {}
        if self.origin == "package":
            out["code"] = Permission(
                "code", "Runs Python code on this computer, with full access to it", "code"
            )
        for part in self.parts:
            for perm in permissions(part):
                out.setdefault(perm.key, perm)
        order = {"live": 0, "code": 1, "orders": 2, "info": 3}
        return sorted(out.values(), key=lambda p: order[p.level])

    def library_root(self) -> Path | None:
        if self.root is None or self.manifest.library is None:
            return None
        return self.root / self.manifest.library


@dataclass
class PluginHost:
    plugins: list[Plugin]
    version: str
    errors: list[str] = field(default_factory=list)
    catalog: Catalog = field(default_factory=Catalog)

    def available(self) -> list[CatalogEntry]:
        """Official plugins in the catalog that aren't installed here."""
        have = {p.id for p in self.plugins if p.official}
        return [e for e in self.catalog.entries if e.id not in have]

    def get(self, plugin_id: str) -> Plugin:
        for plugin in self.plugins:
            if plugin.id == plugin_id:
                return plugin
        known = ", ".join(p.id for p in self.plugins) or "none"
        raise KeyError(f"unknown plugin {plugin_id!r} (installed: {known})")

    def parts(self, kind: str) -> list[tuple[Plugin, Part]]:
        return [(pl, pt) for pl in self.plugins for pt in pl.parts if pt.kind == kind]

    def owner(self, kind: str, part_id: str) -> Plugin | None:
        for plugin, part in self.parts(kind):
            if part.id == part_id:
                return plugin
        return None


def opentrader_version() -> str:
    try:
        return dist_version("opentrader-core")
    except PackageNotFoundError:  # running from a source tree
        from .. import __version__

        return __version__


def find_packages(eps: Iterable[EntryPoint] | None = None) -> list[PackageSource]:
    """Installed distributions with an opentrader entry point, from metadata alone: the
    module folder is found with `find_spec` on the top-level name, which imports nothing."""
    found: dict[str, PackageSource] = {}
    if eps is None:
        eps = [*entry_points(group=CONNECTORS_GROUP), *entry_points(group=PLAYBOOKS_GROUP)]
    for ep in eps:
        dist = getattr(ep, "dist", None)
        if dist is None:
            continue  # nothing to read a manifest from; its parts show as unlisted
        name = dist.name
        module = (getattr(ep, "module", "") or "").split(".")[0]
        root = _module_root(module)
        prev = found.get(name)
        names = (prev.entry_points if prev else ()) + (ep.name,)
        found[name] = PackageSource(
            name, dist.version, (prev.root if prev else None) or root, names
        )
    return sorted(found.values(), key=lambda s: s.distribution)


def _module_root(module: str) -> Path | None:
    if not module:
        return None
    try:
        spec = importlib.util.find_spec(module)
    except (ImportError, ValueError):
        return None
    if spec is None or not spec.submodule_search_locations:
        return None
    return Path(next(iter(spec.submodule_search_locations)))


def load_host(
    *,
    connectors: ConnectorRegistry,
    library: Library,
    teams: object | None = None,
    home: Path | None = None,
    packs: Mapping[str, Mapping[str, object]] | None = None,
    mcp_servers: Sequence[object] = (),
    extras: object | None = None,
    packages: Sequence[PackageSource] | None = None,
    version: str | None = None,
    shipped_dir: Path = SHIPPED_DIR,
    catalog: Catalog | None = None,
    on: Callable[[str], bool] | None = None,
) -> PluginHost:
    """Build the host over what the loaders found. `teams` is a TeamLibrary, `packs` the
    record `pack install` keeps, `mcp_servers` the McpServerConfig entries of mcp.toml, and
    `catalog` the Official list (the shipped one unless given). `on` says whether a plugin is
    on this desk (all are, unless given); the loaders didn't load the parts of one that is
    off, so its parts come from the catalog, or its manifest's list of connectors."""
    host = PluginHost(
        [], version or opentrader_version(), catalog=load_catalog() if catalog is None else catalog
    )
    _add_shipped(host, shipped_dir)
    _add_packages(host, find_packages() if packages is None else packages, connectors)
    for name, entry in sorted((packs or {}).items()):
        _add_pack(host, name, entry)
    yours = Plugin(
        PluginManifest(
            id=YOURS,
            title="Yours",
            publisher="you",
            summary="Your own skills, playbooks, teams, MCP servers, commands, watchlists "
            "and automations",
        ),
        "yours",
        root=home,
    )
    host.plugins.append(yours)

    for plugin in host.plugins:
        plugin.on = on is None or on(plugin.id)
    _attach_connectors(host, connectors)
    _attach_library(host, library, teams, packs or {}, extras)
    for plugin in host.plugins:
        if not plugin.on and not plugin.parts:
            plugin.parts.extend(_described_parts(host, plugin))
    by_id = {p.id: p for p in host.plugins}
    for server in mcp_servers:  # a plugin's own server is its part; the rest are yours
        by_id.get(str(getattr(server, "origin", "") or YOURS), yours).parts.append(
            _mcp_part(server)
        )
    _check(host)
    if not yours.parts:
        host.plugins.remove(yours)
    return host


def _add(host: PluginHost, plugin: Plugin) -> None:
    clash = next((p for p in host.plugins if p.id == plugin.id), None)
    if clash is not None:
        host.errors.append(
            f"plugin {plugin.id!r} from {_where(plugin)} has the same id as the one from "
            f"{_where(clash)}; it is listed as {plugin.id}-{plugin.origin}"
        )
        plugin.manifest = replace(plugin.manifest, id=f"{plugin.id}-{plugin.origin}")
    host.plugins.append(plugin)


def _where(plugin: Plugin) -> str:
    return plugin.distribution or plugin.origin


def _add_shipped(host: PluginHost, folder: Path) -> None:
    for path in sorted(folder.glob("*.toml")):
        try:
            manifest = read_manifest(path)
        except ManifestError as exc:
            host.errors.append(str(exc))
            continue
        entry = host.catalog.get(manifest.id)
        official = (
            manifest.publisher == PUBLISHER
            and entry is not None
            and entry.distribution is None
            and entry.manifest_sha256 == manifest_hash(path)
        )
        if entry is not None and not official:
            host.errors.append(f"{path} differs from the catalog; run {REGENERATE}")
        _add(
            host,
            Plugin(
                replace(manifest, version=manifest.version or host.version),
                "shipped",
                official=official,
                root=PACKAGE_ROOT,
            ),
        )


def _add_packages(
    host: PluginHost, packages: Sequence[PackageSource], connectors: ConnectorRegistry
) -> None:
    ids = package_ids(packages, catalog=host.catalog)
    for source in packages:
        path = source.root / MANIFEST_FILE if source.root else None
        problems: list[str] = []
        manifest: PluginManifest | None = None
        if path is not None and path.is_file():
            try:
                manifest = read_manifest(path)
            except ManifestError as exc:
                problems.append(f"its manifest can't be read: {exc}")
        synthesized = manifest is None
        if manifest is None:
            manifest = _synthesize(source, connectors)
        manifest = replace(manifest, version=manifest.version or source.version)
        claimed = manifest.id
        pid = ids.get(source.distribution, manifest.id)
        if pid != manifest.id:
            problems.append(
                f"its manifest claims the id {manifest.id!r}, which belongs to another "
                f"plugin; it is listed as {pid}"
            )
            manifest = replace(manifest, id=pid)
        entry = host.catalog.get(manifest.id)
        same_package = entry is not None and entry.distribution == source.distribution
        official = (
            manifest.publisher.lower() == PUBLISHER
            and same_package
            and not synthesized
            and path is not None
            and entry is not None
            and entry.manifest_sha256 == manifest_hash(path)
        )
        if manifest.publisher.lower() == PUBLISHER and not official:
            if same_package and not synthesized:
                problems.append(
                    "its manifest differs from the one opentrader published for "
                    f"{manifest.id}, so it isn't counted as Official"
                )
            else:
                theirs = host.catalog.get(claimed)
                problems.append(
                    "says it is published by opentrader, but it is not the Official "
                    f"{claimed} plugin"
                    + (
                        f" (that is the {theirs.distribution} package)"
                        if theirs and theirs.distribution
                        else ""
                    )
                )
        _add(
            host,
            Plugin(
                manifest,
                "package",
                official=official,
                distribution=source.distribution,
                root=source.root,
                synthesized=synthesized,
                problems=problems,
            ),
        )


def package_ids(
    packages: Sequence[PackageSource],
    shipped_dir: Path = SHIPPED_DIR,
    catalog: Catalog | None = None,
) -> dict[str, str]:
    """Each package's plugin id (distribution: id), the one the host lists it under and the
    desk turns on or off. A package keeps the id its manifest claims unless that id is
    taken: Yours, a pack's, a shipped plugin's, or one the catalog gives another
    distribution. Then it is listed as `ID-package`, so a lookalike never takes the place,
    or the on switch, of the plugin it copies. Reads manifests only; imports nothing."""
    catalog = load_catalog() if catalog is None else catalog
    taken = {YOURS}
    for path in sorted(shipped_dir.glob("*.toml")):
        try:
            taken.add(read_manifest(path).id)
        except ManifestError:
            continue
    claims = {}
    for source in packages:
        found = package_manifest(source)
        claims[source.distribution] = (
            found.id if found is not None else synthesized_id(source.distribution)
        )

    def owns(dist: str) -> bool:  # the catalog gives this id to this distribution
        entry = catalog.get(claims[dist])
        return entry is not None and entry.distribution == dist

    out: dict[str, str] = {}
    for source in sorted(packages, key=lambda s: (not owns(s.distribution), s.distribution)):
        pid = claims[source.distribution]
        entry = catalog.get(pid)
        if (
            pid in taken
            or pid.startswith("pack-")
            or (entry is not None and not owns(source.distribution))
        ):
            base, n = f"{pid[:50]}-package", 2
            pid = base
            while pid in taken:
                pid, n = f"{base}-{n}", n + 1
        taken.add(pid)
        out[source.distribution] = pid
    return out


def synthesized_id(distribution: str) -> str:
    """The id of a package's plugin when it has no manifest."""
    pid = distribution.lower().replace("_", "-").removeprefix("opentrader-")
    if not PLUGIN_ID.fullmatch(pid):
        pid = "package-" + "".join(c if c.isalnum() else "-" for c in pid.lower())[:50]
    return pid


def package_manifest(source: PackageSource) -> PluginManifest | None:
    """A package's manifest, read without importing it; None when it has none or it can't be
    read (the host reports why)."""
    path = source.root / MANIFEST_FILE if source.root else None
    if path is None or not path.is_file():
        return None
    try:
        return read_manifest(path)
    except ManifestError:
        return None


def pack_id(name: str) -> str:
    """The id of an installed pack's plugin."""
    return "pack-" + "".join(c if c.isalnum() or c == "-" else "-" for c in name.lower())[:58]


def _synthesize(source: PackageSource, connectors: ConnectorRegistry) -> PluginManifest:
    pid = synthesized_id(source.distribution)
    entries = []
    for desc in connectors.descriptors():
        if connectors.sources.get(desc.id) == source.distribution:
            entries.append(ConnectorEntry(desc.id, tuple(sorted(_contracts(desc.ports)))))
    return PluginManifest(
        id=pid,
        title=source.distribution,
        publisher="unknown",
        summary="No opentrader-plugin.toml: described from what the package declares.",
        connectors=tuple(entries),
    )


def _add_pack(host: PluginHost, name: str, entry: Mapping[str, object]) -> None:
    pid = pack_id(name)
    source = str(entry.get("source") or "")
    _add(
        host,
        Plugin(
            PluginManifest(
                id=pid,
                title=name,
                publisher=source or "a pack",
                summary=str(entry.get("description") or ""),
                version=str(entry.get("installed_at") or ""),
            ),
            "pack",
        ),
    )


def _contracts(ports: Iterable[Port]) -> set[str]:
    return {port_contract(p) for p in ports}


def _attach_connectors(host: PluginHost, connectors: ConnectorRegistry) -> None:
    for desc in sorted(connectors.descriptors(), key=lambda d: d.id):
        dist = connectors.sources.get(desc.id)
        if dist is not None:
            owner = next((p for p in host.plugins if p.distribution == dist), None)
        else:
            owner = next(
                (
                    p
                    for p in host.plugins
                    if p.origin == "shipped" and any(e.id == desc.id for e in p.manifest.connectors)
                ),
                None,
            )
        if owner is None:
            host.errors.append(f"connector {desc.id!r} belongs to no plugin")
            continue
        owner.parts.append(
            Part(
                "connector",
                desc.id,
                desc.title,
                desc.description,
                {
                    "ports": tuple(sorted(p.value for p in desc.ports)),
                    "modes": tuple(sorted(desc.modes)),
                    "asset_classes": tuple(sorted(str(a) for a in desc.asset_classes)),
                    "secrets": tuple(f.key for f in desc.auth_fields if f.secret),
                    "oauth": desc.oauth,
                    "docs": desc.docs_url,
                },
            )
        )


def _attach_library(
    host: PluginHost,
    library: Library,
    teams: object | None,
    packs: Mapping[str, Mapping[str, object]],
    extras: object | None = None,
) -> None:
    """Give each skill, playbook and team to the plugin whose folder holds it: a plugin's
    library folder, else the pack that installed it (packs.toml), else Yours."""
    yours = host.plugins[-1]
    roots = [(p, r.resolve()) for p in host.plugins if (r := p.library_root()) is not None]
    by_pack: dict[str, Plugin] = {}
    for name, entry in packs.items():
        plugin = next(
            (p for p in host.plugins if p.origin == "pack" and p.manifest.title == name), None
        )
        paths = entry.get("paths", [])
        if plugin is not None and isinstance(paths, list):
            by_pack.update({str(path): plugin for path in paths})

    def filename(kind_dir: str, name: str) -> str:  # its name in its folder
        if kind_dir in TEAM_DIRS:
            return f"{name}.toml"
        return name + FILE_KINDS.get(kind_dir, "")

    def overrides(winner: Plugin, kind_dir: str, name: str) -> str | None:
        for plugin, root in roots:
            if plugin is winner:
                return None
            dirs = TEAM_DIRS if kind_dir in TEAM_DIRS else (kind_dir,)
            if any((root / d / filename(d, name)).exists() for d in dirs):
                return plugin.id
        return None

    def owner(path: Path, kind_dir: str, name: str) -> tuple[Plugin, str | None]:
        resolved = path.resolve()
        winner = next((p for p, root in roots if resolved.is_relative_to(root)), None)
        if winner is None:
            winner = by_pack.get(f"{kind_dir}/{filename(kind_dir, name)}", yours)
        return winner, overrides(winner, kind_dir, name)

    for skill in sorted(library.skills.values(), key=lambda s: s.name):
        plugin, over = owner(skill.path, "skills", skill.name)
        plugin.parts.append(
            Part("skill", skill.name, skill.name, skill.description, overrides=over)
        )
    for pb in sorted(library.playbooks.values(), key=lambda p: p.name):
        plugin, over = owner(pb.path, "playbooks", pb.name)
        detail = {
            "risk": tuple(sorted(pb.risk)),
            "model": pb.model,
            "tools": pb.tools,
            "skills": pb.skills,
        }
        plugin.parts.append(
            Part("playbook", pb.name, pb.name, pb.description, detail, overrides=over)
        )
    for team in sorted(getattr(teams, "teams", {}).values(), key=lambda t: t.name):
        plugin, over = owner(team.path, team.path.parent.name, team.name)
        models = tuple(sorted({r.model for r in team.roles if r.model} | ({team.model} - {None})))
        detail = {"roles": tuple(r.name for r in team.roles), "models": models}
        plugin.parts.append(
            Part("team", team.name, team.name, team.description, detail, overrides=over)
        )
    for kind, kind_dir, attr in (
        ("command", "commands", "commands"),
        ("watchlist", "watchlists", "watchlists"),
        ("automation", "automations", "automations"),
    ):
        found: Mapping[str, object] = getattr(extras, attr, None) or {}
        for name in sorted(found):
            part = found[name]
            plugin, over = owner(Path(str(getattr(part, "path", ""))), kind_dir, name)
            plugin.parts.append(
                Part(
                    kind,
                    name,
                    f"/{name}" if kind == "command" else name,
                    str(getattr(part, "description", "")),
                    _extra_detail(part),
                    overrides=over,
                )
            )


def _extra_detail(part: object) -> dict[str, object]:
    symbols = getattr(part, "symbols", None)
    if symbols is not None:
        return {"count": len(symbols), "symbols": tuple(symbols)[:12]}
    when = getattr(part, "when", None)
    if callable(when):
        at = getattr(part, "at", None)
        return {
            "when": when(),
            "at": f"{at:%H:%M}" if at is not None else "",
            "days": getattr(part, "days", "market"),
            "playbook": getattr(part, "playbook", None),
            "watchlist": getattr(part, "watchlist", None),
        }
    return {"args": getattr(part, "args", ""), "watchlist": getattr(part, "watchlist", None)}


def _mcp_part(server: object) -> Part:
    name = str(getattr(server, "name", "?"))
    command = getattr(server, "command", None)
    url = getattr(server, "url", None)
    tiers = getattr(server, "tiers", {}) or {}
    return Part(
        "mcp_server",
        name,
        name,
        "",
        {"command": command, "url": url, "tiers": bool(tiers)},
    )


def _described_parts(host: PluginHost, plugin: Plugin) -> list[Part]:
    """What an off plugin brings, from what it says rather than from loading it."""
    entry = host.catalog.get(plugin.id)
    if plugin.official and entry is not None:
        return list(entry.parts)
    return [Part("connector", c.id, c.id) for c in plugin.manifest.connectors]


def _check(host: PluginHost) -> None:
    for plugin in host.plugins:
        try:
            if not satisfies(plugin.manifest.requires, host.version):
                plugin.problems.append(
                    f"needs {plugin.manifest.requires}; this is opentrader {host.version}"
                )
        except ManifestError as exc:
            plugin.problems.append(str(exc))
        if not plugin.on:
            continue  # nothing of it was loaded to check
        found = {p.id: p for p in plugin.parts if p.kind == "connector"}
        for entry in plugin.manifest.connectors:
            part = found.get(entry.id)
            if part is None:
                plugin.problems.append(f"lists connector {entry.id!r}, but none was found")
                continue
            plugin.problems.extend(_contract_problems(entry, part))
        listed = {e.id for e in plugin.manifest.connectors}
        for cid in sorted(set(found) - listed):
            if not plugin.synthesized:
                plugin.problems.append(f"connector {cid!r} is not in its manifest")


def _contract_problems(entry: ConnectorEntry, part: Part) -> list[str]:
    out: list[str] = []
    named: dict[str, int] = {}
    for contract in entry.implements:
        m = CONTRACT.fullmatch(contract)
        if m is None:
            continue  # the manifest parser refuses these
        named[m.group(1)] = int(m.group(2))
    have = set(part.detail.get("ports", ()))
    for port_name, ver in sorted(named.items()):
        try:
            port = Port(port_name)
        except ValueError:
            out.append(f"connector {entry.id!r}: there is no {port_name} port")
            continue
        if ver != PORT_VERSIONS[port]:
            out.append(
                f"connector {entry.id!r} was built for {port_name}@{ver}; this opentrader "
                f"has {port_contract(port)}"
            )
        if port_name not in have:
            out.append(f"connector {entry.id!r} says it implements {port_name}, but doesn't")
    for port_name in sorted(have - set(named)):
        out.append(f"connector {entry.id!r} implements {port_name}, but its manifest omits it")
    return out
