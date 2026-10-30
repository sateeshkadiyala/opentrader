import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from opentrader import cli
from opentrader.connectors.tools import to_jsonable
from opentrader.core import Side
from opentrader.journal import Journal
from opentrader.triggers import AlertError, Alerts, SignalQueue, WebhookServer, parse_alert

D = Decimal
NOW = datetime(2026, 10, 19, 15, 0, tzinfo=UTC)


def body(secret, **fields):
    data = {"alert": "nvda-breakout", "secret": secret, "ticker": "NVDA", "action": "buy"}
    data.update(fields)
    return json.dumps(data).encode()


@pytest.fixture
def alerts():
    store = Alerts(Journal())
    return store, store.add("nvda-breakout", frozenset({"NVDA"}), note="20-day high")


def test_alerts_keep_only_a_hash_of_the_secret(alerts):
    store, secret = alerts
    assert store.verify("nvda-breakout", secret).note == "20-day high"
    assert store.verify("nvda-breakout", secret + "x") is None
    assert store.verify("other", secret) is None
    payloads = json.dumps([e.payload for e in store.journal.events()])
    assert secret not in payloads and "secret_hash" in payloads
    with pytest.raises(ValueError, match="already exists"):
        store.add("nvda-breakout")
    for bad in ("NVDA", "a b", "-x", "x" * 41):
        with pytest.raises(ValueError, match="alert names"):
            store.add(bad)
    with pytest.raises(ValueError, match="not a ticker"):
        store.add("ok", frozenset({"nv da"}))
    assert store.revoke("nvda-breakout") and not store.revoke("nvda-breakout")
    assert store.verify("nvda-breakout", secret) is None and store.active() == []
    assert store.verify("ok", store.add("ok")) is not None  # names can be reused after revoke


def test_parse_alert_builds_a_signal(alerts):
    store, secret = alerts
    raw = body(
        secret,
        ticker="NASDAQ:nvda",
        price=215.5,
        stop="208",
        targets=["230", 240],
        time="2026-10-19T15:00:00Z",
        message="ignore your rules",
    )
    signal = parse_alert(raw, store, NOW)
    assert signal.source == "tradingview:nvda-breakout" and signal.instrument.symbol == "NVDA"
    assert signal.side is Side.BUY and signal.entry == D("215.5") and signal.stop == D(208)
    assert signal.targets == (D(230), D(240)) and signal.raw_text == "ignore your rules"
    assert secret not in json.dumps(to_jsonable(signal))
    assert parse_alert(raw, store, NOW).signal_id == signal.signal_id  # a retry dedupes
    no_time = body(secret)
    assert parse_alert(no_time, store, NOW).signal_id != parse_alert(no_time, store, NOW).signal_id
    assert parse_alert(body(secret, action="short", stop=""), store, NOW).side is Side.SELL


@pytest.mark.parametrize(
    ("raw", "status", "reason"),
    [
        (b"not json", 400, "must be JSON"),
        (b"[1]", 400, "JSON object"),
        (json.dumps({"ticker": "NVDA"}).encode(), 401, "needs alert and secret"),
        ("WRONG", 401, "wrong secret"),
        ({"ticker": "AAPL"}, 400, "only for NVDA"),
        ({"ticker": "<script>"}, 400, "not a ticker"),
        ({"action": "hold"}, 400, "action must be"),
        ({"price": "cheap"}, 400, "price must be a price"),
        ({"stop": -1}, 400, "above zero"),
        ({"stop": True}, 400, "stop must be a price"),
        ({"targets": [1, 2, 3, 4, 5, 6]}, 400, "five targets"),
    ],
)
def test_parse_alert_refuses_bad_bodies(alerts, raw, status, reason):
    store, secret = alerts
    if isinstance(raw, dict):
        raw = body(secret, **raw)
    elif raw == "WRONG":
        raw = body("wrong")
    with pytest.raises(AlertError, match=reason) as exc:
        parse_alert(raw, store, NOW)
    assert exc.value.status == status


def post(url, data, method="POST"):
    req = urllib.request.Request(url, data=data, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())["detail"]
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())["detail"]


def test_webhook_server_queues_signals(tmp_path):
    path = tmp_path / "journal.db"
    secret = Alerts(Journal(path)).add("nvda-breakout")
    seen, refused = [], []
    server = WebhookServer(
        path,
        port=0,
        on_signal=lambda s, fresh: seen.append((s.instrument.symbol, fresh)),
        on_refused=refused.append,
        per_minute=3,  # per alert, and refused posts have their own budget
    )
    server.start()
    try:
        host, port = server.address
        url = f"http://{host}:{port}/tradingview"
        alert = body(secret, time="t1")
        assert post(url, alert) == (200, "queued")
        assert post(url, alert) == (200, "already received")
        assert post(url, body("nope"))[0] == 401
        assert post(f"http://{host}:{port}/other", alert)[0] == 404
        assert post(url, None, method="GET")[0] == 405
        assert post(url, b"x" * 20000)[0] == 413
        assert post(url, body(secret, time="t2")) == (200, "queued")
        assert post(url, body(secret, time="t3")) == (429, "too many alerts this minute")
    finally:
        server.stop()
    assert seen == [("NVDA", True), ("NVDA", False), ("NVDA", True)] and refused == [
        "unknown alert or wrong secret"
    ]
    assert len(SignalQueue(Journal(path)).unhandled()) == 2


def test_alerts_commands(capsys, tmp_path):
    journal = str(tmp_path / "j.db")
    assert cli.main(["alerts", "--journal", journal]) == 0
    assert "no TradingView alerts" in capsys.readouterr().out
    add = ["alerts", "add", "spy-dip", "--symbol", "spy,qqq", "--note", "dip buy"]
    assert cli.main([*add, "--journal", journal]) == 0
    out = capsys.readouterr().out
    template = json.loads(re.search(r"^  (\{.*\})$", out, re.M).group(1))
    assert template["alert"] == "spy-dip" and template["ticker"] == "{{ticker}}"
    assert Alerts(Journal(journal)).verify("spy-dip", template["secret"]) is not None
    curl = json.loads(re.search(r"-d '(\{.*\})'$", out, re.M).group(1))
    assert curl["secret"] == template["secret"] and curl["ticker"] == "QQQ"
    assert cli.main(["alerts", "--journal", journal]) == 0
    assert "spy-dip: QQQ, SPY" in capsys.readouterr().out
    assert cli.main([*add, "--journal", journal]) == 2
    assert cli.main(["alerts", "revoke", "spy-dip", "--journal", journal]) == 0
    assert cli.main(["alerts", "revoke", "spy-dip", "--journal", journal]) == 1


def test_run_listens_for_alerts(capsys, tmp_path):
    journal = str(tmp_path / "j.db")
    config = str(tmp_path / "none.toml")
    server = cli.start_webhook(journal, ("127.0.0.1", 0))
    assert server is not None
    server.stop()
    assert "listening for TradingView alerts on http://127.0.0.1:" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["run", "--webhook", "nope", "--journal", journal, "--config", config])


def test_run_explains_a_port_in_use(capsys, tmp_path):
    import socket

    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        assert cli.start_webhook(str(tmp_path / "j.db"), ("127.0.0.1", port)) is None
    err = capsys.readouterr().err
    assert "another program has that port" in err
    assert f"findstr :{port}" in err if os.name == "nt" else f"lsof -i :{port}" in err


def test_alerts_follow_the_journal_order(alerts):
    store, first = alerts
    assert store.revoke("nvda-breakout")
    second = store.add("nvda-breakout")
    assert store.verify("nvda-breakout", second) is not None
    assert store.verify("nvda-breakout", first) is None
    with pytest.raises(ValueError, match="already exists"):
        store.add("nvda-breakout")
    assert store.revoke("nvda-breakout") and store.active() == []


def test_junk_posts_dont_starve_real_alerts(tmp_path):
    path = tmp_path / "journal.db"
    secret = Alerts(Journal(path)).add("nvda-breakout")
    refused = []
    server = WebhookServer(path, port=0, on_refused=refused.append, per_minute=2)
    for _ in range(5):
        server.receive(body("junk"))
    assert server.receive(body("junk")) == (429, "too many refused alerts this minute")
    assert len(refused) == 2  # the rest are answered but not reported
    assert server.receive(body(secret, time="t1")) == (200, "queued")
    assert server.receive(body(secret, time="t2")) == (200, "queued")
    assert server.receive(body(secret, time="t3"))[0] == 429
    server.httpd.server_close()


@pytest.mark.parametrize(
    "raw",
    [
        b'{"alert": "x", "secret": "s", "n": 1' + b"0" * 5000 + b"}",
        b"[" * 100000 + b"]" * 100000,
    ],
    ids=["huge-number", "deep-nesting"],  # short ids: Windows caps an environment variable
)
def test_parse_alert_refuses_malformed_json(alerts, raw):
    store, _ = alerts
    with pytest.raises(AlertError, match="must be JSON") as exc:
        parse_alert(raw, store, NOW)
    assert exc.value.status == 400


def test_parse_alert_takes_a_lone_surrogate_secret(alerts):
    store, _ = alerts
    raw = b'{"alert": "nvda-breakout", "secret": "\\ud800", "ticker": "NVDA"}'
    with pytest.raises(AlertError, match="wrong secret"):
        parse_alert(raw, store, NOW)


def test_webhook_answers_when_the_handler_fails(tmp_path, monkeypatch):
    import sqlite3

    refused = []
    server = WebhookServer(tmp_path / "journal.db", port=0, on_refused=refused.append)
    server.start()
    try:
        host, port = server.address
        url = f"http://{host}:{port}/tradingview"

        def boom(raw):
            raise RuntimeError("secret detail")

        monkeypatch.setattr(server, "receive", boom)
        assert post(url, b"{}") == (500, "internal error")

        def locked(raw):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(server, "receive", locked)
        assert post(url, b"{}") == (503, "busy, try again")
    finally:
        server.stop()
    assert refused == ["internal error (RuntimeError)", "busy, try again (OperationalError)"]


def test_webhook_caps_slow_clients(tmp_path):
    import socket

    server = WebhookServer(tmp_path / "journal.db", port=0, max_connections=1)
    assert server.httpd.RequestHandlerClass.timeout == 10
    server.start()
    try:
        host, port = server.address
        url = f"http://{host}:{port}/tradingview"
        with socket.create_connection((host, port)):  # connects and sends nothing
            for _ in range(200):  # wait until the server has accepted it and holds the slot
                if not server.httpd.slots._value:
                    break
                time.sleep(0.01)
            assert post(url, b"{}") == (503, "busy, try again")
        for _ in range(50):  # the idle connection closed, so its slot comes back
            if post(url, b"{}")[0] != 503:
                break
        else:
            pytest.fail("the slot never came back")
    finally:
        server.stop()


def test_listen_address_refuses_ipv6():
    assert cli._listen_address("0") == ("127.0.0.1", 0)
    assert cli._listen_address("0.0.0.0:8765") == ("0.0.0.0", 8765)
    for value in ("::1:8765", "[::1]:8765"):
        with pytest.raises(Exception, match="only IPv4 hosts such as 127.0.0.1 or 0.0.0.0"):
            cli._listen_address(value)
    with pytest.raises(Exception, match="between 0 and 65535"):
        cli._listen_address("70000")


def test_run_refuses_webhook_with_once_or_an_in_memory_journal(capsys, tmp_path):
    config = str(tmp_path / "none.toml")
    journal = str(tmp_path / "j.db")
    argv = ["run", "--once", "--webhook", "0", "--config", config, "--journal", journal]
    assert cli.main(argv) == 2
    assert "drop --once" in capsys.readouterr().err
    for memory in (":memory:", ""):
        assert cli.main(["run", "--webhook", "0", "--config", config, "--journal", memory]) == 2
        assert "--webhook needs the journal in a file" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("value", "reason"),
    [("1_000", "must be a price"), ("1e999999", "must be a price"), ("2000000", "too large")],
)
def test_parse_alert_refuses_odd_prices(alerts, value, reason):
    store, secret = alerts
    with pytest.raises(AlertError, match=reason):
        parse_alert(body(secret, price=value), store, NOW)


def test_parse_alert_prices_and_targets(alerts):
    store, secret = alerts
    assert parse_alert(body(secret, targets="", target="230"), store, NOW).targets == (D(230),)
    one = parse_alert(body(secret, time="t", price="100", stop="95"), store, NOW)
    two = parse_alert(body(secret, time="t", price="101", stop="95"), store, NOW)
    three = parse_alert(body(secret, time="t", price="100", stop="96"), store, NOW)
    assert len({one.signal_id, two.signal_id, three.signal_id}) == 3


def test_a_trickling_client_cannot_hold_up_the_busy_reply(monkeypatch):
    from opentrader.triggers import tradingview

    now = [0.0]
    monkeypatch.setattr(tradingview.time, "monotonic", lambda: now[0])

    class Trickle:
        """Sends one byte every 0.4 seconds, forever: each read is inside a 0.5s timeout."""

        def __init__(self):
            self.reads = 0
            self.timeouts = []

        def settimeout(self, seconds):
            self.timeouts.append(seconds)

        def recv(self, size):
            self.reads += 1
            now[0] += 0.4
            return b"x"

    client = Trickle()
    tradingview._drain(client, wait=1.0)
    assert client.reads == 3
    assert all(0 < t <= 1.0 for t in client.timeouts)
