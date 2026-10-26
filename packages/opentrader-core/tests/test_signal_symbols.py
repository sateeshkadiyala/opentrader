"""Option contracts and crypto pairs in signals: chat calls, the signal prompt and the run."""

import json
import re
import time as clock
import urllib.parse
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from opentrader import cli
from opentrader.core import AssetClass, ChatMessage, OptionRight, Side
from opentrader.governance.risk import RiskLimits
from opentrader.journal import Journal
from opentrader.models import ToolCall
from opentrader.runtime.engine import ToolRun, TurnResult
from opentrader.surfaces.trading import UiTrader
from opentrader.surfaces.web import Snapshot, WebApp
from opentrader.triggers import (
    AlertError,
    Alerts,
    Automation,
    AutomationConfig,
    SignalQueue,
    Source,
    manual_signal,
    message_signal,
    parse_alert,
    parse_call,
    signal_prompt,
)
from opentrader.triggers.runner import queued_tickets
from opentrader.triggers.signals import signal_instrument
from opentrader.triggers.tradingview import webhook_symbol

D = Decimal
NOW = datetime(2026, 10, 19, 15, 0, tzinfo=UTC)  # Monday, 11:00 in New York


def msg(text, mid="1"):
    return ChatMessage("telegram:main", "-100", mid, text, NOW, "@caller", "Calls", "caller")


def check(call, expected):
    symbol, side, entry, stop, targets = expected
    assert call is not None and (call.symbol, call.side) == (symbol, side)
    assert call.entry == (D(entry) if entry else None) and call.stop == (D(stop) if stop else None)
    assert list(call.targets) == [D(t) for t in targets]


# -- option contracts -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("BUY AAPL 190C 11/20", ("AAPL261120C00190000", Side.BUY, None, None, [])),
        ("$SPY 450p 12/19", ("SPY261219P00450000", None, None, None, [])),  # no side: a long
        ("AAPL 11/20 190 calls @ 2.50", ("AAPL261120C00190000", None, "2.50", None, [])),
        ("STO TSLA 200P 1/17/27", ("TSLA270117P00200000", Side.SELL, None, None, [])),
        ("STO TSLA 200P 1/17/2027 @ 9.80", ("TSLA270117P00200000", Side.SELL, "9.80", None, [])),
        ("STC TSLA 200P 1/17/27", ("TSLA270117P00200000", Side.SELL, None, None, [])),
        (
            "BTO AAPL 190C 11/20 2.50 SL 1.20 TP 4 5",
            ("AAPL261120C00190000", Side.BUY, "2.50", "1.20", ["4", "5"]),
        ),
        ("BUY AAPL Nov 20 190 calls @ 2.5", ("AAPL261120C00190000", Side.BUY, "2.5", None, [])),
        ("BUY TSLA 200 puts exp Jan 15", ("TSLA270115P00200000", Side.BUY, None, None, [])),
        ("Buy $nvda 220c exp 1/16 @ 3.10", ("NVDA270116C00220000", Side.BUY, "3.10", None, [])),
        ("buy $SPY 580.5P 11/20/2026 @ .85", ("SPY261120P00580500", Side.BUY, "0.85", None, [])),
        ("NVDA 220C 10/25 buy", ("NVDA261025C00220000", Side.BUY, None, None, [])),
        ("SPY 450p 12/19 looking good", ("SPY261219P00450000", None, None, None, [])),
        ("BUY SPY 580C 10/19 @ 1.10", ("SPY261019C00580000", Side.BUY, "1.10", None, [])),  # 0DTE
        ("BUY AAPL 190C 2/29", ("AAPL280229C00190000", Side.BUY, None, None, [])),  # leap day
        # a premium stop or target on the wrong side of the entry is dropped, as for stocks
        (
            "BUY AAPL 190C 11/20 @ 2.50 SL 3 TP 2 4",
            ("AAPL261120C00190000", Side.BUY, "2.50", None, ["4"]),
        ),
    ],
)
def test_parse_call_reads_option_contracts(text, expected):
    check(parse_call(text, NOW), expected)


def test_an_expiry_without_a_year_counts_from_the_new_york_date():
    late = datetime(2026, 10, 20, 2, 0, tzinfo=UTC)  # still Monday the 19th in New York
    assert parse_call("BUY SPY 580C 10/19", late).symbol == "SPY261019C00580000"
    next_day = datetime(2026, 10, 20, 14, 0, tzinfo=UTC)
    assert parse_call("BUY SPY 580C 10/19", next_day) is None  # expired, not next year's
    assert parse_call("BUY SPY 580C 7/10", next_day).symbol == "SPY270710C00580000"
    new_year = datetime(2026, 12, 31, 20, 0, tzinfo=UTC)
    assert parse_call("BUY SPY 580C 1/2", new_year).symbol == "SPY270102C00580000"


@pytest.mark.parametrize(
    "text",
    [
        "BUY AAPL 190C",  # no expiry: skipped, never guessed and never read as the stock
        "BUY AAPL 190 calls @ 2.50",
        "BUY AAPL 190C 0DTE",
        "BUY AAPL 190C/200C 11/20",  # a spread
        "BUY AAPL 190C 11/20 and 200C 11/20",
        "BUY AAPL 11/20 190/200 calls",
        "anyone in $SPY 450p 12/19?",  # a question with no side
        "BUY AAPL 190C 2/30",  # no such day
        "BUY AAPL 190C 13/20",
        "BUY AAPL 190C 10/18/26",  # already expired
        "BUY AAPL 190C 10/18",  # passed yesterday: expired, not next year's
        "BUY AAPL 190C 1/15/30",  # further out than any listed option
        "BUY AAPL 190C 11/20 like NVDA",  # two tickers
        "BUY 190C 11/20",  # no ticker
        "buy aapl 190c 11/20",  # a bare ticker is written in capitals
        "BUY AAPL 190C 11/20, sell TSLA",  # two sides
        "Don't buy AAPL 190C 11/20",
        "AAPL 190C 11/20 TP hit",
        "BUY AAPL 0C 11/20",  # a zero strike
        "BUY TOOLONGX 190C 11/20",
    ],
)
def test_parse_call_skips_unclear_option_calls(text):
    assert parse_call(text, NOW) is None


# -- crypto pairs -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "crypto", "expected"),
    [
        ("BUY BTC/USD", False, ("BTC/USD", Side.BUY, None, None, [])),
        ("buy $eth/usd", False, ("ETH/USD", Side.BUY, None, None, [])),
        ("long SOL-USD @ 150 sl 140 tp 170", False, ("SOL/USD", Side.BUY, "150", "140", ["170"])),
        ("buy BTCUSD @ 65000", False, ("BTC/USD", Side.BUY, "65000", None, [])),
        (
            "BUY BTC/USD 105,000 sl 101,500 tp 110,000, 115,000",
            False,
            ("BTC/USD", Side.BUY, "105000", "101500", ["110000", "115000"]),
        ),
        ("sell BTC/USD, BTC looks heavy", False, ("BTC/USD", Side.SELL, None, None, [])),
        ("buy DOGE/USD 0.1234 sl 0.11", False, ("DOGE/USD", Side.BUY, "0.1234", "0.11", [])),
        # in a source marked crypto, a bare coin ticker is the coin
        (
            "long ETH 3,450 sl 3,300 tp 3,700",
            True,
            ("ETH/USD", Side.BUY, "3450", "3300", ["3700"]),
        ),
        ("buy $BTC", True, ("BTC/USD", Side.BUY, None, None, [])),
        ("BUY $sol @ 150", True, ("SOL/USD", Side.BUY, "150", None, [])),
        ("BUY AAPL @ 226", True, ("AAPL", Side.BUY, "226", None, [])),  # still a stock
    ],
)
def test_parse_call_reads_crypto_pairs(text, crypto, expected):
    check(parse_call(text, NOW, crypto=crypto), expected)


@pytest.mark.parametrize(
    ("text", "crypto"),
    [
        ("BUY BTC/USDT", True),  # only US dollar pairs are traded
        ("BUY BTCUSDT @ 65000", True),
        ("buy ETH/BTC", True),
        ("buy BTC/USD and ETH/USD", True),  # two coins
        ("BUY BTC/USD NVDA", True),
        ("$BTC", True),  # no side
        ("BTC/USD to the moon", True),
        ("BUY $BTC", False),  # the coin or the stock? Not guessed outside a crypto source
        ("long ETH 3,450 sl 3,300", False),
        ("BUY/SELL BTC/USD", True),
    ],
)
def test_parse_call_skips_unclear_crypto_calls(text, crypto):
    assert parse_call(text, NOW, crypto=crypto) is None


@pytest.mark.parametrize(
    ("text", "crypto"),
    [
        ("SELL BTC/USD @ 105k", False),
        ("BUY BTC/USD @ 105k sl 100K tp 110k/115k", False),
        ("long BTC 104.5K stop 98.5k", True),
        ("BUY NVDA 1.2k", False),
    ],
)
def test_prices_written_in_thousands_are_not_read_as_dollars(text, crypto):
    """A price written as 105k is not 105: a sell limit there would sell at once."""
    call = parse_call(text, NOW, crypto=crypto)
    assert call is not None
    assert (call.entry, call.stop, call.targets) == (None, None, ())


@pytest.mark.parametrize(
    ("text", "symbol", "entry"),
    [
        ("BUY $AAPL, up $5 today", "AAPL", None),  # $5 is a price, never a ticker
        ("buy one more AAPL", "AAPL", None),  # a lower-case word is not a ticker
        ("BUY ONE @ 5", "ONE", "5"),  # a real ticker that is also a word
        ("BUY NVDA 215 SL 208 TP 230,240", "NVDA", "215"),  # a stock's commas are a list
    ],
)
def test_stock_calls_dont_turn_into_coins_or_options(text, symbol, entry):
    call = parse_call(text, NOW, crypto=True)
    assert call is not None and call.symbol == symbol
    assert call.entry == (D(entry) if entry else None)


@pytest.mark.parametrize(
    "text",
    [
        "BUY " + "AAPL 1/1 " * 200,
        "BUY $" + "A" * 1900 + " 190C 11/20",
        "BUY " + "1" * 1990 + "C",
        "BUY " + "BTC/" * 450 + "USD",
        "BUY AAPL " + "Nov " * 450 + "20 190C",
        "BUY " + "a-b " * 480,
        "BUY " + "1,000" * 390,
    ],
)
def test_parse_call_is_quick_on_hostile_text(text):
    start = clock.perf_counter()
    parse_call(text, NOW, crypto=True)
    assert clock.perf_counter() - start < 0.5


# -- from a chat message to the agent ---------------------------------------------------------


def test_option_and_crypto_calls_become_signals_for_their_instrument():
    message = msg("BTO AAPL 190C 11/20 @ 2.50 SL 1.20")
    signal = message_signal(message, parse_call(message.text, message.ts))
    inst = signal.instrument
    assert inst.symbol == "AAPL261120C00190000" and inst.asset_class is AssetClass.OPTION
    assert inst.option.underlying == "AAPL" and inst.option.right is OptionRight.CALL
    assert inst.option.strike == D(190) and inst.option.expiry.date().isoformat() == "2026-11-20"
    assert signal.entry == D("2.50") and signal.stop == D("1.20")
    message = msg("buy BTC/USD @ 65000")
    signal = message_signal(message, parse_call(message.text, message.ts))
    assert signal.instrument.symbol == "BTC/USD"
    assert signal.instrument.asset_class is AssetClass.CRYPTO


class Feed:
    def __init__(self, messages):
        self.messages = messages

    def poll(self):
        out, self.messages = self.messages, []
        return out


def test_a_crypto_source_reads_bare_coins():
    cfg = AutomationConfig.from_mapping(
        {"sources": [{"ref": "telegram:main", "chats": ["-100"], "crypto": True}]}
    )
    [source] = cfg.sources
    assert source.crypto and not Source("telegram:main", frozenset({"-100"})).crypto
    with pytest.raises(ValueError, match="crypto must be true or false"):
        AutomationConfig.from_mapping(
            {"sources": [{"ref": "telegram:main", "chats": ["-100"], "crypto": "yes"}]}
        )
    feed = Feed([msg("buy $BTC @ 65000", mid="1"), msg("BTO AAPL 190C 11/20", mid="2")])
    seen = []
    auto = Automation(
        Journal(), AutomationConfig(), None, feeds=[(source, feed)], on_signal=seen.append
    )
    assert auto.read_feeds() == []
    assert [s.instrument.symbol for s in seen] == ["BTC/USD", "AAPL261120C00190000"]
    plain = Source("telegram:main", frozenset({"-100"}))
    seen.clear()
    auto = Automation(
        Journal(),
        AutomationConfig(),
        None,
        feeds=[(plain, Feed([msg("buy $BTC @ 65000")]))],
        on_signal=seen.append,
    )
    assert auto.read_feeds() == [] and seen == []


def test_parse_command_shows_contracts_and_pairs(capsys):
    assert cli.main(["parse", "BTO AAPL 190C 1/15/27 @ 2.50"]) == 0
    out = capsys.readouterr().out
    assert "buy AAPL270115C00190000 (AAPL Jan 15 '27 190 call)" in out and "entry 2.50" in out
    assert cli.main(["parse", "buy $BTC"]) == 1
    capsys.readouterr()
    assert cli.main(["parse", "--crypto", "buy $BTC"]) == 0
    assert "buy BTC/USD" in capsys.readouterr().out


def test_the_signal_prompt_names_the_option_and_its_tool():
    buy = signal_prompt(manual_signal("s1", "AAPL261120C00190000", Side.BUY, NOW, entry=D(2)))
    assert "option contract AAPL261120C00190000 (AAPL Nov 20 '26 190 call)" in buy
    assert "propose_option_order" in buy and "premiums per share" in buy
    assert "max_contracts" in buy
    idea = signal_prompt(manual_signal("s2", "SPY261219P00450000", None, NOW))
    assert "buying to open, never as writing one" in idea
    sell = signal_prompt(manual_signal("s3", "TSLA270117P00200000", Side.SELL, NOW))
    assert "cash-secured put" in sell and "naked" in sell


def test_the_signal_prompt_names_the_pair():
    buy = signal_prompt(manual_signal("s1", "btc-usd", Side.BUY, NOW, stop=D(60000)))
    assert "crypto pair BTC/USD" in buy and "never the stock" in buy
    assert "propose_order" in buy and "max_quantity" in buy and "propose_option_order" not in buy
    # crypto buys take a stop-loss (the gate places it once the buy fills), never a target
    assert "with that stop-loss" in buy and "no stop-loss" not in buy
    assert "takes no take-profit" in buy
    sell = signal_prompt(manual_signal("s2", "ETH/USD", Side.SELL, NOW))
    assert "can't be sold short" in sell


def test_a_signal_for_a_kind_risk_toml_leaves_out_is_still_handed_over_but_told():
    stocks = frozenset({AssetClass.EQUITY})
    option = manual_signal("s1", "AAPL261120C00190000", Side.BUY, NOW)
    prompt = signal_prompt(option, stocks)
    assert "don't allow" in prompt and "don't propose one" in prompt
    assert "AAPL Nov 20 '26 190 call" in prompt and "<signal>" in prompt
    crypto = signal_prompt(manual_signal("s2", "BTC/USD", Side.BUY, NOW), stocks)
    assert "asset_classes in risk.toml" in crypto
    stock = signal_prompt(manual_signal("s3", "AAPL", Side.BUY, NOW), stocks)
    assert "don't allow" not in stock and "max_shares" in stock
    allowed = frozenset({AssetClass.EQUITY, AssetClass.OPTION})
    assert "don't allow" not in signal_prompt(option, allowed)


def test_an_option_ticket_counts_as_the_runs_ticket():
    runs = tuple(
        ToolRun(ToolCall(f"c{i}", name, {}, ""), None, True, {"outcome": out, "ticket_id": tid})
        for i, (name, out, tid) in enumerate(
            [
                ("propose_option_order", "queued", "t-1"),
                ("propose_order", "queued", "t-2"),
                ("propose_order", "blocked", "t-3"),
                ("get_risk_limits", "queued", "t-4"),
            ]
        )
    )
    assert queued_tickets(TurnResult("", runs, 1, "answered")) == ("t-1", "t-2")


# -- TradingView webhooks ---------------------------------------------------------------------


def alert_body(secret, ticker, **fields):
    data = {"alert": "any", "secret": secret, "ticker": ticker, "action": "buy", **fields}
    return json.dumps(data).encode()


@pytest.mark.parametrize(
    ("ticker", "symbol", "kind"),
    [
        ("NVDA", "NVDA", AssetClass.EQUITY),
        ("NASDAQ:NVDA", "NVDA", AssetClass.EQUITY),
        ("BRK.B", "BRK.B", AssetClass.EQUITY),
        ("BTCUSD", "BTC/USD", AssetClass.CRYPTO),
        ("btc/usd", "BTC/USD", AssetClass.CRYPTO),
        ("BTC-USD", "BTC/USD", AssetClass.CRYPTO),
        ("COINBASE:BTCUSD", "BTC/USD", AssetClass.CRYPTO),
        ("KRAKEN:RNDRUSD", "RNDR/USD", AssetClass.CRYPTO),  # any coin, on a crypto exchange
        ("AAPL261120C00190000", "AAPL261120C00190000", AssetClass.OPTION),
        ("OPRA:AAPL261120C190.0", "AAPL261120C00190000", AssetClass.OPTION),
        ("SPY261219P452.5", "SPY261219P00452500", AssetClass.OPTION),
    ],
)
def test_webhook_reads_stocks_options_and_pairs(ticker, symbol, kind):
    store = Alerts(Journal())
    secret = store.add("any")
    signal = parse_alert(alert_body(secret, ticker, time="t1"), store, NOW)
    assert signal.instrument.symbol == symbol and signal.instrument.asset_class is kind
    assert webhook_symbol(ticker) == symbol


@pytest.mark.parametrize(
    ("ticker", "reason"),
    [
        ("BINANCE:BTCUSDT", "quoted in USDT; only US dollar pairs are traded"),
        ("BTCUSDT", "quoted in USDT"),
        ("BTC/USDT", "quoted in USDT"),
        ("ETH/BTC", "quoted in BTC"),
        ("BTC-EUR", "quoted in EUR"),
        ("BINANCE:WEIRD", "not a US dollar crypto pair"),
        ("AAPL261340C00190000", "no valid expiry date"),
        ("AAPL261120C00000000", "zero strike"),
        ("AAPL261131C190", "not a valid option contract"),
        ("<script>", "not a ticker"),
        ("A" * 100, "not a ticker"),
        ("", "not a ticker"),
    ],
)
def test_webhook_refuses_other_pairs_and_bad_contracts(ticker, reason):
    store = Alerts(Journal())
    secret = store.add("any")
    with pytest.raises(AlertError, match=re.escape(reason)) as exc:
        parse_alert(alert_body(secret, ticker), store, NOW)
    assert exc.value.status == 400


def test_alert_symbol_lists_take_pairs_and_contracts():
    store = Alerts(Journal())
    secret = store.add("any", frozenset({"btcusd", "AAPL261120C00190000", "nvda"}))
    [alert] = store.active()
    assert alert.symbols == {"BTC/USD", "AAPL261120C00190000", "NVDA"}
    for ticker in ("BTC/USD", "COINBASE:BTCUSD", "OPRA:AAPL261120C190", "NASDAQ:NVDA"):
        parse_alert(alert_body(secret, ticker), store, NOW)
    for ticker in ("ETH/USD", "AAPL", "AAPL261120C00195000"):
        with pytest.raises(AlertError, match="only for"):
            parse_alert(alert_body(secret, ticker), store, NOW)
    with pytest.raises(ValueError, match="quoted in USDT"):
        store.add("other", frozenset({"BINANCE:BTCUSDT"}))
    with pytest.raises(ValueError, match="not a ticker"):
        store.add("other", frozenset({"nv da"}))


# -- the web UI's signal form and list -----------------------------------------------------


def web_app(asset_classes=frozenset({AssetClass.EQUITY})):
    journal = Journal(check_same_thread=False)
    limits = RiskLimits(asset_classes=asset_classes)
    web = WebApp(
        journal,
        snapshot=lambda: Snapshot(error="no broker"),
        place=lambda item, by: "",
        halt_path=Path("/nonexistent/HALT"),
        limits=lambda: {},
        describe=cli.summarize,
        trading=UiTrader(lambda: None, limits=lambda: limits),
        key="k3y",
        port=8700,
    )
    return web, journal


def post(web, path, body):
    h = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}
    return web.handle("POST", path, h, body.encode())


def get(web, path):
    return web.handle("GET", path, {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"})


def flash(resp):
    return urllib.parse.unquote(dict(resp.headers)["Location"])


def test_the_signal_form_takes_pairs_and_contracts():
    web, journal = web_app()
    resp = post(web, "/signals/new", "symbol=btc%2Fusd&side=buy&entry=65000&stop=60000")
    assert "Queued buy BTC/USD" in flash(resp)
    assert "Crypto is not in risk.toml's asset_classes: the risk checks will refuse it" in flash(
        resp
    )
    resp = post(web, "/signals/new", "symbol=aapl261120c00190000&side=buy&entry=2.5&stop=1.2")
    assert "Queued buy AAPL261120C00190000" in flash(resp) and "Option is not in" in flash(resp)
    assert "not in risk.toml" not in flash(post(web, "/signals/new", "symbol=NVDA&side=buy"))
    queued = SignalQueue(journal).unhandled()
    assert [s.instrument.asset_class for s in queued] == [
        AssetClass.CRYPTO,
        AssetClass.OPTION,
        AssetClass.EQUITY,
    ]
    assert queued[1].instrument.option.strike == D(190)
    for bad in ("BTC%2FEUR", "AAPL261340C00190000", "AAPL261120C0019000", "BTC%2FUSDT", "a+b"):
        resp = post(web, "/signals/new", f"symbol={bad}&side=buy")
        assert "A symbol is a ticker" in flash(resp) or "expiry" in flash(resp), bad
    assert len(SignalQueue(journal).unhandled()) == 3


def test_the_signals_page_links_pairs_and_contracts():
    web, journal = web_app()
    queue = SignalQueue(journal)
    queue.submit(manual_signal("s1", "BTC/USD", Side.BUY, NOW))
    queue.submit(manual_signal("s2", "AAPL261120C00190000", Side.BUY, NOW))
    body = get(web, "/signals").body
    assert '<a class="sym" href="/symbol?s=BTC/USD">BTC/USD</a>' in body
    assert '<a class="sym" href="/symbol?s=AAPL">AAPL Nov 20 &#x27;26 190 call</a>' in body
    assert body.count("the risk checks will refuse it") == 2
    assert 'maxlength="21"' in body
    allowed = frozenset({AssetClass.EQUITY, AssetClass.OPTION, AssetClass.CRYPTO})
    web, journal = web_app(allowed)
    SignalQueue(journal).submit(manual_signal("s1", "BTC/USD", Side.BUY, NOW))
    assert "will refuse it" not in get(web, "/signals").body
    assert "<h1>BTC/USD</h1>" in get(web, "/symbol?s=BTC/USD").body


def test_signal_instrument_names_what_a_symbol_looks_like():
    assert signal_instrument(" brk-b ").symbol == "BRK-B"
    assert signal_instrument("sol-usd").symbol == "SOL/USD"
    with pytest.raises(ValueError, match="crypto pair such as BTC/USD"):
        signal_instrument("BTC/EUR")
    with pytest.raises(ValueError, match="expiry"):
        signal_instrument("AAPL261399C00190000")


def test_the_signal_command_takes_pairs_and_contracts(capsys, tmp_path):
    path = str(tmp_path / "j.db")
    assert cli.main(["signal", "buy", "eth-usd", "--journal", path]) == 0
    assert "queued: buy ETH/USD" in capsys.readouterr().out
    assert cli.main(["signal", "sell", "TSLA270117P00200000", "--journal", path]) == 0
    assert cli.main(["signal", "buy", "BTC/EUR", "--journal", path]) == 2
    assert "crypto pair such as BTC/USD" in capsys.readouterr().err
    kinds = [s.instrument.asset_class for s in SignalQueue(Journal(path)).unhandled()]
    assert kinds == [AssetClass.CRYPTO, AssetClass.OPTION]


def test_a_signal_run_is_told_not_to_chase():
    prompt = signal_prompt(manual_signal("s1", "AMD", Side.BUY, NOW, entry=D(150)))
    assert "get_quote" in prompt and "Don't chase" in prompt and "within 3%" in prompt
    assert "rationale" in prompt
