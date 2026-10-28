from datetime import UTC, datetime
from decimal import Decimal

import pytest

from opentrader import cli
from opentrader.core import ChatMessage, Side
from opentrader.journal import Journal
from opentrader.models import AssistantTurn, ToolCall
from opentrader.triggers import Automation, AutomationConfig, Inbox, Source, parse_call

D = Decimal
NOW = datetime(2026, 10, 19, 15, 0, tzinfo=UTC)
CSV = "date,open,high,low,close,volume\n2026-10-14,10,11,9,10.5,100\n"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("BUY NVDA @ 215 SL 208 TP 230 240", ("NVDA", Side.BUY, "215", "208", ["230", "240"])),
        ("BUY NVDA @ 215 SL 208 targets 230,240", ("NVDA", Side.BUY, "215", "208", ["230", "240"])),
        (
            "$nvda long above 215.50, stop 208, targets 230/240",
            ("NVDA", Side.BUY, "215.50", "208", ["230", "240"]),
        ),
        ("Bought AAPL at 226 stop loss: 220 tp1 235", ("AAPL", Side.BUY, "226", "220", ["235"])),
        ("BUY NVDA stop loss at 208, target at 230", ("NVDA", Side.BUY, None, "208", ["230"])),
        ("ALERT: BUY BRK.B @ 470 stop 460", ("BRK.B", Side.BUY, "470", "460", [])),
        ("SELL TSLA now", ("TSLA", Side.SELL, None, None, [])),
        ("Long $SPY entry 580 SL 575 PT 590", ("SPY", Side.BUY, "580", "575", ["590"])),
        ("short $AMD @ 150 stop 158", ("AMD", Side.SELL, "150", "158", [])),
        ("BUY AMZN @ 1,850 SL 1,800", ("AMZN", Side.BUY, "1850", "1800", [])),
        (
            "BUY AMZN 1,850.50 TP 1,900, 2,000",
            ("AMZN", Side.BUY, "1850.50", None, ["1900", "2000"]),
        ),
        ("BUY NVDA, stop below 208", ("NVDA", Side.BUY, None, "208", [])),
        ("BUY NVDA @ 215 target above 240", ("NVDA", Side.BUY, "215", None, ["240"])),
        ("BUY NVDA 215 SL 208", ("NVDA", Side.BUY, "215", "208", [])),
        ("BUY NVDA 215.5 SL 208.25", ("NVDA", Side.BUY, "215.5", "208.25", [])),
        ("BUY NVDA $215", ("NVDA", Side.BUY, "215", None, [])),
        ("BUY NVDA 215-217 SL 208", ("NVDA", Side.BUY, "215", "208", [])),
        ("SELL NVDA 215-217 SL 220", ("NVDA", Side.SELL, "217", "220", [])),
        ("BUY F @ .50", ("F", Side.BUY, "0.50", None, [])),
        ("BUY NVDA @ 215 TP1 230 TP2 240", ("NVDA", Side.BUY, "215", None, ["230", "240"])),
        (
            "BUY NVDA @ 215\nTP1: 230\nTP2: 240\nTP3: 250",
            ("NVDA", Side.BUY, "215", None, ["230", "240", "250"]),
        ),
        ("BUY NVDA @ 215 TP: 230 - 240", ("NVDA", Side.BUY, "215", None, ["230", "240"])),
        ("BUY SOFI @ 20 TP 23/25", ("SOFI", Side.BUY, "20", None, ["23", "25"])),
        ("TP 1 2 3 4 5 6 BUY NVDA", ("NVDA", Side.BUY, None, None, ["1", "2", "3", "4", "5"])),
        # percentages and multiples are not prices
        ("BUY NVDA @ 215 stop 2% target 10%", ("NVDA", Side.BUY, "215", None, [])),
        ("BUY NVDA @ 215 target 2x", ("NVDA", Side.BUY, "215", None, [])),
        # a stop or target on the wrong side of the entry is dropped
        ("BUY NVDA @ 215 SL 220 TP 210 230", ("NVDA", Side.BUY, "215", None, ["230"])),
        ("short TSLA @ 250 SL 240 TP 260 230", ("TSLA", Side.SELL, "250", None, ["230"])),
    ],
)
def test_parse_call_reads_common_formats(text, expected):
    symbol, side, entry, stop, targets = expected
    call = parse_call(text, NOW)
    assert call is not None and (call.symbol, call.side) == (symbol, side)
    assert call.entry == (D(entry) if entry else None) and call.stop == (D(stop) if stop else None)
    assert list(call.targets) == [D(t) for t in targets]


@pytest.mark.parametrize(
    "text",
    [
        "gm everyone, what do you think of NVDA?",  # no side
        "I think we go long here",  # no ticker
        "buy NVDA and sell AMD",  # two sides
        "BUY NVDA or AMD",  # two tickers
        "NVDA 220C buy",  # an option contract with no expiry: never guessed
        "buy $NVDA 220 calls",
        "",
        "BUY NVDA " + "x" * 3000,  # too long to be a call
        # not to trade
        "Don't buy NVDA",
        "Do not buy NVDA here",
        "Not buying NVDA",
        "Would not buy NVDA at 215",
        "Never short TSLA",
        "avoid buying NVDA",
        # news about an old call
        "BUY NVDA - TP hit! +15%",
        "Bought NVDA @ 215. SL moved to breakeven",
        "NVDA stopped out",
        "Sold NVDA, closed the trade",
    ],
)
def test_parse_call_skips_anything_unclear(text):
    assert parse_call(text, NOW) is None


def test_source_reads_only_listed_chats_and_authors():
    source = Source("telegram:main", frozenset({"-100"}), frozenset({"caller", "42"}))
    assert source.accepts("-100", "@Caller") and source.accepts("-100", "caller")
    assert source.accepts("-100", "42")  # a user id, for someone with no username
    assert not source.accepts("-100", "@someone") and not source.accepts("-200", "@caller")
    assert not source.accepts("-100", None)
    assert Source("discord:main", frozenset({"1"})).accepts("1", None)


def test_automation_config_reads_sources_and_refuses_mistakes():
    cfg = AutomationConfig.from_mapping(
        {
            "sources": [
                {"ref": "telegram:main", "chats": [-100123, "@calls"], "authors": ["@Caller"]}
            ]
        }
    )
    assert cfg.sources == (
        Source("telegram:main", frozenset({"-100123", "@calls"}), frozenset({"caller"})),
    )
    bad = [
        {"sources": [{"chats": ["1"]}]},
        {"sources": [{"ref": "telegram:main"}]},  # no chats: never read every chat
        {"sources": [{"ref": "telegram:main", "chats": []}]},
        {"sources": [{"ref": "telegram:main", "chats": "1"}]},
        {"sources": [{"ref": "telegram:main", "chats": ["1"], "groups": ["x"]}]},
        {"sources": [{"ref": "t:a", "chats": ["1"]}, {"ref": "t:a", "chats": ["2"]}]},
    ]
    for mapping in bad:
        with pytest.raises(ValueError):
            AutomationConfig.from_mapping(mapping)


class Feed:
    def __init__(self, *batches):
        self.batches = list(batches)

    def poll(self):
        if not self.batches:
            return []
        batch = self.batches.pop(0)
        if isinstance(batch, Exception):
            raise batch
        return batch


def msg(text, chat="-100", author="@caller", mid="1", handle=None):
    handle = handle or author.lstrip("@").lower()
    return ChatMessage("telegram:main", chat, mid, text, NOW, author, "Calls", handle)


def test_automation_queues_calls_from_the_feeds():
    source = Source("telegram:main", frozenset({"-100"}), frozenset({"caller"}))
    feed = Feed(
        [
            msg("BUY NVDA @ 215 SL 208", mid="1"),
            msg("gm all", mid="2"),
            msg("BUY AMD @ 150", author="@stranger", mid="3"),
            msg("BUY TSLA @ 250", chat="-999", mid="4"),
        ],
        ConnectionError("telegram is down"),
        [msg("BUY NVDA @ 215 SL 208", mid="1")],  # the same message again
    )
    seen = []
    auto = Automation(
        Journal(), AutomationConfig(), None, feeds=[(source, feed)], on_signal=seen.append
    )
    assert auto.read_feeds() == []
    [signal] = seen
    assert signal.signal_id == "telegram:main:-100:1" and signal.source == "telegram:main:Calls"
    assert signal.instrument.symbol == "NVDA" and signal.stop == D(208)
    assert signal.author == "@caller" and signal.raw_text == "BUY NVDA @ 215 SL 208"
    [failure] = auto.read_feeds()
    assert failure.origin == "source:telegram:main" and "telegram is down" in failure.error
    assert auto.read_feeds() == [] and len(seen) == 1
    assert [s.instrument.symbol for s in auto.signals.unhandled()] == ["NVDA"]


def test_automation_filters_on_the_handle_not_the_display_name():
    source = Source("telegram:main", frozenset({"-100"}), frozenset({"caller"}))
    feed = Feed(
        [
            msg("BUY NVDA @ 215", author="@caller", handle="777", mid="1"),  # a lookalike
            ChatMessage("telegram:main", "-100", "2", "BUY AMD @ 150", NOW, "caller"),  # no handle
        ]
    )
    seen = []
    auto = Automation(
        Journal(), AutomationConfig(), None, feeds=[(source, feed)], on_signal=seen.append
    )
    assert auto.read_feeds() == [] and seen == []


def test_automation_keeps_messages_when_some_chats_fail():
    source = Source("telegram:main", frozenset({"-100"}))
    feed = Feed([msg("BUY NVDA @ 215 SL 208")])
    feed.last_errors = ["chat -200: ConnectionError: down"]
    seen = []
    auto = Automation(
        Journal(), AutomationConfig(), None, feeds=[(source, feed)], on_signal=seen.append
    )
    [failure] = auto.read_feeds()
    assert failure.origin == "source:telegram:main" and "chat -200" in failure.error
    assert [s.instrument.symbol for s in seen] == ["NVDA"]


def test_parse_command(capsys):
    assert cli.main(["parse", "BUY NVDA @ 215 SL 208 TP 230 240"]) == 0
    out = capsys.readouterr().out
    assert "buy NVDA" in out and "stop 208" in out and "targets 230, 240" in out
    assert cli.main(["parse", "what about NVDA?"]) == 1
    assert "would be skipped" in capsys.readouterr().out


@pytest.mark.usefixtures("old_quotes_ok")
def test_a_chat_call_reaches_the_inbox(monkeypatch, capsys, tmp_path):
    args = {"symbol": "ABC", "side": "buy", "quantity": 4, "stop_loss": 9}
    turns = [
        AssistantTurn(None, (ToolCall("c1", "propose_order", args, ""),)),
        AssistantTurn("Proposed."),
    ]

    class Gateway:
        def complete(self, **kwargs):
            prompt = kwargs["messages"][-1]["content"]
            assert len(turns) < 2 or "from telegram:main:Calls" in prompt
            return turns.pop(0)

    config = tmp_path / "automation.toml"
    config.write_text('[[sources]]\nref = "telegram:main"\nchats = ["-100"]\n')
    feed = Feed([msg("BUY ABC @ 10.5 SL 9")])
    monkeypatch.setattr(cli.desk, "AisuiteGateway", Gateway)
    monkeypatch.setattr(cli.automation, "open_feeds", lambda cfg: [(s, feed) for s in cfg.sources])
    (tmp_path / "ABC.csv").write_text(CSV)
    journal = str(tmp_path / "journal.db")
    desk = ["--data", "csv", "--data-dir", str(tmp_path), "--paper-state", ""]
    argv = ["run", "--once", "--config", str(config), "--journal", journal, *desk]
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert "reading 1 chat(s) from telegram:main" in out
    assert "telegram:main:Calls: buy ABC from @caller queued" in out
    [item] = Inbox(Journal(journal)).pending(datetime.now(UTC))
    assert item.origin == "signal:telegram:main:-100:1"

    assert cli.main(["jobs", "--config", str(config)]) == 0
    assert "reads -100 from telegram:main" in capsys.readouterr().out


def test_run_stops_when_a_source_cannot_open(capsys, tmp_path):
    config = tmp_path / "automation.toml"
    config.write_text('[[sources]]\nref = "nosuch:main"\nchats = ["1"]\n')
    argv = ["run", "--once", "--config", str(config), "--journal", str(tmp_path / "j.db")]
    assert cli.main(argv) == 2
    assert "can't open nosuch:main" in capsys.readouterr().err
