import pytest

from opentrader import cli


def test_version(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert "opentrader" in capsys.readouterr().out


def test_builtin_registry_has_no_trade_tools_yet():
    reg = cli.build_registry()
    assert reg.names() == ["position_size", "risk_reward"]


def test_chat_exits_cleanly(monkeypatch, capsys):
    monkeypatch.setattr(cli, "AisuiteGateway", lambda: object())
    inputs = iter(["", "exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    assert cli.main(["chat", "--model", "fake:model"]) == 0
    assert "fake:model" in capsys.readouterr().out
