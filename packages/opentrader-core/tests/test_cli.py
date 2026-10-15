import pytest

from opentrader import cli
from opentrader.builtin import CsvMarketData, PaperBroker

CSV = "date,open,high,low,close,volume\n2026-10-14,10,11,9,10.5,100\n"


def test_version(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert "opentrader" in capsys.readouterr().out


def test_registry_without_connectors_has_only_analysis_tools():
    assert cli.build_registry().names() == ["position_size", "risk_reward"]


def test_open_connectors_with_csv_and_paper(tmp_path):
    (tmp_path / "ABC.csv").write_text(CSV)
    data, broker = cli.open_connectors("csv", str(tmp_path), str(tmp_path / "paper.json"))
    assert isinstance(data, CsvMarketData) and isinstance(broker, PaperBroker)
    names = cli.build_registry(data, broker).names()
    assert {"get_quote", "get_bars", "get_account", "get_positions", "get_orders"} <= set(names)
    assert not any(n.startswith(("submit", "place", "propose")) for n in names)


def test_unknown_data_connector_degrades_gracefully(capsys):
    assert cli.open_connectors("nope", None, None) == (None, None)
    assert "no market data" in capsys.readouterr().err


def test_chat_exits_cleanly(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cli, "AisuiteGateway", lambda: object())
    inputs = iter(["", "exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    (tmp_path / "ABC.csv").write_text(CSV)
    argv = ["chat", "--model", "fake:model", "--data", "csv", "--data-dir", str(tmp_path)]
    assert cli.main([*argv, "--paper-state", ""]) == 0
    out = capsys.readouterr().out
    assert "fake:model" in out and "csv" in out and "paper account" in out
