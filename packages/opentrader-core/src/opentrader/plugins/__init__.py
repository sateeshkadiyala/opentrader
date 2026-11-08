"""Plugins: one way to extend opentrader, whoever wrote the extension.

Everything that adds to opentrader is a plugin with a manifest (`opentrader-plugin.toml`):
what ships with it (paper trading, CSV data, email, the starter playbooks), the connector
packages, installed packs, and your own files ("Yours"). The host (`host.py`) finds them and
says what each brings and what it can do; part kinds (`kinds.py`) describe each kind of part
once. Governance (risk.toml, standing rules, live trading) is not a plugin and no plugin can
change it.
"""

from .catalog import Catalog, CatalogEntry, load_catalog
from .host import (
    PackageSource,
    Plugin,
    PluginHost,
    find_packages,
    load_host,
    opentrader_version,
)
from .kinds import KINDS, Part, PartKind, Permission, permissions, register_kind
from .manifest import (
    MANIFEST_FILE,
    ConnectorEntry,
    ManifestError,
    PluginManifest,
    parse_manifest,
    read_manifest,
    satisfies,
)

__all__ = [
    "KINDS",
    "MANIFEST_FILE",
    "Catalog",
    "CatalogEntry",
    "ConnectorEntry",
    "ManifestError",
    "PackageSource",
    "Part",
    "PartKind",
    "Permission",
    "Plugin",
    "PluginHost",
    "PluginManifest",
    "find_packages",
    "load_catalog",
    "load_host",
    "opentrader_version",
    "parse_manifest",
    "permissions",
    "read_manifest",
    "register_kind",
    "satisfies",
]
