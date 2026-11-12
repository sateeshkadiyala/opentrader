"""The plugin host: manifests, who owns each part, what Official means, and what a plugin
can do. The host is read-only: it only describes what the loaders already found."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from opentrader import cli
from opentrader.connectors import ConnectorDescriptor, ConnectorRegistry
from opentrader.connectors.mcp import McpServerConfig
from opentrader.core import Port
from opentrader.playbooks import load_library
from opentrader.plugins import (
    ManifestError,
    PackageSource,
    load_host,
    parse_manifest,
    satisfies,
)
from opentrader.plugins.host import find_packages
from opentrader.teams.loader import load_teams

GOOD = {
    "manifest_version": 1,
    "id": "acme",
    "title": "Acme",
    "publisher": "acme-labs",
    "categories": ["brokers"],
    "connectors": [{"id": "acme", "implements": ["broker@1"]}],
}


# --- the manifest -------------------------------------------------------------------------


def test_a_manifest_reads_as_written():
    m = parse_manifest(GOOD)
    assert (m.id, m.title, m.publisher, m.requires) == (
        "acme",
        "Acme",
        "acme-labs",
        "opentrader>=0.1",
    )
    assert m.connectors[0].implements == ("broker@1",)


@pytest.mark.parametrize(
    "change, words",
    [
        ({"manifest_version": 2}, "manifest_version 2"),
        ({"id": "Acme Labs"}, "lowercase"),
        ({"color": "red"}, "unknown keys: color"),
        ({"categories": ["moonshots"]}, "unknown categories"),
        ({"docs": "http://acme.example"}, "https://"),
        ({"library": "../../etc"}, "inside the plugin"),
        ({"connectors": [{"id": "acme", "implements": ["broker"]}]}, "not like broker@1"),
        ({"connectors": [{"id": "acme", "implements": []}]}, "which ports"),
        ({"connectors": [{"id": "a", "implements": ["broker@1"]}] * 2}, "listed twice"),
        ({"title": ""}, "title must be text"),
    ],
)
def test_a_bad_manifest_says_what_is_wrong(change, words):
    with pytest.raises(ManifestError, match=words):
        parse_manifest({**GOOD, **change})


@pytest.mark.parametrize(
    "requires, version, ok",
    [
        ("opentrader>=0.1", "0.1.0", True),
        ("opentrader>=0.2,<0.3", "0.1.0", False),
        ("opentrader>=0.1,<1", "0.9.4", True),
        ("opentrader<1", "1.0", False),
        ("opentrader", "0.1.0", True),
        ("opentrader==0.1", "0.1.0", True),
    ],
)
def test_requires_ranges(requires, version, ok):
    assert satisfies(requires, version) is ok


def test_requires_must_name_opentrader():
    with pytest.raises(ManifestError):
        satisfies("numpy>=1", "0.1.0")


# --- the host over this install ------------------------------------------------------------


def real_host(tmp_path, **kw):
    from opentrader.cli.common import connector_registry

    return load_host(
        connectors=connector_registry(),
        library=load_library(tmp_path),
        teams=load_teams(tmp_path),
        home=tmp_path,
        **kw,
    )


def test_every_connector_in_this_repo_belongs_to_an_official_plugin(tmp_path):
    host = real_host(tmp_path)
    assert host.errors == []
    for plugin in host.plugins:
        assert plugin.official, plugin.id
        assert plugin.problems == [], (plugin.id, plugin.problems)
        assert not plugin.synthesized
    owned = {part.id for _, part in host.parts("connector")}
    from opentrader.cli.common import connector_registry

    assert owned == {d.id for d in connector_registry().descriptors()}
    assert host.available() == []  # every Official plugin is installed in the workspace
    assert host.owner("connector", "telegram-user").id == "telegram"
    assert host.owner("playbook", "swing").id == "starter"
    assert host.owner("team", "swing-team").id == "starter"


def test_what_a_plugin_can_do_is_computed_from_its_parts(tmp_path):
    host = real_host(tmp_path)
    alpaca = {p.key: p for p in host.get("alpaca").permissions()}
    assert alpaca["live"].level == "live" and alpaca["orders"].level == "orders"
    assert alpaca["code"].level == "code"  # a package runs code, whatever it says
    assert list(alpaca)[0] == "live"  # the scariest first
    paper = {p.key for p in host.get("paper").permissions()}
    assert "orders" in paper and "live" not in paper and "code" not in paper
    yahoo = {p.key for p in host.get("yfinance").permissions()}
    assert yahoo == {"code", "quotes"}  # no keys, no orders
    starter = {p.key for p in host.get("starter").permissions()}
    assert "tightens" in starter and "orders" not in starter


# --- Official is decided by the host, not by the manifest ---------------------------------


class AcmeBroker:
    mode = "paper"


class Acme:
    def __init__(self, cid="acme", ports=frozenset({Port.BROKER})):
        self.descriptor = ConnectorDescriptor(id=cid, title="Acme", ports=ports)

    def validate(self, credentials, mode):
        raise NotImplementedError

    def open(self, credentials, mode, **context):
        return AcmeBroker()


def fake_host(tmp_path, manifest=None, dist="acme-labs-opentrader", connector=None):
    root = tmp_path / "pkg"
    root.mkdir(exist_ok=True)
    if manifest is not None:
        (root / "opentrader-plugin.toml").write_text(manifest, encoding="utf-8")
    registry = ConnectorRegistry()
    registry.register(connector or Acme())
    registry.sources["acme"] = dist
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return load_host(
        connectors=registry,
        library=load_library(home),
        teams=load_teams(home),
        home=home,
        packages=[PackageSource(dist, "1.2.3", root, ("acme",))],
    )


MANIFEST = """manifest_version = 1
id = "{id}"
title = "Acme"
publisher = "{publisher}"
requires = "{requires}"

[[connectors]]
id = "acme"
implements = {implements}
"""


def manifest(id="acme", publisher="acme-labs", requires="opentrader>=0.1", implements=None):
    return MANIFEST.format(
        id=id, publisher=publisher, requires=requires, implements=implements or '["broker@1"]'
    )


def test_a_community_package_is_listed_with_its_publisher(tmp_path):
    plugin = fake_host(tmp_path, manifest()).get("acme")
    assert not plugin.official and plugin.publisher == "acme-labs"
    assert plugin.manifest.version == "1.2.3"  # from its distribution
    assert plugin.problems == []
    assert [p.id for p in plugin.parts] == ["acme"]


def test_saying_publisher_opentrader_does_not_make_it_official(tmp_path):
    host = fake_host(tmp_path, manifest(id="alpaca", publisher="opentrader"))
    plugin = host.get("alpaca-package")  # the catalog gives alpaca to opentrader-alpaca
    assert not plugin.official
    assert plugin.publisher == "unverified"
    assert any("not the Official alpaca plugin" in p for p in plugin.problems)


def test_an_official_package_with_a_changed_manifest_is_not_official(tmp_path):
    text = manifest(id="alpaca", publisher="opentrader")
    plugin = fake_host(tmp_path, text, dist="opentrader-alpaca").get("alpaca")
    assert not plugin.official and plugin.publisher == "unverified"
    assert "differs from the one opentrader published" in plugin.problems[0]


def test_the_catalog_lists_official_plugins_that_are_not_installed(tmp_path):
    registry = ConnectorRegistry()
    home = tmp_path / "home"
    host = load_host(
        connectors=registry, library=load_library(home), teams=load_teams(home), packages=[]
    )
    missing = {e.id: e for e in host.available()}
    assert "alpaca" in missing and "paper" not in missing  # shipped ones are always here
    assert missing["alpaca"].install == "pip install opentrader-alpaca"
    assert {p.kind for p in missing["alpaca"].parts} == {"connector"}


def test_the_catalog_is_current():
    """catalog.json is generated from the manifests; after changing one, run
    `python -m opentrader.plugins.build_catalog`."""
    from opentrader.plugins.catalog import CATALOG_FILE, build_catalog, official_plugins, render

    assert CATALOG_FILE.read_text(encoding="utf-8") == render(build_catalog(official_plugins()))


def test_a_missing_catalog_makes_nothing_official(tmp_path):
    from opentrader.plugins.catalog import load_catalog

    assert load_catalog(tmp_path / "none.json").entries == ()
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    assert load_catalog(tmp_path / "bad.json").entries == ()


def test_a_port_contract_from_another_version_is_a_problem(tmp_path):
    plugin = fake_host(tmp_path, manifest(implements='["broker@2"]')).get("acme")
    assert any("built for broker@2" in p and "broker@1" in p for p in plugin.problems)


def test_a_manifest_must_match_the_ports_the_connector_has(tmp_path):
    claims = fake_host(tmp_path, manifest(implements='["broker@1", "notifier@1"]'))
    assert any("says it implements notifier" in p for p in claims.get("acme").problems)
    both = Acme(ports=frozenset({Port.BROKER, Port.MARKET_DATA}))
    omits = fake_host(tmp_path, manifest(), connector=both)
    assert any("market_data, but its manifest omits it" in p for p in omits.get("acme").problems)


def test_a_plugin_for_another_opentrader_says_so(tmp_path):
    plugin = fake_host(tmp_path, manifest(requires="opentrader>=9")).get("acme")
    assert any("needs opentrader>=9" in p for p in plugin.problems)


def test_a_listed_connector_that_is_missing_is_a_problem(tmp_path):
    text = manifest() + '\n[[connectors]]\nid = "acme-pro"\nimplements = ["broker@1"]\n'
    plugin = fake_host(tmp_path, text).get("acme")
    assert any("lists connector 'acme-pro'" in p for p in plugin.problems)


def test_a_package_without_a_manifest_is_described_from_its_metadata(tmp_path):
    plugin = fake_host(tmp_path, None).get("acme-labs-opentrader")
    assert plugin.synthesized and not plugin.official
    assert plugin.publisher == "unknown" and plugin.problems == []
    assert plugin.manifest.connectors[0].implements == ("broker@1",)
    assert {p.key for p in plugin.permissions()} >= {"code", "orders"}


def test_a_broken_manifest_is_a_problem_not_a_crash(tmp_path):
    plugin = fake_host(tmp_path, "manifest_version = [").get("acme-labs-opentrader")
    assert plugin.synthesized and "can't be read" in plugin.problems[0]


def test_two_plugins_with_one_id_are_both_listed_and_the_clash_reported(tmp_path):
    root = tmp_path / "other"
    root.mkdir()
    (root / "opentrader-plugin.toml").write_text(manifest(), encoding="utf-8")
    registry = ConnectorRegistry()
    home = tmp_path / "home"
    host = load_host(
        connectors=registry,
        library=load_library(home),
        teams=load_teams(home),
        packages=[
            PackageSource("acme-one", "1", root),
            PackageSource("acme-two", "1", root),
        ],
    )
    assert {"acme", "acme-package"} <= {p.id for p in host.plugins}
    assert "belongs to another plugin" in host.get("acme-package").problems[0]


# --- Yours and packs ------------------------------------------------------------------------


def write_playbook(home: Path, name: str) -> None:
    folder = home / "playbooks" / name
    folder.mkdir(parents=True)
    (folder / "PLAYBOOK.md").write_text(
        f"---\nname: {name}\ndescription: mine\n---\nBe careful.\n", encoding="utf-8"
    )


def test_your_own_playbook_is_yours_and_says_what_it_replaces(tmp_path):
    write_playbook(tmp_path, "swing")
    write_playbook(tmp_path, "scalp")
    host = real_host(tmp_path)
    yours = host.get("yours")
    parts = {p.id: p for p in yours.parts}
    assert parts["swing"].overrides == "starter" and parts["scalp"].overrides is None
    assert host.owner("playbook", "swing") is yours
    assert "swing" not in {p.id for p in host.get("starter").parts}


def test_what_a_pack_installed_belongs_to_the_pack(tmp_path):
    write_playbook(tmp_path, "wheel")
    write_playbook(tmp_path, "mine")
    packs = {"options": {"source": "https://example.com/options.zip", "paths": ["playbooks/wheel"]}}
    host = real_host(tmp_path, packs=packs)
    pack = host.get("pack-options")
    assert [p.id for p in pack.parts] == ["wheel"] and pack.publisher.startswith("https://")
    assert [p.id for p in host.get("yours").parts] == ["mine"]


def test_mcp_servers_are_yours_and_a_command_is_code(tmp_path):
    servers = [
        McpServerConfig("news", url="https://news.example/mcp"),
        McpServerConfig("files", command="npx", args=("files",)),
    ]
    yours = real_host(tmp_path, mcp_servers=servers).get("yours")
    assert yours.runs_code
    words = [p.words for p in yours.permissions()]
    assert any("Starts a program on this computer: npx" in w for w in words)
    assert any("Connects to https://news.example/mcp" in w for w in words)


def test_yours_is_left_out_when_you_have_added_nothing(tmp_path):
    assert "yours" not in {p.id for p in real_host(tmp_path).plugins}


# --- finding manifests imports nothing -----------------------------------------------------


def test_finding_packages_reads_metadata_and_imports_nothing(tmp_path, monkeypatch):
    pkg = tmp_path / "boom_plugin"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("raise RuntimeError('imported!')\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    ep = SimpleNamespace(
        name="boom", module="boom_plugin", dist=SimpleNamespace(name="boom-plugin", version="2.0")
    )
    found = find_packages([ep, SimpleNamespace(name="nodist", module="x", dist=None)])
    assert found == [PackageSource("boom-plugin", "2.0", pkg, ("boom",))]
    assert "boom_plugin" not in sys.modules


def test_discovery_records_which_package_a_connector_came_from():
    ep = SimpleNamespace(name="acme", load=lambda: Acme, dist=SimpleNamespace(name="acme-dist"))
    registry = ConnectorRegistry()
    registry.discover([ep])
    assert registry.sources == {"acme": "acme-dist"}


# --- the command ----------------------------------------------------------------------------


def test_plugins_lists_and_explains(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("OPENTRADER_HOME", str(tmp_path))
    monkeypatch.setenv("OPENTRADER_MCP", str(tmp_path / "mcp.toml"))
    assert cli.main(["plugins"]) == 0
    out = capsys.readouterr().out
    assert "Alpaca  (alpaca, 0.1.0, Official)" in out
    assert "brings: connectors telegram, telegram-user" in out
    assert cli.main(["plugins", "info", "alpaca"]) == 0
    out = capsys.readouterr().out
    assert "!! Can trade real money" in out and "the opentrader-alpaca package" in out
    assert "no plugin\n  can change them" in out
    assert cli.main(["plugins", "info", "nope"]) == 1
    assert "unknown plugin 'nope'" in capsys.readouterr().err
