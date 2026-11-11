"""Starter kits: a desk for one way of trading, set up in one step that loosens nothing, with a
readiness checklist worked out from the real state and shown by `kits`, `setup`, `doctor` and
Get started."""

from __future__ import annotations

import os
import urllib.parse

import pytest

from opentrader import cli
from opentrader.cli.checks import Checkup, _doctor_kit
from opentrader.cli.common import connector_registry, extras, library, plugin_ids
from opentrader.cli.kits import checklist, chosen_kit, kit_steps, kits
from opentrader.connectors import ConnectorRef
from opentrader.firstrun import apply_settings, load_settings, setup
from opentrader.journal import Journal
from opentrader.kits import DeskState, KitError, load_kits, read_kit, readiness, ready
from opentrader.surfaces.kits_ui import KitPanel
from opentrader.surfaces.web import Snapshot, WebApp
from opentrader.triggers.config import AutomationConfig

HOST = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}


def test_every_shipped_kit_starts_on_paper_with_parts_that_exist():
    found = load_kits()
    assert list(found) == ["learn-paper", "swing-alpaca", "options-wheel", "follow-discord"]
    registry, books, extra, ids = connector_registry(), library(), extras(), plugin_ids()
    for kit in found.values():
        connector = registry.get(ConnectorRef.parse(kit.broker).connector)
        assert "paper" in connector.descriptor.modes, kit.name
        assert kit.playbook in books.playbooks, kit.name
        assert set(kit.automations) <= set(extra.automations), kit.name
        assert set(kit.plugins) <= ids, kit.name
    assert extra.automations["wheel-check"].days == "mondays"
    assert "wheel" in extra.watchlists


@pytest.mark.parametrize(
    "body, why",
    [
        ('title = "t"\nsummary = "s"\nbroker = "alpaca:live"\n', "real-money account"),
        ('title = "t"\nsummary = "s"\nbroker = "paper"\nconnect = ["x:live-ira"]\n', "never"),
        ('title = "t"\nsummary = "s"\nbroker = "paper"\nneeds = ["margin"]\n', "no need called"),
        ('title = "t"\nsummary = "s"\nbroker = "paper"\nrisk = { a = 1 }\n', "unknown settings"),
    ],
)
def test_a_kit_never_starts_on_real_money_or_changes_limits(tmp_path, body, why):
    path = tmp_path / "k.toml"
    path.write_text(body)
    with pytest.raises(KitError, match=why):
        read_kit(path)


def test_the_checklist_comes_from_the_desk_as_it_is():
    wheel = load_kits()["options-wheel"]
    state = DeskState(
        model="anthropic:x",
        model_missing_key="ANTHROPIC_API_KEY",
        connected={"alpaca:paper": False},
        playbooks=frozenset({"swing", "wheel"}),
        plugins_off=frozenset({"alpaca"}),
    )
    items = {i.key: i for i in readiness(wheel, state)}
    assert [k for k, i in items.items() if not i.done] == [
        "model",
        "plugin:alpaca",
        "keys:alpaca:paper",
        "broker",
        "options",
        "notify",
        "automation:wheel-check",
    ]
    assert items["options"].how.startswith('add "option" to `asset_classes` in risk.toml')
    assert ready(list(items.values())) == (2, 8)  # notify is optional
    done = DeskState(
        model="ollama:q",
        broker="alpaca:paper",
        connected={"alpaca:paper": True},
        playbooks=frozenset({"wheel"}),
        asset_classes=frozenset({"equity", "option"}),
        jobs_from=frozenset({"wheel-check"}),
    )
    assert ready(readiness(wheel, done)) == (8, 8)


def test_using_a_kit_sets_defaults_adds_its_jobs_and_loosens_nothing(isolated_home, capsys):
    assert cli.main(["plugins", "disable", "alpaca"]) == 0
    assert cli.main(["kits", "use", "options-wheel"]) == 0
    out = capsys.readouterr().out
    assert "Options wheel (options-wheel):" in out and "todo Turn on options" in out
    settings = load_settings()
    assert (settings["kit"], settings["broker"], settings["playbook"]) == (
        "options-wheel",
        "alpaca:paper",
        "wheel",
    )
    assert chosen_kit() == "options-wheel"
    [job] = AutomationConfig.load(isolated_home / "automation.toml").jobs
    assert (job.automation, job.plugin, job.watchlist) == ("wheel-check", "starter", "wheel")
    assert "plugin:alpaca" not in {i.key for i in checklist(kits()["options-wheel"]) if not i.done}
    assert not (isolated_home / "risk.toml").exists()  # options stay off until you turn them on
    assert os.environ["OPENTRADER_BROKER"] == "alpaca:paper"
    assert cli.main(["kits", "use", "options-wheel"]) == 0  # again: the job isn't added twice
    assert len(AutomationConfig.load(isolated_home / "automation.toml").jobs) == 1
    assert cli.main(["kits", "use", "nope"]) == 2


def test_a_kits_defaults_never_win_over_the_environment(isolated_home, monkeypatch):
    assert cli.main(["kits", "use", "swing-alpaca"]) == 0
    env = {"OPENTRADER_BROKER": "ibkr:paper"}
    apply_settings(env)
    assert env["OPENTRADER_BROKER"] == "ibkr:paper" and env["OPENTRADER_PLAYBOOK"] == "swing"
    env = {}
    apply_settings(env)
    assert env["OPENTRADER_BROKER"] == "alpaca:paper"
    assert load_settings()["saved_keys"] == []


def test_setup_offers_the_kits_and_says_whats_left(isolated_home, monkeypatch):
    lines: list[str] = []
    answers = iter(["9", "2"])
    code = setup(
        "ollama:qwen3:8b",
        check=lambda model: 0,
        ask=lambda prompt: next(answers),
        out=lines.append,
        environ={},
        kits=kit_steps(),
    )
    text = "\n".join(lines)
    assert code == 0 and "Step 2 of 3: a starter kit" in text
    assert "  2) Swing trader on Alpaca: A free Alpaca paper account" in text
    assert "Type a number from 1 to 4." in text
    assert "Still to do for this kit" in text
    assert "  - Connect alpaca:paper: opentrader connect alpaca:paper" in text
    assert load_settings()["model"] == "ollama:qwen3:8b" and chosen_kit() == "swing-alpaca"
    lines.clear()
    assert (
        setup(
            "ollama:x",
            check=lambda m: 0,
            out=lines.append,
            environ={},
            kits=kit_steps(),
            kit="nope",
        )
        == 1
    )
    assert "no starter kit called nope" in "\n".join(lines)


def test_doctor_lists_the_kits_checklist(isolated_home):
    check = Checkup(echo=None)
    _doctor_kit(check)
    assert check.lines == []  # no kit, nothing to say
    cli.main(["kits", "use", "learn-paper"])
    _doctor_kit(check)
    assert check.lines[0][1].startswith("Learn on paper (learn-paper): ")
    assert check.failed == 0  # what's left is a note, never a failure


def web(tmp_path, use=None, chosen=None):
    panel = KitPanel(lambda: list(kits().values()), lambda: chosen, checklist, use=use)
    return WebApp(
        Journal(check_same_thread=False),
        snapshot=lambda: Snapshot(error="no broker"),
        place=lambda *a, **k: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        key="k3y",
        port=8700,
        kits=panel,
    )


def test_get_started_picks_a_kit_and_shows_its_checklist(isolated_home, tmp_path):
    used = []
    app = web(tmp_path, use=lambda name: used.append(name) or ["summary", "added the job"])
    html = app.handle("GET", "/start", HOST).body
    assert "<h2>Pick a starter kit</h2>" in html and html.count("Use this kit") == 4
    r = app.handle("POST", "/start/kit", HOST, urllib.parse.urlencode({"kit": "x"}).encode())
    said = urllib.parse.unquote(dict(r.headers)["Location"])
    assert used == ["x"] and "Added the job." in said and "Restart opentrader ui" in said
    html = web(tmp_path, chosen="follow-discord").handle("GET", "/start", HOST).body
    assert (
        "Starter kit: Follow a Discord channel</strong>" in html
        and "Read a Discord channel" in html
    )
    assert "<code>opentrader connect discord:main</code>" in html
    assert "<summary>Another starter kit</summary>" in html
    assert "<code>opentrader kits use learn-paper</code>" in html  # this UI can't set one up


def test_the_desk_points_at_the_kits_even_after_get_started_is_gone(isolated_home, tmp_path):
    app = web(tmp_path)
    app.journal.record("onboarding_done", {})
    html = app.handle("GET", "/", HOST).body
    assert "<strong>Starter kits</strong>" in html and 'href="/start">Pick one</a>' in html
    html = web(tmp_path, chosen="options-wheel").handle("GET", "/", HOST).body
    assert "Starter kit: Options wheel</strong>" in html
    assert "ready. Next: " in html
    app.handle("POST", "/start/kit/hide", HOST, b"")
    assert "Starter kit" not in app.handle("GET", "/", HOST).body
