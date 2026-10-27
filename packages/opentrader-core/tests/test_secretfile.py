"""The encrypted secrets file: saved keys on a server with no OS keychain."""

from __future__ import annotations

import json
import threading

import pytest

from opentrader import cli
from opentrader.builtin.csvdata import CsvMarketData
from opentrader.connectors import (
    AuthField,
    ConnectorDescriptor,
    KeychainUnavailableError,
    credential_sources,
    forget_credentials,
    require_keychain,
    resolve_credentials,
    store_credentials,
)
from opentrader.connectors.credentials import _keyring, store_name
from opentrader.connectors.secretfile import FileSecrets, SecretsFileError, secrets_path
from opentrader.core import Port
from opentrader.core.paths import MODES_APPLY, home
from opentrader.testing import owner_only

KEY = "k" * 32
DESC = ConnectorDescriptor(
    id="acme-broker",
    title="Acme",
    ports=frozenset({Port.BROKER}),
    auth_fields=(
        AuthField("api_key", "API key", secret=True),
        AuthField("secret", "Secret", secret=True),
    ),
)
CSV = "date,open,high,low,close,volume\n2024-01-02,10,11,9,10.5,1000\n"


@pytest.fixture
def file_store(monkeypatch):
    monkeypatch.setenv("OPENTRADER_SECRETS", "file")
    monkeypatch.setenv("OPENTRADER_SECRETS_KEY", KEY)
    monkeypatch.delenv("OPENTRADER_SECRETS_KEY_FILE", raising=False)


def test_saved_keys_round_trip_encrypted(file_store, isolated_home):
    assert isinstance(_keyring(), FileSecrets) and store_name() == "the encrypted secrets file"
    written = store_credentials(DESC, "main", {"api_key": "AK-123", "secret": "shh-456"})
    assert written == ["acme-broker:main:api_key", "acme-broker:main:secret"]
    path = isolated_home / "secrets.json"
    assert path == secrets_path() and owner_only(path)
    text = path.read_text()
    # neither the values nor even the entries' names are in the clear
    for plain in ("AK-123", "shh-456", "acme-broker", "api_key"):
        assert plain not in text
    assert json.loads(text)["kdf"]["name"] == "scrypt"
    got = resolve_credentials(DESC, "main", environ={})
    assert got == {"api_key": "AK-123", "secret": "shh-456"}
    sources = credential_sources(DESC, "main", environ={})
    assert [s for _, s in sources] == ["keychain", "keychain"]
    assert forget_credentials(DESC, "main") == written
    assert resolve_credentials(
        DESC,
        "main",
        environ={"OPENTRADER_ACME_BROKER_API_KEY": "e", "OPENTRADER_ACME_BROKER_SECRET": "e"},
    )
    assert _keyring().count() == 0


def test_a_wrong_key_is_an_error_not_an_empty_store(file_store, monkeypatch):
    store_credentials(DESC, "main", {"api_key": "AK-123"})
    monkeypatch.setenv("OPENTRADER_SECRETS_KEY", "another key, long enough")
    with pytest.raises(SecretsFileError, match="wrong key"):
        _keyring().get_password("opentrader", "acme-broker:main:api_key")
    with pytest.raises(KeychainUnavailableError, match="wrong key"):
        require_keychain()
    with pytest.raises(KeychainUnavailableError, match="wrong key"):
        store_credentials(DESC, "main", {"secret": "s"})
    monkeypatch.setenv("OPENTRADER_SECRETS_KEY", KEY)
    assert resolve_credentials(DESC, "main", environ={"OPENTRADER_ACME_BROKER_SECRET": "x"})


def test_nothing_is_written_without_a_key(monkeypatch, isolated_home):
    monkeypatch.setenv("OPENTRADER_SECRETS", "file")
    monkeypatch.delenv("OPENTRADER_SECRETS_KEY", raising=False)
    monkeypatch.delenv("OPENTRADER_SECRETS_KEY_FILE", raising=False)
    with pytest.raises(KeychainUnavailableError, match="OPENTRADER_SECRETS_KEY"):
        store_credentials(DESC, "main", {"api_key": "AK-123"})
    with pytest.raises(KeychainUnavailableError, match="only encrypted"):
        require_keychain()
    assert not (isolated_home / "secrets.json").exists()
    assert _keyring().get_password("opentrader", "x") is None  # nothing saved: nothing found
    monkeypatch.setenv("OPENTRADER_SECRETS_KEY", "short")
    with pytest.raises(KeychainUnavailableError, match="too short"):
        require_keychain()


def test_the_key_can_come_from_a_file(monkeypatch, tmp_path, isolated_home):
    monkeypatch.setenv("OPENTRADER_SECRETS", "file")
    monkeypatch.delenv("OPENTRADER_SECRETS_KEY", raising=False)
    key = tmp_path / "secrets.key"
    key.write_text(KEY + "\n")
    key.chmod(0o440)  # a Docker or systemd secret: its group may read it
    monkeypatch.setenv("OPENTRADER_SECRETS_KEY_FILE", str(key))
    store_credentials(DESC, "main", {"api_key": "AK-123"})
    assert "OPENTRADER_SECRETS_KEY_FILE" in _keyring().describe()
    monkeypatch.setenv("OPENTRADER_SECRETS_KEY", KEY)  # the same key, given directly
    monkeypatch.delenv("OPENTRADER_SECRETS_KEY_FILE")
    assert _keyring().get_password("opentrader", "acme-broker:main:api_key") == "AK-123"
    monkeypatch.delenv("OPENTRADER_SECRETS_KEY")
    monkeypatch.setenv("OPENTRADER_SECRETS_KEY_FILE", str(tmp_path / "missing"))
    with pytest.raises(KeychainUnavailableError, match="can't be read"):
        require_keychain()


@pytest.mark.skipif(not MODES_APPLY, reason="checks POSIX file modes; Windows has none")
def test_a_key_file_anyone_can_read_is_refused(monkeypatch, tmp_path, isolated_home):
    monkeypatch.setenv("OPENTRADER_SECRETS", "file")
    monkeypatch.delenv("OPENTRADER_SECRETS_KEY", raising=False)
    key = tmp_path / "secrets.key"
    key.write_text(KEY + "\n")
    key.chmod(0o644)
    monkeypatch.setenv("OPENTRADER_SECRETS_KEY_FILE", str(key))
    with pytest.raises(KeychainUnavailableError, match="anyone on this machine can read"):
        store_credentials(DESC, "main", {"api_key": "AK-123"})
    assert not secrets_path().exists()
    key.chmod(0o600)
    store_credentials(DESC, "main", {"api_key": "AK-123"})


def test_doctor_fails_a_key_file_beside_the_secrets(monkeypatch, tmp_path, isolated_home):
    monkeypatch.setenv("OPENTRADER_SECRETS", "file")
    monkeypatch.delenv("OPENTRADER_SECRETS_KEY", raising=False)
    isolated_home.mkdir(parents=True, exist_ok=True)
    for key, ok in ((isolated_home / "secrets.key", False), (tmp_path / "secrets.key", True)):
        key.write_text(KEY + "\n")
        key.chmod(0o600)
        monkeypatch.setenv("OPENTRADER_SECRETS_KEY_FILE", str(key))
        check = cli.Checkup(echo=None)
        assert cli._doctor_secrets(check, remote=True) is ok
        assert any("inside" in t for level, t in check.lines if level == "fail") is not ok


@pytest.mark.skipif(not MODES_APPLY, reason="checks POSIX file modes; Windows has none")
def test_a_secrets_file_others_can_read_is_refused(file_store, isolated_home):
    store_credentials(DESC, "main", {"api_key": "AK-123"})
    (isolated_home / "secrets.json").chmod(0o644)
    with pytest.raises(KeychainUnavailableError, match="chmod 600"):
        require_keychain()
    (isolated_home / "secrets.json").chmod(0o600)
    require_keychain()


def test_two_writers_keep_both_entries(file_store):
    store = _keyring()
    store.set_password("opentrader", "warm", "up")  # the file's key is derived once

    def write(i):
        FileSecrets.from_env().set_password("opentrader", f"user{i}", str(i))

    threads = [threading.Thread(target=write, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [store.get_password("opentrader", f"user{i}") for i in range(8)] == [
        str(i) for i in range(8)
    ]


def test_it_is_picked_when_there_is_no_keychain(monkeypatch):
    import keyring
    from keyring.backends.fail import Keyring as Fail

    monkeypatch.delenv("OPENTRADER_SECRETS", raising=False)
    monkeypatch.setattr(keyring, "get_keyring", lambda: Fail())
    assert isinstance(_keyring(), FileSecrets)
    monkeypatch.setenv("OPENTRADER_SECRETS", "keyring")  # the keychain, and its errors
    assert _keyring() is keyring
    with pytest.raises(KeychainUnavailableError, match="no OS keychain"):
        require_keychain()


def test_connect_and_the_connectors_work_through_it(
    file_store, monkeypatch, capsys, tmp_path, isolated_home
):
    (tmp_path / "ABC.csv").write_text(CSV)
    it = iter([str(tmp_path)])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))
    assert cli.main(["connect", "csv:mine"]) == 0
    out = capsys.readouterr().out
    assert "Values go to the encrypted secrets file, encrypted" in out
    assert "Saved 1 values to the encrypted secrets file" in out
    assert str(tmp_path) not in (isolated_home / "secrets.json").read_text()
    data, _ = cli.open_connectors("csv:mine", None, None)
    assert isinstance(data, CsvMarketData)
    assert cli.main(["connectors", "--check", "csv:mine"]) == 0
    assert "from the encrypted secrets file" in capsys.readouterr().out
    assert cli.main(["disconnect", "csv:mine"]) == 0
    assert "Removed 1 saved values for csv:mine from the encrypted secrets file" in (
        capsys.readouterr().out
    )


def test_connect_without_a_key_says_how_to_set_one(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("OPENTRADER_SECRETS", "file")
    monkeypatch.delenv("OPENTRADER_SECRETS_KEY", raising=False)
    monkeypatch.delenv("OPENTRADER_SECRETS_KEY_FILE", raising=False)
    assert cli.main(["connect", "csv"]) == 1
    err = capsys.readouterr().err
    assert "OPENTRADER_SECRETS_KEY" in err and "OPENTRADER_CSV_DIRECTORY" in err


def test_doctor_reports_the_secrets_file(file_store, tmp_path, isolated_home):
    def lines():
        check = cli.Checkup(echo=None)
        cli.doctor(
            None,
            "csv",
            str(tmp_path),
            "paper",
            None,
            None,
            skip_model=True,
            check=check,
            server=cli.UiServer(),
        )
        return check.lines

    assert any(t.startswith("secrets in the encrypted secrets file") for _, t in lines())
    store_credentials(DESC, "main", {"api_key": "AK-123"})
    assert any("1 entry" in t for level, t in lines() if level == "ok")
    if not MODES_APPLY:
        return  # the rest checks a POSIX file mode; Windows has none
    (isolated_home / "secrets.json").chmod(0o640)
    assert any("chmod 600" in t for level, t in lines() if level == "fail")


def test_opentrader_home_moves_every_file(monkeypatch, tmp_path):
    from opentrader.surfaces.remote import login_problem

    monkeypatch.setenv("OPENTRADER_HOME", str(tmp_path / "data"))
    assert home() == cli.home() == tmp_path / "data"
    assert secrets_path() == tmp_path / "data" / "secrets.json"
    assert cli.halt_path() == tmp_path / "data" / "HALT"
    assert "no UI login" in login_problem(home())
    parser_default = cli.automation_path()
    assert parser_default == tmp_path / "data" / "automation.toml"
