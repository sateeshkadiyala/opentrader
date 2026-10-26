"""Every package is released together, at one version: the meta package pins them all."""

import tomllib
from pathlib import Path

from opentrader import __version__

PACKAGES = Path(__file__).resolve().parents[2]


def projects():
    for path in sorted(PACKAGES.glob("*/pyproject.toml")):
        yield tomllib.loads(path.read_text())["project"]


def test_every_package_has_the_cores_version():
    versions = {p["name"]: p["version"] for p in projects()}
    assert versions["opentrader-core"] == __version__
    assert {v for v in versions.values()} == {__version__}, versions


def test_packages_pin_the_release_they_ship_with():
    for project in projects():
        for dep in project.get("dependencies", []):
            if dep.startswith("opentrader"):
                assert dep.endswith(f"=={__version__}"), (project["name"], dep)


def test_the_opentrader_package_installs_every_connector_and_the_command():
    meta = next(p for p in projects() if p["name"] == "opentrader")
    names = {p["name"] for p in projects()}
    connectors = names - {"opentrader", "opentrader-core", "opentrader-evals", "opentrader-hosted"}
    pinned = {d.split("==")[0] for d in meta["dependencies"]}
    assert pinned == connectors | {"opentrader-core"}
    assert meta["scripts"]["opentrader"] == "opentrader.cli:main"
