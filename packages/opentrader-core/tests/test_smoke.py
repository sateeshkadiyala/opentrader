"""`opentrader smoke`: a real round trip on a paper account, here the built-in paper broker
with a CSV price; the model is a stand-in."""

import json

from opentrader import cli
from opentrader.models import AssistantTurn, ToolCall

CSV = "date,open,high,low,close,volume\n2026-10-14,10,11,9,10.5,100\n"


def argv(tmp_path, *extra):
    (tmp_path / "AAPL.csv").write_text(CSV)
    state = tmp_path / "paper.json"
    return [
        "smoke",
        "--data",
        "csv",
        "--data-dir",
        str(tmp_path),
        "--symbol",
        "AAPL",
        "--paper-state",
        str(state),
        *extra,
    ]


def test_orders_go_out_and_are_canceled(capsys, tmp_path):
    assert cli.main(argv(tmp_path, "--skip-model")) == 0
    out = capsys.readouterr().out
    assert "test buys rest at 10.18" in out  # 3% under the price: inside the 5% band
    assert out.count("reached the broker and the journal (open)") == 2
    assert out.count("canceled") == 2
    assert out.rstrip().endswith("all good: orders reach the broker and come back")
    orders = json.loads((tmp_path / "paper.json").read_text())["orders"]
    assert orders and all(o["status"] == "canceled" for o in orders)


def test_a_live_account_is_refused_before_anything_opens(capsys, tmp_path):
    assert cli.main(argv(tmp_path, "--skip-model", "--broker", "alpaca:live")) == 2
    assert "runs on paper accounts only" in capsys.readouterr().out
    assert not (tmp_path / "paper.json").exists()


def test_a_blocked_order_says_which_check(capsys, tmp_path):
    risk = tmp_path / "risk.toml"
    risk.write_text("max_order_notional = 5\n")
    assert cli.main(argv(tmp_path, "--skip-model", "--risk", str(risk))) == 1
    out = capsys.readouterr().out
    assert "FAIL  limit buy was blocked: order_notional:" in out
    assert "bracket buy" not in out


def test_the_model_reads_a_quote(monkeypatch, capsys, tmp_path):
    turns = []

    class Gateway:
        def complete(self, *, model, messages, tools=None, **settings):
            if not turns:
                turns.append(1)
                return AssistantTurn(None, (ToolCall("c1", "get_quote", {"symbol": "AAPL"}),))
            return AssistantTurn("AAPL last traded at 10.50.")

    monkeypatch.setattr(cli.desk, "AisuiteGateway", Gateway)
    assert cli.main(argv(tmp_path, "--model", "x:m")) == 0
    out = capsys.readouterr().out
    assert "ok    model x:m looked up the quote and said: AAPL last traded at 10.50." in out


def test_a_model_that_skips_the_tools_is_flagged(monkeypatch, capsys, tmp_path):
    class Gateway:
        def complete(self, **kwargs):
            return AssistantTurn("Probably about 10 dollars.")

    monkeypatch.setattr(cli.desk, "AisuiteGateway", Gateway)
    assert cli.main(argv(tmp_path, "--model", "x:m")) == 0
    assert "warn  model x:m answered without looking up the quote" in capsys.readouterr().out
