"""The settings schema: one AuthField per setting, asked for by `opentrader connect` and drawn
as the keys form on Settings › Connectors, with Test and needs sign-in again."""

from __future__ import annotations

import urllib.parse

import pytest

from opentrader import cli
from opentrader.cli import accounts
from opentrader.connectors import AuthField, ConnectorDescriptor, ConnectorRegistry
from opentrader.connectors.descriptor import ValidationResult
from opentrader.core.ports import Port
from opentrader.journal import Journal
from opentrader.surfaces.connectors_ui import ConnectorsPanel
from opentrader.surfaces.web import Snapshot, WebApp

HOST = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}
GOOD = "good-secret-1234"


class Acme:
    """A broker that takes a key id and secret; only GOOD works."""

    descriptor = ConnectorDescriptor(
        id="acme",
        title="Acme",
        ports=frozenset({Port.BROKER}),
        modes=frozenset({"paper", "live"}),
        auth_fields=(
            AuthField("key_id", "Key ID"),
            AuthField("secret", "Secret", secret=True),
            AuthField("feed", "Feed", required=False, kind="choice", choices=("a", "b")),
            AuthField("port", "Port", required=False, kind="number", default="4002"),
        ),
    )

    def __init__(self) -> None:
        self.tried: list[dict[str, str]] = []

    def validate(self, credentials, mode, **context):
        self.tried.append(dict(credentials))
        if credentials.get("secret") == GOOD:
            return ValidationResult(True, identity=f"account PA1 ({mode})")
        # a careless API that quotes the key back
        return ValidationResult(False, error=f"bad key {credentials.get('secret')}")

    def open(self, credentials, mode, **context):
        raise NotImplementedError


# -- the schema --------------------------------------------------------------------------


def test_a_field_checks_what_its_kind_allows():
    secret = AuthField("s", "Secret", secret=True)
    assert secret.kind == "secret" and AuthField("t", "T", kind="secret").secret
    port = AuthField("port", "Port", kind="number", default="587")
    assert port.parse("") == "587" and port.parse(" 465 ") == "465"
    with pytest.raises(ValueError, match="Port must be a whole number, such as 587"):
        port.parse("abc")
    feed = AuthField("feed", "Feed", required=False, kind="choice", choices=("iex", "sip"))
    assert feed.parse("SIP") == "sip" and feed.parse("") == ""
    with pytest.raises(ValueError, match="one of iex, sip"):
        feed.parse("opra")
    with pytest.raises(ValueError, match="one line") as caught:
        secret.parse("abc\ndef")
    assert "abc" not in str(caught.value)  # never quotes what was typed


@pytest.mark.parametrize(
    "kw, error",
    [
        ({"kind": "colour"}, "kind must be one of"),
        ({"kind": "choice"}, "choices go with kind choice"),
        ({"choices": ("a",)}, "choices go with kind choice"),
        ({"secret": True, "default": "x"}, "a secret has no default"),
        ({"kind": "number", "default": "lots"}, "must be a whole number"),
    ],
)
def test_a_schema_that_makes_no_sense_is_refused(kw, error):
    with pytest.raises(ValueError, match=error):
        AuthField("k", "K", **kw)


def test_connect_shows_choices_and_defaults_and_asks_again(monkeypatch, capsys):
    answers = iter(["seven", "", "c", "b"])
    asked: list[str] = []
    monkeypatch.setattr("builtins.input", lambda p: asked.append(p) or next(answers))
    port = AuthField("port", "Port", kind="number", default="4002")
    assert accounts._ask(port) == "4002"  # Enter after one bad answer
    assert asked == ["  Port (Enter for 4002): "] * 2
    assert "Port must be a whole number" in capsys.readouterr().out
    feed = Acme.descriptor.auth_fields[2]
    assert accounts._ask(feed) == "b"
    assert asked[-1] == "  Feed (a or b; optional, Enter to skip): "


# -- the keys form -----------------------------------------------------------------------


def web(tmp_path, refs=("acme:paper",), live=()):
    acme = Acme()
    connected: list[str] = []

    def registry():
        reg = ConnectorRegistry()
        reg.register(acme)
        return reg

    panel = ConnectorsPanel(
        lambda: list(refs),
        registry,
        live_enabled=lambda ref: ref in live,
        on_connected=connected.append,
    )
    app = WebApp(
        Journal(check_same_thread=False),
        snapshot=lambda: Snapshot(error="no broker"),
        place=lambda *a, **k: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        key="k3y",
        port=8700,
        connectors=panel,
    )
    return app, acme, connected


def page(app):
    r = app.handle("GET", "/settings/connectors", HOST)
    assert r.status == 200
    return r.body


def post(app, path, **form):
    r = app.handle("POST", path, HOST, urllib.parse.urlencode(form).encode())
    assert r.status == 303
    return urllib.parse.unquote(dict(r.headers)["Location"])


def test_the_form_is_drawn_from_the_schema(tmp_path, memory_keychain):
    app, _, _ = web(tmp_path)
    html = page(app)
    assert "Not connected" in html and "<details open><summary>Enter keys" in html
    assert '<input name="f_secret" type="password"' in html
    assert 'name="f_port" type="text" inputmode="numeric"' in html and 'placeholder="4002"' in html
    assert '<select name="f_feed"><option></option><option>a</option>' in html
    assert "Connect with Acme" not in html  # no OAuth for this one


def test_refused_keys_are_not_saved_or_shown(tmp_path, memory_keychain):
    app, acme, connected = web(tmp_path)
    back = post(
        app, "/settings/connectors/keys", ref="acme:paper", f_key_id="K1", f_secret="nope-1234"
    )
    assert "Not saved: acme:paper refused these keys" in back and "nope-1234" not in back
    assert memory_keychain.saved == {} and connected == []
    assert "nope-1234" not in page(app)
    back = post(
        app, "/settings/connectors/keys", ref="acme:paper", f_key_id="K1", f_secret=GOOD, f_port="x"
    )
    assert "Port must be a whole number" in back and acme.tried == [
        {"key_id": "K1", "secret": "nope-1234"}
    ]
    back = post(app, "/settings/connectors/keys", ref="acme:other", f_secret=GOOD)
    assert "isn't one this UI trades" in back


def test_good_keys_are_checked_saved_and_then_tested(tmp_path, memory_keychain):
    app, acme, connected = web(tmp_path)
    back = post(app, "/settings/connectors/keys", ref="acme:paper", f_key_id="K1", f_secret=GOOD)
    assert "Connected acme:paper: account PA1 (paper)" in back and GOOD not in back
    assert acme.tried[-1] == {"key_id": "K1", "secret": GOOD}  # no default saved for an option
    assert memory_keychain.saved == {
        ("opentrader", "acme:paper:key_id"): "K1",
        ("opentrader", "acme:paper:secret"): GOOD,
    }
    assert connected == ["acme:paper"]
    html = page(app)
    assert "API keys, from the OS keychain" in html and "Disconnect" in html
    assert GOOD not in html and "<summary>Enter new keys" in html
    assert "works: account PA1" in post(app, "/settings/connectors/test", ref="acme:paper")
    # the keys stop working at the broker: Test says so and the form opens again
    memory_keychain.saved[("opentrader", "acme:paper:secret")] = "revoked-999"
    back = post(app, "/settings/connectors/test", ref="acme:paper")
    assert "needs sign-in again" in back and "revoked-999" not in back
    html = page(app)
    assert 'class="bad">Needs sign-in again' in html and "<details open>" in html
    post(app, "/settings/connectors/keys", ref="acme:paper", f_key_id="K1", f_secret=GOOD)
    assert "Needs sign-in again" not in page(app)
    back = post(app, "/settings/connectors/disconnect", ref="acme:paper")
    assert "its keys are gone" in back and memory_keychain.saved == {}


def test_a_live_accounts_keys_wait_for_live_enable(tmp_path, memory_keychain):
    app, acme, _ = web(tmp_path, refs=("acme:live",))
    assert "only after <code>opentrader live enable acme:live</code>" in page(app)
    back = post(app, "/settings/connectors/keys", ref="acme:live", f_key_id="K", f_secret=GOOD)
    assert "only after" in back and acme.tried == [] and memory_keychain.saved == {}
    app, acme, _ = web(tmp_path, refs=("acme:live",), live=("acme:live",))
    back = post(app, "/settings/connectors/keys", ref="acme:live", f_key_id="K", f_secret=GOOD)
    assert "Connected acme:live: account PA1 (live)" in back


def test_an_account_that_needs_no_keys_has_no_form(tmp_path, memory_keychain):
    from opentrader.builtin.paper import PaperConnector

    def registry():
        reg = ConnectorRegistry()
        reg.register(PaperConnector())
        return reg

    panel = ConnectorsPanel(lambda: ["paper:main"], registry)
    [view] = panel.views()
    assert view.how == "Needs no keys" and view.fields == ()
