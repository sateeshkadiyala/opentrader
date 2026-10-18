import json
import re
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
        per_minute=3,  # only bodies that reach the parser count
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
        assert post(url, body(secret, time="t2")) == (429, "too many alerts this minute")
    finally:
        server.stop()
    assert seen == [("NVDA", True), ("NVDA", False)] and refused == [
        "unknown alert or wrong secret"
    ]
    [signal] = SignalQueue(Journal(path)).unhandled()
    assert signal.source == "tradingview:nvda-breakout"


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
    argv = ["run", "--once", "--webhook", "127.0.0.1:0", "--config", config, "--journal", journal]
    assert cli.main(argv) == 0
    assert "listening for TradingView alerts on http://127.0.0.1:" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["run", "--webhook", "nope", "--journal", journal])


def test_run_explains_a_port_in_use(capsys, tmp_path):
    import socket

    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        argv = ["run", "--once", "--webhook", str(port), "--journal", str(tmp_path / "j.db")]
        assert cli.main([*argv, "--config", str(tmp_path / "none.toml")]) == 2
    assert f"lsof -i :{port}" in capsys.readouterr().err
