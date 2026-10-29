from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from opentrader_schwab import (
    SchwabAdapter,
    SchwabConnector,
    SchwabLoginRequired,
    SchwabSession,
    authorize_url,
    code_from,
)
from opentrader_schwab.fake import FakeSchwab

from opentrader import cli
from opentrader.connectors import ConnectorRegistry
from opentrader.core import Instrument, OrderIntent, OrderStatus, OrderType, Side, Timeframe
from opentrader.governance import LiveAccounts
from opentrader.journal import Journal
from opentrader.testing import BrokerContract, contract_approval

D = Decimal
CALLBACK = "https://127.0.0.1:8182"
CREDS = {"app_key": "APPKEY", "app_secret": "SECRET"}


class Store(dict):
    def get(self, account):
        return dict.get(self, account)

    def set(self, account, tokens):
        self[account] = dict(tokens)

    def delete(self, account):
        return self.pop(account, None) is not None


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


def signed_in(fake=None, store=None, clock=None, **kw):
    """An adapter on a fake Schwab, signed in the way `connect` does it."""
    fake = fake or FakeSchwab(AAPL=100)
    store = store if store is not None else Store()
    clock = clock or Clock()
    session = SchwabSession(
        "APPKEY", "SECRET", "live", store, httpx.Client(transport=fake.transport), clock
    )
    session.sign_in("good@", CALLBACK)
    return SchwabAdapter(session, **kw), fake, store, clock


def submit(a, intent):
    return a.submit(contract_approval(intent))


def buy(qty=1, **kw):
    return OrderIntent("schwab:live", Instrument("AAPL"), Side.BUY, D(qty), **kw)


class TestSchwabBrokerContract(BrokerContract):
    def make_broker(self):
        return signed_in()[0]

    def resting_limit_price(self, broker, symbol):
        return D("50")

    def bracket_prices(self, broker, symbol):
        return D("50"), D("150")


# --- signing in -----------------------------------------------------------------------


def test_the_sign_in_address_and_the_pasted_code():
    url = authorize_url("APPKEY", CALLBACK, "st8")
    assert url.startswith("https://api.schwabapi.com/v1/oauth/authorize?")
    assert "client_id=APPKEY" in url and "redirect_uri=https%3A%2F%2F127.0.0.1%3A8182" in url
    assert code_from(f"{CALLBACK}/?code=C0DE%40&session=x&state=st8", CALLBACK, "st8") == "C0DE@"
    with pytest.raises(SchwabLoginRequired, match="another sign-in"):
        code_from(f"{CALLBACK}/?code=C&state=old", CALLBACK, "st8")
    with pytest.raises(SchwabLoginRequired, match="isn't your callback"):
        code_from("https://evil.example/?code=C&state=st8", CALLBACK, "st8")
    with pytest.raises(SchwabLoginRequired, match="access_denied"):
        code_from(f"{CALLBACK}/?error=access_denied&state=st8", CALLBACK, "st8")


def test_tokens_refresh_and_the_week_long_sign_in_runs_out():
    a, fake, store, clock = signed_in()
    first = store["live"]["access_token"]
    assert a.account().equity == D(100000)
    clock.now += 1800  # the access token ran out: refreshed on the next call
    a.account()
    assert store["live"]["access_token"] != first
    assert [c["grant_type"] for c in fake.token_calls] == ["authorization_code", "refresh_token"]
    clock.now += 7 * 86400
    with pytest.raises(SchwabLoginRequired, match="7 days"):
        a.account()


def test_no_sign_in_and_a_refused_refresh_say_what_to_run():
    fake = FakeSchwab()
    session = SchwabSession("K", "S", "live", Store(), httpx.Client(transport=fake.transport))
    with pytest.raises(SchwabLoginRequired, match="opentrader connect schwab:live"):
        session.access_token()
    a, fake, store, clock = signed_in()
    fake.refresh_tokens.clear()  # revoked at Schwab
    clock.now += 1800
    with pytest.raises(SchwabLoginRequired, match="refused the sign-in"):
        a.account()


def test_a_401_from_schwab_asks_to_sign_in_again():
    a, fake, _, _ = signed_in()
    fake.tokens.clear()
    with pytest.raises(SchwabLoginRequired, match="no longer valid"):
        a.positions()


def test_connect_signs_in_through_the_browser(memory_keychain, capsys):
    fake = FakeSchwab()
    opened = []
    connector = SchwabConnector(
        transport=fake.transport,
        ask=lambda prompt: f"{CALLBACK}/?code=good%40&state={opened[0].split('state=')[1]}",
        open_browser=opened.append,
    )
    result = connector.validate(CREDS, "live", account="live")
    assert result.ok and result.identity.startswith("Schwab account ...5678, signed in until")
    assert "error page; that's expected" in capsys.readouterr().out
    saved = memory_keychain.get_password("opentrader", "schwab:live:tokens")
    assert "access_token" in saved and "SECRET" not in saved
    # a later check (`connectors --check`) uses the saved sign-in and opens no browser
    again = SchwabConnector(transport=fake.transport, ask=None, open_browser=None)
    assert again.validate(CREDS, "live", account="live", interactive=False).ok
    assert again.forget("live") == [
        "Deleted the Schwab sign-in for schwab:live from the OS keychain."
    ]
    assert not again.validate(CREDS, "live", account="live", interactive=False).ok


def test_live_only():
    connector = SchwabConnector(transport=FakeSchwab().transport, store=Store())
    assert connector.descriptor.modes == frozenset({"live"})
    with pytest.raises(ValueError, match="no paper trading"):
        connector.open(CREDS, "paper")
    assert not connector.validate(CREDS, "paper").ok
    with pytest.raises(SchwabLoginRequired):
        connector.open(CREDS, "live", account="live")


# --- accounts -------------------------------------------------------------------------


def test_one_account_is_picked_by_number():
    fake = FakeSchwab(accounts=("11112222", "33334444"))
    with pytest.raises(ValueError, match="2 accounts \\(...2222, ...4444\\)"):
        signed_in(fake)[0].account()
    fake.codes |= {"good@"}  # sign-in codes are single use
    a = signed_in(fake, account_number="33334444")[0]
    assert a.account().account_number == "33334444"
    fake.codes |= {"good@"}
    with pytest.raises(ValueError, match="no account 99"):
        signed_in(fake, account_number="99")[0].account()


def test_balances_for_margin_and_cash_accounts():
    margin = signed_in(FakeSchwab(cash=D(1000)))[0].account()
    assert (margin.cash, margin.equity, margin.buying_power) == (D(1000), D(1000), D(2000))
    cash = signed_in(FakeSchwab(cash=D(1000), account_type="CASH"))[0].account()
    assert cash.buying_power == D(1000)
    assert margin.account_ref == "schwab:live"


# --- orders ---------------------------------------------------------------------------


def test_order_fields_reach_schwab():
    a, fake, _, _ = signed_in()
    from opentrader.core import TimeInForce

    submit(
        a, buy(3, order_type=OrderType.LIMIT, limit_price=D("50"), time_in_force=TimeInForce.GTC)
    )
    spec = fake.posted[-1]
    assert spec["orderType"] == "LIMIT" and spec["price"] == "50"
    assert spec["duration"] == "GOOD_TILL_CANCEL" and spec["session"] == "NORMAL"
    leg = spec["orderLegCollection"][0]
    assert leg == {
        "instruction": "BUY",
        "quantity": 3,
        "instrument": {"symbol": "AAPL", "assetType": "EQUITY"},
    }


def test_a_bracket_is_one_trigger_order_whose_exits_wait_for_the_buy():
    fake = FakeSchwab(AAPL=100)
    a = signed_in(fake)[0]
    order = submit(
        a,
        buy(
            10, order_type=OrderType.LIMIT, limit_price=D("90"), stop_loss=D(80), take_profit=D(120)
        ),
    )
    spec = fake.posted[-1]
    assert spec["orderStrategyType"] == "TRIGGER"
    [oco] = spec["childOrderStrategies"]
    assert oco["orderStrategyType"] == "OCO"
    kinds = {c["orderType"]: c for c in oco["childOrderStrategies"]}
    assert kinds["LIMIT"]["price"] == "120" and kinds["STOP"]["stopPrice"] == "80"
    listed = {o.order_id: o for o in a.orders()}
    legs = [o for o in listed.values() if o.parent_id == order.order_id]
    assert len(legs) == 2 and all(o.status is OrderStatus.PENDING for o in legs)
    fake.prices["AAPL"] = D(90)  # the buy fills; its exits go to work
    legs = [o for o in a.orders() if o.parent_id == order.order_id]
    assert {o.status for o in legs} == {OrderStatus.OPEN}
    fake.prices["AAPL"] = D(79)  # the stop fills, so the target is canceled
    legs = {o.intent.order_type: o for o in a.orders() if o.parent_id == order.order_id}
    assert legs[OrderType.STOP].status is OrderStatus.FILLED
    assert legs[OrderType.LIMIT].status is OrderStatus.CANCELED
    assert a.positions() == []

    one = submit(a, buy(1, stop_loss=D(70)))
    assert fake.posted[-1]["childOrderStrategies"][0]["orderType"] == "STOP"
    assert one.status is OrderStatus.FILLED


def test_rejections_carry_schwabs_reason():
    a = signed_in(FakeSchwab(cash=D(50), AAPL=100))[0]
    order = submit(a, buy(1))
    assert order.status is OrderStatus.REJECTED
    assert "Insufficient buying power" in order.broker_payload["reason"]
    unknown = submit(a, OrderIntent("schwab:live", Instrument("ZZZZ"), Side.BUY, D(1)))
    assert (
        unknown.status is OrderStatus.REJECTED and "not valid" in unknown.broker_payload["reason"]
    )


def test_fill_prices_come_from_the_executions():
    a = signed_in(FakeSchwab(AAPL=101.5))[0]
    order = submit(a, buy(2))
    assert order.status is OrderStatus.FILLED and order.avg_fill_price == D("101.5")
    [p] = a.positions()
    assert p.quantity == D(2) and p.avg_price == D("101.5")


def test_orders_placed_in_schwabs_app_are_listed_and_odd_ones_skipped():
    a, fake, _, _ = signed_in()
    fake._add(
        {
            "orderType": "LIMIT",
            "duration": "DAY",
            "orderStrategyType": "SINGLE",
            "price": "10",
            "orderLegCollection": [
                {
                    "instruction": "BUY",
                    "quantity": 1,
                    "instrument": {"symbol": "AAPL", "assetType": "EQUITY"},
                }
            ],
        },
        None,
    )
    fake._add(
        {
            "orderType": "LIMIT",
            "duration": "DAY",
            "orderStrategyType": "SINGLE",
            "price": "1",
            "orderLegCollection": [
                {
                    "instruction": "BUY_TO_OPEN",
                    "quantity": 1,
                    "instrument": {"symbol": "AAPL  261120C00190000", "assetType": "OPTION"},
                }
            ],
        },
        None,
    )
    [order] = a.orders()
    assert order.intent.limit_price == D(10) and order.intent.source == "broker"


def test_cancel_and_cancel_of_a_filled_order():
    a = signed_in()[0]
    resting = submit(a, buy(1, order_type=OrderType.LIMIT, limit_price=D(50)))
    assert a.cancel(resting.order_id).status is OrderStatus.CANCELED
    filled = submit(a, buy(1))
    assert a.cancel(filled.order_id).status is OrderStatus.FILLED
    from opentrader_schwab import SchwabNotFound

    with pytest.raises(SchwabNotFound):
        a.cancel("rejected-abc")
    with pytest.raises(SchwabNotFound):
        a.cancel("999999")


def test_only_stocks_are_traded_here():
    a = signed_in()[0]
    from opentrader.core import resolve_instrument

    option = OrderIntent(
        "schwab:live",
        resolve_instrument("AAPL261120C00190000"),
        Side.BUY,
        D(1),
        order_type=OrderType.LIMIT,
        limit_price=D(1),
    )
    with pytest.raises(ValueError, match="stocks and ETFs only"):
        submit(a, option)


# --- market data ----------------------------------------------------------------------


def test_quotes_and_bars():
    a = signed_in(FakeSchwab(AAPL=100))[0]
    q = a.quote(Instrument("AAPL"))
    assert (q.bid, q.ask, q.last) == (D("99.99"), D("100.01"), D(100))
    with pytest.raises(LookupError):
        a.quote(Instrument("ZZZZ"))
    end = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)
    bars = a.bars(Instrument("AAPL"), Timeframe.M5, end - timedelta(hours=1), end)
    assert len(bars) == 12 and bars[0].ts < bars[-1].ts
    hours = a.bars(Instrument("AAPL"), Timeframe.H1, end - timedelta(hours=3), end)
    assert len(hours) == 3 and hours[0].volume == D(2000)
    with pytest.raises(LookupError):
        a.bars(Instrument("ZZZZ"), Timeframe.D1, end - timedelta(days=5), end)


# --- with the rest of opentrader -------------------------------------------------------


def test_registered_live_only_and_opened_from_saved_tokens(memory_keychain):
    fake = FakeSchwab()
    store = Store()
    signed_in(fake, store=store)
    reg = ConnectorRegistry()
    reg.register(SchwabConnector(transport=fake.transport, store=store))
    broker = reg.open("schwab:live", CREDS, "live", account="live")
    assert broker.mode == "live" and broker.account().account_ref == "schwab:live"
    from opentrader.connectors import ConnectorError

    with pytest.raises(ConnectorError, match="paper"):
        reg.open("schwab:paper", CREDS, "paper", account="paper")


def test_entry_point_is_installed():
    reg = ConnectorRegistry()
    reg.discover()
    assert "schwab" in {d.id for d in reg.descriptors()}


def test_orders_are_blocked_until_live_trading_is_on(tmp_path, monkeypatch):
    from opentrader.governance import OrderGate

    a, fake, _, _ = signed_in()
    journal = Journal(str(tmp_path / "j.db"))
    gate = OrderGate(a, a, journal, approver=lambda ticket: ticket.mode == "live")
    assert gate.propose(buy(1)).outcome == "blocked"
    LiveAccounts(journal).enable("schwab:live", "12345678")
    result = gate.propose(buy(1))
    assert result.outcome == "submitted" and result.order.status is OrderStatus.FILLED
    assert fake.positions["AAPL"][0] == D(1)
    from opentrader.connectors import ConnectorRef

    assert cli.ref_mode(ConnectorRef.parse("schwab:live")) == "live"


def test_an_order_placed_but_not_read_back_is_pending_not_an_error():
    a, fake, _, _ = signed_in()
    fake.fail_order_reads = 1
    order = submit(a, buy(1, order_type=OrderType.LIMIT, limit_price=D(50)))
    assert order.status is OrderStatus.PENDING and order.order_id.isdigit()
    assert "placed; status not read yet" in order.broker_payload["reason"]
    assert len(fake.posted) == 1
    [listed] = a.orders()
    assert listed.order_id == order.order_id and listed.status is OrderStatus.OPEN


def test_the_fill_time_is_the_latest_execution_else_the_close():
    from opentrader_schwab import _fill_time

    row = {
        "closeTime": "2026-10-15T15:00:00+0000",
        "orderActivityCollection": [
            {"executionLegs": [{"time": "2026-10-15T13:31:00+0000"}]},
            {"executionLegs": [{"time": "2026-10-15T13:45:00+0000"}]},
        ],
    }
    assert _fill_time(row) == datetime(2026, 10, 15, 13, 45, tzinfo=UTC)
    del row["orderActivityCollection"]
    assert _fill_time(row) == datetime(2026, 10, 15, 15, 0, tzinfo=UTC)
