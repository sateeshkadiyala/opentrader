import dataclasses
import json
import os
import time
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from opentrader_alpaca import AlpacaAdapter, AlpacaAuthError, AlpacaConnector
from opentrader_alpaca.fake import FakeAlpaca

from opentrader.connectors import ConnectorRegistry, MissingCredentialsError, resolve_credentials
from opentrader.core import (
    Instrument,
    OrderIntent,
    OrderStatus,
    OrderType,
    Side,
    Timeframe,
    TimeInForce,
)
from opentrader.testing import BrokerContract, MarketDataContract, contract_approval

D = Decimal
AAPL = Instrument("AAPL")


def adapter(fake=None, **kw):
    fake = fake or FakeAlpaca(AAPL=100)
    return AlpacaAdapter(fake.key_id, fake.secret, transport=fake.transport, **kw), fake


# -- the shared contracts, against the fake ------------------------------------------------


class TestAlpacaBrokerContract(BrokerContract):
    def make_broker(self):
        return adapter()[0]

    def resting_limit_price(self, broker, symbol):
        return D("50")

    def bracket_prices(self, broker, symbol):
        return D("50"), D("150")


class TestAlpacaMarketDataContract(MarketDataContract):
    unknown_symbol = "ZZZZ"

    def make_market_data(self):
        return adapter()[0]


# -- the shared contracts, against a real Alpaca paper account (opt-in) --------------------

LIVE = bool(os.environ.get("APCA_API_KEY_ID") and os.environ.get("OPENTRADER_ALPACA_LIVE_TESTS"))


@pytest.mark.skipif(not LIVE, reason="set APCA_API_* keys and OPENTRADER_ALPACA_LIVE_TESTS=1")
class TestAlpacaPaperAccountContract(BrokerContract):
    """Places and cancels real orders on your Alpaca PAPER account."""

    symbol = "SPY"

    def make_broker(self):
        creds = resolve_credentials(AlpacaConnector.descriptor, "paper")
        return AlpacaConnector().open(creds, "paper")

    def resting_limit_price(self, broker, symbol):
        price = broker.quote(Instrument(symbol))
        ref = price.last or price.bid or price.ask
        return (ref * D("0.5")).quantize(D("0.01"))

    def bracket_prices(self, broker, symbol):
        price = broker.quote(Instrument(symbol))
        ref = price.last or price.bid or price.ask
        return (ref * D("0.5")).quantize(D("0.01")), (ref * D("1.5")).quantize(D("0.01"))

    def settle(self, broker, order):
        for _ in range(20):  # Alpaca processes orders asynchronously
            current = {o.order_id: o for o in broker.orders()}.get(order.order_id, order)
            if current.status is not OrderStatus.PENDING and (
                current.broker_payload.get("alpaca_status") != "pending_cancel"
            ):
                return current
            time.sleep(0.5)
        return current


# -- mapping details -----------------------------------------------------------------------


def test_requests_carry_keys_and_use_paper_endpoints():
    a, fake = adapter()
    a.account()
    a.quote(AAPL)
    hosts = {r.url.host for r in fake.requests}
    assert hosts == {"paper-api.alpaca.markets", "data.alpaca.markets"}
    assert all(r.headers["APCA-API-KEY-ID"] == "PKTEST" for r in fake.requests)


def test_bad_keys_raise_an_auth_error():
    fake = FakeAlpaca(AAPL=100)
    a = AlpacaAdapter("wrong", "keys", transport=fake.transport)
    with pytest.raises(AlpacaAuthError):
        a.account()


def test_order_payload_and_mapping():
    a, fake = adapter()
    intent = OrderIntent(
        "alpaca:paper", AAPL, Side.BUY, D("2.50"), OrderType.LIMIT, limit_price=D("99.5")
    )
    order = a.submit(contract_approval(intent))
    body = json.loads(fake.requests[-1].content)
    assert body["qty"] == "2.5" and body["limit_price"] == "99.5" and body["type"] == "limit"
    assert body["time_in_force"] == "day" and body["client_order_id"].startswith("ot-")
    assert order.status is OrderStatus.OPEN and order.intent is intent
    assert order.submitted_at.tzinfo is not None
    listed = a.orders(OrderStatus.OPEN)[0]
    assert listed.intent.limit_price == D("99.5") and listed.intent.quantity == D("2.5")


def test_rejected_by_alpaca_becomes_a_rejected_order():
    a, _ = adapter(FakeAlpaca(cash=D(100), AAPL=100))
    order = a.submit(contract_approval(OrderIntent("alpaca:paper", AAPL, Side.BUY, D(5))))
    assert order.status is OrderStatus.REJECTED
    assert "buying power" in order.broker_payload["reason"]


def test_cancel_of_a_filled_order_returns_it_unchanged():
    a, _ = adapter()
    filled = a.submit(contract_approval(OrderIntent("alpaca:paper", AAPL, Side.BUY, D(1))))
    assert a.cancel(filled.order_id).status is OrderStatus.FILLED


def test_statuses_map_to_the_core_set():
    a, fake = adapter()
    order = a.submit(
        contract_approval(
            OrderIntent("alpaca:paper", AAPL, Side.BUY, D(1), OrderType.LIMIT, limit_price=D(50))
        )
    )
    for alpaca, ours in [
        ("pending_new", OrderStatus.PENDING),
        ("partially_filled", OrderStatus.PARTIALLY_FILLED),
        ("pending_cancel", OrderStatus.OPEN),
        ("expired", OrderStatus.EXPIRED),
        ("something_new", OrderStatus.OPEN),
    ]:
        fake.orders[order.order_id]["status"] = alpaca
        assert {o.order_id: o for o in a.orders()}[order.order_id].status is ours


def test_bars_follow_pagination_and_parse_timestamps():
    a, fake = adapter()
    start, end = datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 15, tzinfo=UTC)
    bars = a.bars(AAPL, Timeframe.D1, start, end)
    assert len(bars) == 3 and bars[0].ts < bars[-1].ts
    pages = [r for r in fake.requests if r.url.path.endswith("/bars")]
    assert len(pages) == 2 and pages[0].url.params["timeframe"] == "1Day"
    assert pages[0].url.params["start"] == "2026-10-01T00:00:00Z"
    assert pages[0].url.params["feed"] == "iex"


def test_zero_prices_mean_no_quote():
    a, fake = adapter()
    fake.prices["AAPL"] = D(0)
    with pytest.raises(LookupError):
        a.quote(AAPL)


def test_connector_registers_resolves_credentials_and_opens_live_on_the_live_endpoint():
    fake = FakeAlpaca(AAPL=100)
    reg = ConnectorRegistry()
    reg.register(AlpacaConnector(transport=fake.transport))
    env = {"APCA_API_KEY_ID": "PKTEST", "APCA_API_SECRET_KEY": "secret"}
    creds = resolve_credentials(AlpacaConnector.descriptor, "paper", environ=env, keyring_get=None)
    broker = reg.open("alpaca:paper", creds, "paper", account="paper")
    assert broker.account().account_ref == "alpaca:paper"
    # No account label: the default keychain entries, so the default account ref too.
    assert reg.open("alpaca", creds, "paper").account().account_ref == "alpaca:default"
    live = reg.open("alpaca:live", creds, "live", account="live")
    assert live.mode == "live" and broker.mode == "paper"
    assert str(live._trading.base_url).startswith("https://api.alpaca.markets")
    assert str(broker._trading.base_url).startswith("https://paper-api.alpaca.markets")
    assert live.account().account_number == "PA3FAKE0001"
    assert live.account().last_close_equity == Decimal("100000")
    with pytest.raises(MissingCredentialsError):
        resolve_credentials(AlpacaConnector.descriptor, "paper", environ={}, keyring_get=None)


def test_validate_reports_identity_or_error():
    fake = FakeAlpaca(AAPL=100)
    connector = AlpacaConnector(transport=fake.transport)
    good = connector.validate({"key_id": "PKTEST", "secret_key": "secret"}, "paper")
    assert good.ok and "PA3FAKE0001" in good.identity
    bad = connector.validate({"key_id": "x", "secret_key": "y"}, "paper")
    assert not bad.ok and "not authorized" in bad.error


def test_entry_point_is_installed():
    assert "alpaca" in ConnectorRegistry().discover()


# -- the CLI with an Alpaca paper account --------------------------------------------------


def test_chat_trades_on_alpaca_paper_end_to_end(monkeypatch, capsys, tmp_path):
    import opentrader_alpaca

    from opentrader import cli
    from opentrader.journal import Journal
    from opentrader.models import AssistantTurn, ToolCall

    fake = FakeAlpaca(AAPL=100)
    fake.now = datetime.now(UTC)  # the chat runs on the real clock, so the quote must be fresh
    original = opentrader_alpaca.AlpacaConnector.__init__
    monkeypatch.setattr(
        opentrader_alpaca.AlpacaConnector,
        "__init__",
        lambda self, transport=None: original(self, fake.transport),
    )
    monkeypatch.setenv("OPENTRADER_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("APCA_API_KEY_ID", "PKTEST")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "secret")
    args = {"symbol": "AAPL", "side": "buy", "quantity": 3}
    turns = [AssistantTurn(None, (ToolCall("c1", "propose_order", args, ""),)), AssistantTurn("ok")]

    class Gateway:
        def complete(self, **kwargs):
            return turns.pop(0)

    monkeypatch.setattr(cli.desk, "AisuiteGateway", Gateway)
    inputs = iter(["buy 3 apple", "y", "exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    journal = tmp_path / "journal.db"
    argv = ["chat", "--model", "m", "--broker", "alpaca:paper", "--journal", str(journal)]
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert "alpaca:paper" in out and "paper account alpaca:paper" in out
    assert fake.positions["AAPL"][0] == D(3)
    orders = Journal(journal).events(kind="order")
    assert orders[0].account_ref == "alpaca:paper"
    assert orders[0].payload["order"]["status"] == "filled"
    snapshots = [r for r in fake.requests if r.url.path.endswith("/snapshot")]
    assert snapshots, "quotes came from Alpaca's data API, not Yahoo"


def test_chat_without_alpaca_keys_says_which_to_set(monkeypatch, capsys, tmp_path):
    from opentrader import cli

    for var in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("opentrader.connectors.credentials._keyring_get", lambda: None)
    data, broker = cli.open_connectors(None, None, None, "alpaca:paper")
    assert (data, broker) == (None, None)
    assert "APCA_API_KEY_ID" in capsys.readouterr().err


# -- connect and connectors --check ----------------------------------------------------------


@pytest.fixture
def fake_alpaca(monkeypatch):
    import opentrader_alpaca

    fake = FakeAlpaca(AAPL=100)
    original = opentrader_alpaca.AlpacaConnector.__init__
    monkeypatch.setattr(
        opentrader_alpaca.AlpacaConnector,
        "__init__",
        lambda self, transport=None: original(self, fake.transport),
    )
    for var in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY"):
        monkeypatch.delenv(var, raising=False)
    return fake


def typed(monkeypatch, *values):
    """Answer connect's prompts; the secret goes through getpass, so it is never echoed."""
    asked = []

    def answer(prompt=""):
        asked.append(prompt)
        return values[len(asked) - 1]

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "SECRET:" + answer(prompt))
    return asked


def test_connect_alpaca_saves_keys_that_alpaca_accepts(
    monkeypatch, capsys, fake_alpaca, memory_keychain
):
    from opentrader import cli

    fake_alpaca.secret = "SECRET:secret"
    typed(monkeypatch, "PKTEST", "secret", "")
    assert cli.main(["connect", "alpaca:paper"]) == 0
    out = capsys.readouterr().out
    assert "Checked: Alpaca paper account" in out and "chat --broker alpaca:paper" in out
    assert memory_keychain.saved == {
        ("opentrader", "alpaca:paper:key_id"): "PKTEST",
        ("opentrader", "alpaca:paper:secret_key"): "SECRET:secret",
    }
    assert cli.main(["connectors", "--check", "alpaca:paper"]) == 0
    out = capsys.readouterr().out
    assert "API secret key: from the OS keychain" in out and "check: ok" in out
    assert "SECRET" not in out and "PKTEST" not in out


def test_connect_alpaca_refuses_bad_keys_and_saves_nothing(
    monkeypatch, capsys, fake_alpaca, memory_keychain
):
    from opentrader import cli

    typed(monkeypatch, "PKWRONG", "nope", "")
    assert cli.main(["connect", "alpaca:paper"]) == 1
    assert "nothing was saved" in capsys.readouterr().err
    assert memory_keychain.saved == {}


def test_environment_keys_win_and_connect_says_so(
    monkeypatch, capsys, fake_alpaca, memory_keychain
):
    from opentrader import cli

    fake_alpaca.secret = "SECRET:secret"
    monkeypatch.setenv("APCA_API_KEY_ID", "PKTEST")
    typed(monkeypatch, "PKTEST", "secret", "iex")
    assert cli.main(["connect", "alpaca:paper"]) == 0
    assert "APCA_API_KEY_ID is set in your environment" in capsys.readouterr().out
    assert cli.main(["connectors", "--check", "alpaca:paper"]) == 0
    out = capsys.readouterr().out
    assert "API key ID: from APCA_API_KEY_ID" in out
    assert "Market data feed: from the OS keychain" in out


# -- orders and positions placed outside opentrader -----------------------------------------


def raw_order(fake, **row):
    base = {
        "id": f"ext-{len(fake.orders)}",
        "client_order_id": "from-the-app",
        "symbol": "AAPL",
        "asset_class": "us_equity",
        "qty": "1",
        "filled_qty": "0",
        "filled_avg_price": None,
        "side": "buy",
        "type": "market",
        "time_in_force": "day",
        "limit_price": None,
        "stop_price": None,
        "status": "new",
        "submitted_at": "2026-10-15T14:00:00Z",
    }
    base.update(row)
    fake.orders[base["id"]] = base
    return base


def test_a_trailing_stop_from_the_app_does_not_break_trading():
    from opentrader.governance import OrderGate
    from opentrader.journal import Journal

    a, fake = adapter()
    raw_order(fake, type="trailing_stop", side="sell", stop_price="95", trail_percent="5")
    raw_order(fake, type="trailing_stop", side="sell", stop_price=None, trail_price="2")
    by_id = {o.order_id: o for o in a.orders()}
    first, second = by_id["ext-0"], by_id["ext-1"]
    assert first.intent.order_type is OrderType.STOP and first.intent.stop_price == D(95)
    assert first.broker_payload["alpaca_type"] == "trailing_stop"
    assert second.intent.order_type is OrderType.MARKET  # no stop level to show
    fake.now = datetime.now(UTC)  # the gate runs on the real clock, so the quote must be fresh
    gate = OrderGate(a, a, Journal(), approver=lambda ticket: True)
    res = gate.propose(OrderIntent("alpaca:paper", AAPL, Side.BUY, D(1)))
    assert res.outcome == "submitted"


def test_an_order_that_cannot_be_described_is_skipped_not_fatal():
    a, fake = adapter()
    raw_order(fake, side="sideways")
    raw_order(fake)
    assert len(a.orders()) == 1


def test_notional_orders_are_sized_from_a_price_not_one_share():
    a, fake = adapter()
    raw_order(fake, qty=None, notional="500")  # AAPL quotes at 100
    raw_order(fake, qty=None, notional="300", type="limit", limit_price="150")
    by_id = {o.order_id: o for o in a.orders()}
    market, limit = by_id["ext-0"], by_id["ext-1"]
    assert market.intent.quantity == D(5) and market.broker_payload["notional"] == "500"
    assert limit.intent.quantity == D(2)


def test_opg_and_cls_orders_keep_their_time_in_force():
    a, fake = adapter()
    raw_order(fake, time_in_force="opg")
    [order] = a.orders()
    assert order.broker_payload["alpaca_time_in_force"] == "opg"


def test_option_positions_are_options_not_shares(monkeypatch):
    from opentrader.core import AssetClass, OptionRight

    inst = AlpacaAdapter._instrument({"symbol": "AAPL261218C00190000", "asset_class": "us_option"})
    assert inst.asset_class is AssetClass.OPTION
    assert (inst.option.underlying, inst.option.strike) == ("AAPL", D(190))
    assert inst.option.right is OptionRight.CALL and inst.option.expiry.year == 2026
    a, fake = adapter()
    rows = [
        {
            "symbol": "AAPL",
            "qty": "3",
            "side": "long",
            "avg_entry_price": "90",
            "market_value": "300",
            "asset_class": "us_equity",
        },
        {
            "symbol": "WEIRD",
            "qty": "1",
            "side": "long",
            "avg_entry_price": "1",
            "market_value": "1",
            "asset_class": "us_future",
        },
    ]
    monkeypatch.setattr(fake, "_positions", lambda: rows)
    assert [p.instrument.symbol for p in a.positions()] == ["AAPL"]


# -- brackets ------------------------------------------------------------------------------


def test_bracket_and_oto_payloads():
    a, fake = adapter()
    both = OrderIntent("alpaca:paper", AAPL, Side.BUY, D(5), stop_loss=D(90), take_profit=D(120))
    a.submit(contract_approval(both))
    body = json.loads(fake.requests[-1].content)
    assert body["order_class"] == "bracket"
    assert body["stop_loss"] == {"stop_price": "90"}
    assert body["take_profit"] == {"limit_price": "120"}
    a.submit(contract_approval(dataclasses.replace(both, take_profit=None)))
    body = json.loads(fake.requests[-1].content)
    assert body["order_class"] == "oto" and "take_profit" not in body
    plain = OrderIntent("alpaca:paper", AAPL, Side.BUY, D(1))
    a.submit(contract_approval(plain))
    assert "order_class" not in json.loads(fake.requests[-1].content)


def test_listed_brackets_carry_their_legs_and_the_stop_cancels_the_target():
    a, fake = adapter()
    intent = OrderIntent("alpaca:paper", AAPL, Side.BUY, D(5), stop_loss=D(90), take_profit=D(120))
    parent = a.submit(contract_approval(intent))
    listed = {o.order_id: o for o in a.orders()}
    assert listed[parent.order_id].intent.stop_loss == D(90)
    assert listed[parent.order_id].intent.take_profit == D(120)
    legs = {o.intent.order_type: o for o in listed.values() if o.parent_id == parent.order_id}
    assert legs[OrderType.STOP].intent.stop_price == D(90)
    assert legs[OrderType.LIMIT].intent.limit_price == D(120)
    assert fake.requests[-1].url.params["nested"] == "true"
    fake.prices["AAPL"] = D(89)
    after = {o.order_id: o.status for o in a.orders()}
    assert after[legs[OrderType.STOP].order_id] is OrderStatus.FILLED
    assert after[legs[OrderType.LIMIT].order_id] is OrderStatus.CANCELED
    assert a.positions() == []


# -- options -------------------------------------------------------------------------------

CALL = "AAPL261120C00190000"


def test_options_chain_quote_and_expirations():
    from opentrader.core import OptionsDataPort, resolve_instrument

    fake = FakeAlpaca(AAPL=190, **{CALL: 2.5, "AAPL261218P00180000": 3.0})
    a, _ = adapter(fake)
    assert isinstance(a, OptionsDataPort)
    assert [d.isoformat() for d in a.option_expirations("AAPL")] == ["2026-11-20", "2026-12-18"]
    contracts = [r for r in fake.requests if r.url.path == "/v2/options/contracts"]
    assert contracts[-1].url.params["expiration_date_gte"]  # not only this week's
    (q,) = a.option_chain("AAPL", datetime(2026, 11, 20).date())
    assert q.instrument.symbol == CALL and q.bid == D("2.45") and q.delta == D("0.5")
    quote = a.quote(resolve_instrument(CALL))
    assert (quote.bid, quote.ask, quote.last) == (D("2.45"), D("2.55"), D("2.5"))
    feeds = {r.url.params.get("feed") for r in fake.requests if "options/snapshots" in r.url.path}
    assert feeds == {"indicative"}


def test_options_orders_and_positions():
    from opentrader.core import resolve_instrument

    fake = FakeAlpaca(AAPL=190, **{CALL: 2.5})
    a, _ = adapter(fake)
    intent = OrderIntent(
        "alpaca:paper",
        resolve_instrument(CALL),
        Side.BUY,
        D(2),
        OrderType.LIMIT,
        limit_price=D("2.60"),
        time_in_force=TimeInForce.GTC,
    )
    order = a.submit(contract_approval(intent))
    assert order.status is OrderStatus.FILLED
    body = json.loads(fake.requests[-1].content)
    assert body["symbol"] == CALL and body["time_in_force"] == "day"
    (pos,) = a.positions()
    assert pos.instrument.option is not None and pos.market_value == D(500)
    assert a.account().cash == D(100000) - D(520)


SHORT_CALL = "AAPL261120C00200000"


def test_spreads_go_as_one_multi_leg_order():
    from opentrader.core.spreads import closing
    from opentrader.governance.tools import spread_intent

    fake = FakeAlpaca(AAPL=190, **{CALL: 2.5, SHORT_CALL: 1.0})
    a, _ = adapter(fake)
    assert a.supports_spreads
    opening = spread_intent("alpaca:paper", [CALL], [SHORT_CALL], 2, D("1.55"))
    order = a.submit(contract_approval(opening))
    body = json.loads(fake.requests[-1].content)
    assert body["order_class"] == "mleg" and body["limit_price"] == "1.55"  # a debit: positive
    assert body["qty"] == "2" and body["time_in_force"] == "day" and "symbol" not in body
    assert [(leg["symbol"], leg["side"], leg["position_intent"]) for leg in body["legs"]] == [
        (CALL, "buy", "buy_to_open"),
        (SHORT_CALL, "sell", "sell_to_open"),
    ]
    assert order.status is OrderStatus.FILLED and order.avg_fill_price == D("1.55")
    assert order.leg_prices == (D("2.55"), D("1.0"))
    assert {p.instrument.symbol: p.quantity for p in a.positions()} == {CALL: 2, SHORT_CALL: -2}
    # closing it: the legs the other way round, for a credit, which Alpaca writes negative
    close = dataclasses.replace(
        opening, side=Side.SELL, limit_price=D("1.40"), legs=closing(opening)
    )
    close = dataclasses.replace(close, instrument=close.legs[0].instrument)
    order = a.submit(contract_approval(close))
    body = json.loads(fake.requests[-1].content)
    assert body["limit_price"] == "-1.40"
    assert [leg["position_intent"] for leg in body["legs"]] == ["sell_to_close", "buy_to_close"]
    assert order.status is OrderStatus.FILLED and order.avg_fill_price == D("1.40")
    assert a.positions() == []
    # listed back: one order per spread, never its legs as orders of their own
    listed = a.orders()
    assert len(listed) == 2 and all(o.intent.legs for o in listed)
    debit = next(o for o in listed if o.intent.side is Side.BUY)
    assert debit.intent.legs == opening.legs and debit.intent.limit_price == D("1.55")
    assert debit.leg_prices == (D("2.55"), D("1.0"))


def test_alpaca_spreads_through_the_gate_and_into_results():
    from opentrader.core import AssetClass
    from opentrader.governance import OrderGate, RiskLimits
    from opentrader.governance.tools import trade_tools
    from opentrader.journal import Journal, trade_results

    fake = FakeAlpaca(AAPL=190, **{CALL: 2.5, SHORT_CALL: 1.0})
    a, _ = adapter(fake)
    journal = Journal()
    limits = RiskLimits(asset_classes=frozenset({AssetClass.EQUITY, AssetClass.OPTION}))
    gate = OrderGate(a, a, journal, limits, lambda t: True, clock=lambda: fake.now)
    tools = {t.__name__: t for t in trade_tools(gate, "alpaca:paper")}
    out = tools["propose_option_spread"]([CALL], [SHORT_CALL], 1, 1.55)
    assert out["outcome"] == "submitted" and out["order"]["status"] == "filled", out
    fake.prices.update({CALL: D("4.50"), SHORT_CALL: D("1.50")})
    out = tools["propose_option_spread"]([SHORT_CALL], [CALL], 1, 2.9)
    assert out["outcome"] == "submitted" and out["order"]["status"] == "filled", out
    trades = trade_results(journal).trades
    assert sum(t.pnl for t in trades) == D(100) * (D("2.90") - D("1.55"))


# -- crypto ---------------------------------------------------------------------------------


def crypto_fake():
    fake = FakeAlpaca(AAPL=100)
    fake.prices["BTC/USD"] = D(60000)
    return fake


def test_crypto_quotes_and_bars_use_the_crypto_api():
    from opentrader.core import resolve_instrument

    a, fake = adapter(crypto_fake())
    btc = resolve_instrument("BTC/USD")
    q = a.quote(btc)
    assert (q.bid, q.ask, q.last) == (D(59995), D(60005), D(60000))
    bars = a.bars(btc, Timeframe.D1, datetime(2026, 10, 1, tzinfo=UTC), fake.now)
    assert len(bars) == 3 and bars[-1].close == D(60005)
    paths = {r.url.path for r in fake.requests}
    assert {"/v1beta3/crypto/us/snapshots", "/v1beta3/crypto/us/bars"} <= paths
    assert all("feed" not in r.url.params for r in fake.requests if "crypto" in r.url.path)


def test_crypto_orders_are_gtc_fractions_and_positions_read_back_as_pairs():
    from opentrader.core import AssetClass, resolve_instrument

    a, fake = adapter(crypto_fake())
    intent = OrderIntent("alpaca:paper", resolve_instrument("btc-usd"), Side.BUY, D("0.015"))
    order = a.submit(contract_approval(intent))
    assert order.status is OrderStatus.FILLED
    body = json.loads(fake.requests[-1].content)
    assert body["symbol"] == "BTC/USD" and body["qty"] == "0.015"
    assert body["time_in_force"] == "gtc"  # a day order would be refused
    (pos,) = a.positions()
    assert pos.instrument.symbol == "BTC/USD" and pos.instrument.asset_class is AssetClass.CRYPTO
    assert pos.quantity == D("0.015")
    listed = [o for o in a.orders() if o.intent.instrument.asset_class is AssetClass.CRYPTO]
    assert listed and listed[0].intent.instrument.symbol == "BTC/USD"
    bracket = dataclasses.replace(intent, order_type=OrderType.LIMIT, limit_price=D(60000))
    bracket = dataclasses.replace(bracket, stop_loss=D(55000))
    with pytest.raises(ValueError, match="no stop-loss"):
        a.submit(contract_approval(bracket))


def test_non_usd_crypto_positions_are_skipped():
    for row in ({"symbol": "ETHBTC"}, {"symbol": "BTCUSDT"}):
        with pytest.raises(ValueError):
            AlpacaAdapter._instrument({**row, "asset_class": "crypto"})
    assert AlpacaAdapter._instrument({"symbol": "ETHUSD", "asset_class": "crypto"}).symbol == (
        "ETH/USD"
    )


def test_backtests_read_split_adjusted_bars():
    from opentrader.backtest import run_backtest
    from opentrader.governance import RiskLimits

    a, fake = adapter()
    fake.splits["AAPL"] = 4.0  # a 4-for-1 split on the latest day
    start, end = datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 15, tzinfo=UTC)
    assert a.bars(AAPL, Timeframe.D1, start, end)[0].close == D("400.5")  # live stays raw
    closes = {b.close for b in a.split_adjusted().bars(AAPL, Timeframe.D1, start, end)}
    assert closes == {D("100.5")}
    fake.requests.clear()
    run_backtest(a, "breakout", ["AAPL"], start=start.date(), end=end.date(), limits=RiskLimits())
    asked = {r.url.params.get("adjustment") for r in fake.requests if r.url.path.endswith("/bars")}
    assert asked == {"split"}


def test_orders_beyond_the_newest_500_still_list_the_open_ones(monkeypatch):
    import opentrader_alpaca

    monkeypatch.setattr(opentrader_alpaca, "ORDER_PAGE", 2)
    a, _ = adapter()
    limit = OrderIntent("alpaca:paper", AAPL, Side.BUY, D(1), OrderType.LIMIT, limit_price=D(50))
    resting = a.submit(contract_approval(limit))
    for _ in range(3):  # newer orders push the resting one off the first page
        a.submit(contract_approval(OrderIntent("alpaca:paper", AAPL, Side.BUY, D(1))))
    listed = {o.order_id: o for o in a.orders()}
    assert listed[resting.order_id].status is OrderStatus.OPEN
    assert listed[resting.order_id].intent.limit_price == D(50)


def test_crypto_stops_go_as_gtc_stop_limit_sells():
    from opentrader.core import AssetClass, resolve_instrument
    from opentrader.governance import OrderGate, RiskLimits
    from opentrader.journal import Journal

    a, fake = adapter(crypto_fake())
    btc = resolve_instrument("BTC/USD")
    plain = OrderIntent("alpaca:paper", btc, Side.SELL, D("0.1"), OrderType.STOP, stop_price=D(1))
    with pytest.raises(ValueError, match="stop-limit orders only"):
        a.submit(contract_approval(plain))
    limits = RiskLimits(asset_classes=frozenset({AssetClass.EQUITY, AssetClass.CRYPTO}))
    journal = Journal(clock=lambda: fake.now)
    gate = OrderGate(a, a, journal, limits, lambda t: True, clock=lambda: fake.now)
    buy = OrderIntent("alpaca:paper", btc, Side.BUY, D("0.1"), stop_loss=D(57000))
    res = gate.propose(buy)
    assert res.order.status is OrderStatus.FILLED
    sent = [json.loads(r.content) for r in fake.requests if r.method == "POST"]
    assert "order_class" not in sent[0]  # no crypto brackets: the gate sends the stop
    stop = sent[-1]
    assert (stop["type"], stop["side"], stop["time_in_force"]) == ("stop_limit", "sell", "gtc")
    assert (stop["stop_price"], stop["limit_price"], stop["qty"]) == ("57000", "55860.00", "0.1")
    gate.sync()
    listed = [o for o in a.orders() if o.intent.order_type is OrderType.STOP_LIMIT]
    assert len(listed) == 1 and listed[0].intent.limit_price == D("55860.00")
    [row] = journal.events(kind="order", order_id=listed[0].order_id)
    assert row.payload["order"]["parent_id"] == res.order.order_id
    fake.prices["BTC/USD"] = D(56500)  # through the stop, above the limit: it fills
    gate.sync()
    assert [o.status for o in a.orders() if o.order_id == listed[0].order_id] == [
        OrderStatus.FILLED
    ]


def test_orders_go_out_with_the_gates_client_id_and_are_found_by_it():
    a, fake = adapter()
    sent = contract_approval(OrderIntent("alpaca:paper", AAPL, Side.BUY, D(1)))
    order = a.submit(sent)
    assert json.loads(fake.requests[-1].content)["client_order_id"] == sent.client_id
    assert a.find(sent.client_id).order_id == order.order_id
    assert a.find("ot-never-sent") is None
    # Alpaca takes each client id once, so a lost answer retried can't place it twice
    assert "client_order_id must be unique" in a.submit(sent).broker_payload["reason"]
    assert len(a.orders()) == 1


def test_an_order_is_looked_up_by_its_alpaca_id():
    a, _ = adapter()
    order = a.submit(contract_approval(OrderIntent("alpaca:paper", AAPL, Side.BUY, D(1))))
    assert a.order(order.order_id).order_id == order.order_id
    assert a.order("00000000-0000-0000-0000-000000000000") is None


def test_a_fill_carries_alpacas_fill_time():
    a, fake = adapter()
    order = a.submit(contract_approval(OrderIntent("alpaca:paper", AAPL, Side.BUY, D(1))))
    assert order.status is OrderStatus.FILLED and order.filled_at == fake.now


def option_gate(fake):
    from opentrader.core import AssetClass
    from opentrader.governance import OrderGate, RiskLimits
    from opentrader.journal import Journal

    a, _ = adapter(fake)
    journal = Journal(clock=lambda: fake.now)
    limits = RiskLimits(asset_classes=frozenset({AssetClass.EQUITY, AssetClass.OPTION}))
    return OrderGate(a, a, journal, limits, lambda t: True, clock=lambda: fake.now), journal


def buy_call(gate, contracts=1):
    from opentrader.core import resolve_instrument

    intent = OrderIntent(
        "alpaca:paper",
        resolve_instrument(CALL),
        Side.BUY,
        D(contracts),
        OrderType.LIMIT,
        limit_price=D("2.60"),
    )
    return gate.propose(intent).order


def activity(kind, symbol, qty, **row):
    return {
        "id": f"20261120::{kind}-{symbol}",
        "activity_type": kind,
        "date": "2026-11-20",
        "symbol": symbol,
        "qty": qty,
        "status": "executed",
        **row,
    }


def test_an_exercise_alpaca_reports_closes_the_call_and_books_the_shares():
    from opentrader.journal import trade_results

    fake = FakeAlpaca(AAPL=190, **{CALL: 2.5})
    gate, journal = option_gate(fake)
    bought = buy_call(gate)
    fake.activities += [
        activity("OPEXC", CALL, "-1", net_amount="0"),
        activity("OPTRD", "AAPL", "100", price="190", net_amount="-19000"),
        activity("OPEXP", "MSFT261120C00400000", "-1"),  # not opentrader's: left alone
    ]
    gate.sync()
    [event] = journal.events(kind="option_exercise")
    assert event.payload["message"] == "AAPL 190 call exercised: bought 100 AAPL at 190"
    assert event.payload["cash"] == "-19000" and event.payload["settled"] == "shares"
    results = trade_results(journal)
    [trade] = results.trades
    assert trade.symbol == CALL and trade.exit_price == 0 and trade.exit == "exercise"
    assert trade.closed_at == datetime(2026, 11, 20, 21, 0, tzinfo=UTC)  # 4pm in New York
    assert [(lot.symbol, lot.quantity, lot.price) for lot in results.open_lots] == [
        ("AAPL", D(100), D(190))
    ]
    settled = {e.order_id: e.payload["order"]["parent_id"] for e in journal.events(kind="order")}
    assert settled["alpaca-act-20261120::OPEXC-" + CALL] == bought.order_id
    assert not any("MSFT" in oid for oid in settled)
    gate.sync()
    assert len(journal.events(kind="fill")) == 3  # read again: nothing journaled twice


def test_a_contract_alpaca_expires_worthless_is_closed_at_nothing():
    from opentrader.journal import trade_results

    fake = FakeAlpaca(AAPL=180, **{CALL: 2.5})
    gate, journal = option_gate(fake)
    buy_call(gate, contracts=2)
    fake.activities.append(activity("OPEXP", CALL, "-2"))
    gate.sync()
    [event] = journal.events(kind="option_expired")
    assert event.payload["message"] == "2 AAPL 190 calls expired worthless"
    [trade] = trade_results(journal).trades
    assert trade.quantity == 2 and trade.exit_price == 0 and trade.exit == "expiry"
    assert trade_results(journal).open_lots == ()


def test_settlements_are_read_at_most_every_few_minutes():
    fake = FakeAlpaca(AAPL=190)
    a, _ = adapter(fake)
    a.settlements()
    a.settlements()
    reads = [r for r in fake.requests if r.url.path == "/v2/account/activities"]
    assert len(reads) == 1
    assert set(reads[0].url.params["activity_types"].split(",")) == {
        "OPEXC",
        "OPASN",
        "OPEXP",
        "OPTRD",
    }


def test_news_reads_headlines_for_symbols_since_a_time():
    a, fake = adapter()
    fake.news = [
        {
            "id": 1,
            "headline": "Old story",
            "created_at": "2026-11-20T13:00:00Z",
            "symbols": ["NVDA"],
            "source": "benzinga",
        },
        {
            "id": 2,
            "headline": "NVIDIA raises guidance",
            "summary": "Above estimates.",
            "url": "https://example.com/2",
            "created_at": "2026-11-20T15:00:00Z",
            "symbols": ["NVDA", "AMD"],
            "source": "benzinga",
        },
        {"id": 3, "headline": "Apple", "created_at": "2026-11-20T15:00:00Z", "symbols": ["AAPL"]},
    ]
    [item] = a.news(["NVDA", "AMD"], datetime(2026, 11, 20, 14, 0, tzinfo=UTC))
    assert item.item_id == "alpaca-2" and item.symbols == ("NVDA", "AMD")
    assert item.headline == "NVIDIA raises guidance" and item.publisher == "Benzinga"
    request = fake.requests[-1]
    assert request.url.path == "/v1beta1/news"
    assert request.url.params["symbols"] == "NVDA,AMD"
    assert request.url.params["start"] == "2026-11-20T14:00:00Z"
