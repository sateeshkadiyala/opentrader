"""The plugin kit: `opentrader plugins new|check|pack` make a plugin, check it as opentrader
reads it, and package it."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from opentrader import cli
from opentrader.playbooks.loader import Library
from opentrader.playbooks.packs import read_pack
from opentrader.plugins.kit import KitError, build_plugin, check_plugin, new_plugin, zip_folder

PACKAGES = Path(__file__).resolve().parents[2]


def test_a_new_connector_passes_its_own_contract_tests(tmp_path):
    folder = new_plugin(
        "acme", "connector", tmp_path, ["broker", "market_data", "signals", "notifier"]
    )
    assert folder.name == "opentrader-acme"
    tests = (folder / "tests" / "test_contracts.py").read_text()
    for contract in (
        "BrokerContract",
        "MarketDataContract",
        "SignalSourceContract",
        "NotifierContract",
        "ConnectorContract",
    ):
        assert contract in tests
    report = check_plugin(folder)
    assert report.problems == [], report.lines
    words = [w for _, w in report.lines]
    assert "connector acme: broker@1, market_data@1, signals@1, notifier@1; modes paper" in words
    assert words[-1].startswith("tests pass: ")
    with pytest.raises(KitError, match="already there"):
        new_plugin("acme", "connector", tmp_path, ["broker"])
    with pytest.raises(KitError, match="ports are some of"):
        new_plugin("other", "connector", tmp_path, ["charting"])


def test_packing_a_package_builds_its_wheel(tmp_path):
    folder = new_plugin("acme", "connector", tmp_path, ["notifier"])
    report = check_plugin(folder, run_tests=False)
    ran = []

    def runner(cmd, cwd):
        ran.append(cmd)
        out = Path(
            cmd[cmd.index("--out-dir") + 1]
            if "--out-dir" in cmd
            else cmd[cmd.index("--outdir") + 1]
        )
        (out / "opentrader_acme-0.1.0-py3-none-any.whl").write_bytes(b"wheel")
        return 0, "Successfully built"

    wheel = build_plugin(folder, report=report, runner=runner)
    assert wheel == folder / "dist" / "opentrader_acme-0.1.0-py3-none-any.whl"
    assert "--wheel" in ran[0] and str(folder) in ran[0]
    with pytest.raises(KitError, match="didn't build: boom"):
        build_plugin(folder, tmp_path / "out", report=report, runner=lambda c, w: (1, "x\nboom\n"))


def test_check_says_what_opentrader_would_trip_on(tmp_path):
    folder = new_plugin("acme", "connector", tmp_path, ["broker"])
    manifest = folder / "src" / "opentrader_acme" / "opentrader-plugin.toml"
    text = manifest.read_text()
    manifest.write_text(
        text.replace('"broker@1"', '"broker@2", "notifier@1"').replace(">=0.1", ">=9")
    )
    pyproject = folder / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text().replace('acme = "opentrader_acme', 'acme-x = "opentrader_acme')
    )
    (folder / "tests" / "test_contracts.py").write_text("def test_no():\n    assert False\n")
    problems = check_plugin(folder).problems
    assert "requires opentrader>=9, but this is opentrader 0.1.0" in problems
    assert "entry point 'acme-x' has no [[connectors]] entry in the manifest" in problems
    assert "the manifest lists connector 'acme', but no entry point makes it" in problems
    assert "entry point 'acme-x' makes connector 'acme'; name them the same" in problems
    assert any(p.startswith("tests fail: 1 failed") for p in problems)
    with pytest.raises(KitError, match="fix what check found first"):
        build_plugin(folder, report=check_plugin(folder, run_tests=False))
    pyproject.write_text(pyproject.read_text().replace("acme-x", "acme"))
    problems = check_plugin(folder, run_tests=False).problems
    assert "connector 'acme' was built for broker@2; this opentrader has broker@1" in problems
    assert "connector 'acme' says it implements notifier, but doesn't" in problems


def test_every_connector_package_here_checks_clean():
    for folder in sorted(PACKAGES.glob("opentrader-*")):
        if "opentrader.connectors" not in (folder / "pyproject.toml").read_text():
            continue
        report = check_plugin(folder, run_tests=False)
        assert report.problems == [], (folder.name, report.problems)


def test_a_new_pack_checks_and_zips_as_pack_install_reads_it(tmp_path):
    folder = new_plugin("momo", "pack", tmp_path)
    report = check_plugin(folder)
    assert report.problems == [] and report.shape == "pack" and report.name == "momo"
    assert "reads as opentrader pack install reads it: 4 items" in [w for _, w in report.lines]
    (folder / ".DS_Store").write_text("x")
    (folder / "notes.txt").write_text("not part of the pack")
    built = build_plugin(folder, report=report)
    assert built == folder / "dist" / "momo.zip"
    assert built.read_bytes() == zip_folder(folder)  # the same files zip the same
    names = zipfile.ZipFile(built).namelist()
    assert "pack.toml" in names and "notes.txt" not in names and ".DS_Store" not in names
    with read_pack(built.read_bytes(), Library()) as pack:
        assert {(i.kind, i.name) for i in pack.items} >= {("playbook", "momo"), ("command", "momo")}
    (folder / "playbooks" / "momo" / "PLAYBOOK.md").write_text("---\nname: other\n---\nhi\n")
    assert check_plugin(folder).problems


def test_the_plugins_command_runs_the_kit(tmp_path, capsys):
    assert cli.main(["plugins", "new", "momo", "--kind", "pack", "--dir", str(tmp_path)]) == 0
    assert cli.main(["plugins", "check", str(tmp_path / "momo")]) == 0
    out = capsys.readouterr().out
    assert "momo (a pack)" in out and "ok   reads as opentrader pack install" in out
    assert cli.main(["plugins", "pack", str(tmp_path / "momo"), "--out", str(tmp_path)]) == 0
    assert "opentrader pack install momo.zip" in capsys.readouterr().out
    assert (tmp_path / "momo.zip").is_file()
    assert cli.main(["plugins", "new", "Bad Name", "--dir", str(tmp_path)]) == 1
    assert cli.main(["plugins", "check", str(tmp_path / "nothing-here")]) == 1
