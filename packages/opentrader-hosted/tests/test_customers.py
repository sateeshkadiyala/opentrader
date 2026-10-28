"""The roster, the customers' folders and keys, invites, and what an instance is given."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest
from opentrader_hosted import cli
from opentrader_hosted.customers import (
    INVITE_FOR,
    HostedError,
    Layout,
    Roster,
    check_name,
    check_pass_env,
)

from opentrader.connectors.secretfile import SecretsFileError
from opentrader.core.paths import MODES_APPLY
from opentrader.testing import owner_only


class Clock:
    def __init__(self) -> None:
        self.t = 1_800_000_000.0

    def __call__(self) -> float:
        return self.t


def mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.parametrize(
    "name", ["", "../bob", "..", "a/b", "Alice", "-a", "a.b", "a b", "1abc", "a" * 33, "bob\n"]
)
def test_a_name_is_a_safe_path_part_or_refused(name, tmp_path):
    with pytest.raises(HostedError):
        check_name(name)
    with pytest.raises(HostedError):
        Roster(Layout(tmp_path)).add(name)
    assert not (tmp_path / "homes").exists() or list((tmp_path / "homes").iterdir()) == []


def test_adding_a_customer_makes_private_folders_a_key_and_an_invite(tmp_path):
    layout = Layout(tmp_path / "root")
    roster = Roster(layout)
    code = roster.add("alice")
    for folder in (layout.root, layout.home("alice"), layout.keys, layout.run):
        assert mode(folder) == 0o700 or not MODES_APPLY
    assert owner_only(layout.key_file("alice")) and owner_only(layout.roster)
    assert code not in layout.roster.read_text()  # only its SHA-256
    assert roster.redeem(code).name == "alice" and roster.get("alice").state == "invited"
    assert roster.redeem(code + "x") is None and roster.redeem("") is None
    with pytest.raises(HostedError, match="already"):
        roster.add("alice")


def test_an_invite_works_once_and_for_three_days(tmp_path):
    clock = Clock()
    roster = Roster(Layout(tmp_path), clock)
    code = roster.add("alice")
    clock.t += INVITE_FOR - 1
    assert roster.redeem(code) is not None
    roster.used("alice", code)
    assert roster.redeem(code) is None and roster.get("alice").state == "active"
    again = roster.invite("alice")
    clock.t += INVITE_FOR
    assert roster.redeem(again) is None  # out of date
    fresh = roster.invite("alice")
    roster.set("alice", disabled=True)
    assert roster.redeem(fresh) is None  # disabled


def test_one_customers_key_never_opens_anothers_secrets(tmp_path):
    layout = Layout(tmp_path)
    roster = Roster(layout)
    roster.add("alice")
    roster.add("bob")
    assert layout.key_file("alice").read_text() != layout.key_file("bob").read_text()
    layout.store("alice").set_password("opentrader", "ui:totp", "ALICESECRET")
    raw = (layout.home("alice") / "secrets.json").read_text()
    assert "ALICESECRET" not in raw and owner_only(layout.home("alice") / "secrets.json")
    # bob's key against alice's file: an error, never her secrets
    (layout.home("bob") / "secrets.json").write_text(raw)
    (layout.home("bob") / "secrets.json").chmod(0o600)
    with pytest.raises(SecretsFileError, match="wrong key"):
        layout.store("bob").get_password("opentrader", "ui:totp")
    assert layout.store("alice").get_password("opentrader", "ui:totp") == "ALICESECRET"


def test_an_instance_gets_its_own_files_and_none_of_the_operators_keys(tmp_path):
    layout = Layout(tmp_path)
    roster = Roster(layout)
    roster.add("alice")
    operator = {
        "PATH": "/usr/bin",
        "ANTHROPIC_API_KEY": "sk-model",
        "APCA_API_KEY_ID": "operator-broker-key",
        "OPENTRADER_ALPACA_PAPER_KEY": "operator-broker-key",
        "OPENTRADER_JOURNAL": "/operator/journal.db",
        "OPENTRADER_SECRETS_KEY": "operator-secrets-key",
        "OPENTRADER_HOME": "/operator",
        "OPENTRADER_PAPER_ONLY": "0",
        "HOME": "/root",
        "EXTRA": "x",
    }
    env = layout.env(roster.get("alice"), (), operator)
    home = str(layout.home("alice"))
    assert env["PATH"] == "/usr/bin" and env["ANTHROPIC_API_KEY"] == "sk-model"
    assert env["OPENTRADER_HOME"] == home and env["HOME"] == home
    assert env["OPENTRADER_JOURNAL"] == str(layout.home("alice") / "journal.db")
    assert env["OPENTRADER_SECRETS"] == "file"
    assert env["OPENTRADER_SECRETS_KEY_FILE"] == str(layout.key_file("alice"))
    assert env["OPENTRADER_PAPER_ONLY"] == "1" and env["OPENTRADER_HOSTED"] == "1"
    assert not env["OPENTRADER_USAGE"].startswith(home)
    assert "operator-broker-key" not in json.dumps(env) and "OPENTRADER_SECRETS_KEY" not in env
    assert "EXTRA" not in env and "EXTRA" in layout.env(roster.get("alice"), ("EXTRA",), operator)
    roster.set("alice", live_allowed=True)
    assert "OPENTRADER_PAPER_ONLY" not in layout.env(roster.get("alice"), (), operator)
    (layout.root / "usage").mkdir()
    (layout.root / "usage" / "alice.toml").write_text("")
    usage = layout.env(roster.get("alice"), (), operator)["OPENTRADER_USAGE"]
    assert Path(usage).parts[-2:] == ("usage", "alice.toml")


def test_an_instance_gets_the_operators_oauth_app_for_connect_with_alpaca(tmp_path):
    layout = Layout(tmp_path / "root")
    roster = Roster(layout)
    roster.add("alice")
    operator = {
        "OPENTRADER_ALPACA_OAUTH_CLIENT_ID": "app-id",
        "OPENTRADER_ALPACA_OAUTH_CLIENT_SECRET": "app-secret",
        "OPENTRADER_ALPACA_PAPER_KEY": "operator-broker-key",
        "OPENTRADER_ALPACA_OAUTH_CLIENT_ID_X": "not-it",
    }
    env = layout.env(roster.get("alice"), (), operator)
    assert env["OPENTRADER_ALPACA_OAUTH_CLIENT_ID"] == "app-id"
    assert env["OPENTRADER_ALPACA_OAUTH_CLIENT_SECRET"] == "app-secret"
    assert "operator-broker-key" not in json.dumps(env) and "not-it" not in json.dumps(env)


@pytest.mark.parametrize("name", ["OPENTRADER_JOURNAL", "opentrader_home", "BAD-NAME", ""])
def test_pass_env_never_takes_opentraders_own(name):
    with pytest.raises(HostedError):
        check_pass_env((name,))
    assert check_pass_env(("HTTPS_PROXY",)) == ("HTTPS_PROXY",)


def test_a_socket_path_too_long_is_refused(tmp_path):
    layout = Layout(tmp_path, run=tmp_path / ("x" * 120))
    with pytest.raises(HostedError, match="--run-dir"):
        layout.socket("alice")


def test_removing_keeps_or_deletes_the_data_as_told(tmp_path):
    layout = Layout(tmp_path)
    roster = Roster(layout)
    roster.add("alice")
    roster.add("bob")
    (layout.home("alice") / "journal.db").write_text("trades")
    kept = roster.remove("alice", keep_data=True)
    assert (kept / "home" / "journal.db").read_text() == "trades"
    assert (kept / "secrets.key").exists() and not layout.home("alice").exists()
    assert roster.remove("bob", keep_data=False) is None
    assert not layout.home("bob").exists() and not layout.key_file("bob").exists()
    assert roster.all() == {}
    roster.add("alice")  # the name can be used again, with a new key
    assert layout.key_file("alice").read_text() != (kept / "secrets.key").read_text()


def test_the_operators_commands(tmp_path, capsys, monkeypatch):
    root = ["--root", str(tmp_path / "r")]
    assert cli.main(["user", "list", *root]) == 0
    assert "No customers" in capsys.readouterr().out
    url = ["--public-url", "https://hosted.example"]
    assert cli.main(["user", "add", "alice", *root, *url]) == 0
    out = capsys.readouterr().out
    assert "paper only" in out and "https://hosted.example/setup?invite=" in out
    assert cli.main(["user", "add", "../bob", *root]) == 1
    assert "can't be a customer name" in capsys.readouterr().err
    assert cli.main(["user", "add", "bob", "--allow-live", *root]) == 0
    assert "Their setup code" in capsys.readouterr().out
    assert cli.main(["user", "list", *root]) == 0
    out = capsys.readouterr().out
    assert "alice" in out and "invited" in out and "live allowed" in out and "stopped" in out
    assert cli.main(["user", "disable", "alice", *root]) == 0
    assert cli.main(["user", "live", "bob", "off", *root]) == 0
    layout = Layout(tmp_path / "r")
    assert Roster(layout).get("alice").disabled and not Roster(layout).get("bob").live_allowed
    assert cli.main(["user", "enable", "alice", *root]) == 0
    assert not Roster(layout).get("alice").disabled
    # remove wants keep or delete said, and the name typed
    with pytest.raises(SystemExit):
        cli.main(["user", "remove", "alice", *root])
    monkeypatch.setattr("builtins.input", lambda prompt: "nope")
    assert cli.main(["user", "remove", "alice", "--delete-data", *root]) == 1
    assert layout.home("alice").exists() and Roster(layout).get("alice").disabled
    monkeypatch.setattr("builtins.input", lambda prompt: "alice")
    assert cli.main(["user", "remove", "alice", "--delete-data", *root]) == 0
    assert not layout.home("alice").exists()
    assert cli.main(["user", "remove", "bob", "--keep-data", "--yes", *root]) == 0
    assert "removed" in capsys.readouterr().out


def test_exec_runs_opentrader_as_the_customer(tmp_path, capsys, monkeypatch):
    import subprocess

    root = ["--root", str(tmp_path / "r")]
    assert cli.main(["user", "add", "alice", *root]) == 0
    ran = []

    def run(cmd, env, cwd, check):
        ran.append((cmd, env, cwd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("APCA_API_KEY_ID", "operator-key")
    assert cli.main(["exec", "alice", *root, "--", "live", "enable", "alpaca:live"]) == 0
    cmd, env, cwd = ran[-1]
    assert cmd[-3:] == ["live", "enable", "alpaca:live"] and Path(cwd).parts[-2:] == (
        "homes",
        "alice",
    )
    assert env["OPENTRADER_PAPER_ONLY"] == "1" and "APCA_API_KEY_ID" not in env
    assert "paper only" in capsys.readouterr().err
    assert cli.main(["exec", "bob", *root, "--", "doctor"]) == 1
    assert cli.main(["exec", "alice", *root]) == 2


def test_a_socket_path_too_long_reads_as_stopped(tmp_path, capsys):
    # macOS temp folders are deep: listing customers mustn't fail on a path no desk can use
    root = ["--root", str(tmp_path / "r"), "--run-dir", str(tmp_path / ("d" * 120))]
    assert cli.main(["user", "add", "alice", *root]) == 0
    capsys.readouterr()
    assert cli.main(["user", "list", *root]) == 0
    assert "stopped" in capsys.readouterr().out
