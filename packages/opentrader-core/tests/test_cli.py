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


@pytest.mark.usefixtures("old_quotes_ok")
def test_chat_exits_cleanly(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cli.desk, "AisuiteGateway", lambda: object())
    inputs = iter(["", "exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    (tmp_path / "ABC.csv").write_text(CSV)
    argv = ["chat", "--model", "fake:model", "--data", "csv", "--data-dir", str(tmp_path)]
    assert cli.main([*argv, "--paper-state", ""]) == 0
    out = capsys.readouterr().out
    assert "fake:model" in out and "csv" in out and "paper:main" in out


def test_halt_resume_and_risk(capsys, isolated_home):
    assert cli.main(["halt"]) == 0
    assert (isolated_home / "HALT").exists()
    cli.main(["risk"])
    out = capsys.readouterr().out
    assert "defaults" in out and "max_order_notional = 10000" in out and "halted = yes" in out
    assert cli.main(["resume"]) == 0
    assert not (isolated_home / "HALT").exists()
    assert "resumed" in capsys.readouterr().out


def test_risk_reports_a_bad_file(tmp_path, capsys):
    bad = tmp_path / "risk.toml"
    bad.write_text("max_oder = 5\n")
    assert cli.main(["risk", "--risk", str(bad)]) == 2
    assert "unknown risk settings" in capsys.readouterr().err


def test_ticket_text():
    from datetime import UTC, datetime
    from decimal import Decimal

    from opentrader.core import Instrument, OrderIntent, Side
    from opentrader.governance import RiskReport, Ticket
    from opentrader.governance.risk import CheckResult

    intent = OrderIntent(
        "paper:main", Instrument("AAPL"), Side.BUY, Decimal("10"), rationale="breakout"
    )
    report = RiskReport((CheckResult("a", True), CheckResult("b", True)))
    ticket = Ticket(
        "t-1", intent, "paper", Decimal("231.5"), Decimal("2315"), report, datetime.now(UTC)
    )
    text = cli.format_ticket(ticket)
    assert "BUY 10 AAPL market, about $2,315.00 at 231.5" in text
    assert "Why: breakout" in text and "all 2 passed" in text


@pytest.mark.usefixtures("old_quotes_ok")
def test_chat_places_an_approved_order_and_journals_it(monkeypatch, capsys, tmp_path):
    from opentrader.models import AssistantTurn, ToolCall

    args = {"symbol": "ABC", "side": "buy", "quantity": 4, "rationale": "test"}
    turns = [
        AssistantTurn(None, (ToolCall("c1", "propose_order", args, ""),)),
        AssistantTurn("Bought 4 ABC."),
    ]

    class Gateway:
        def complete(self, **kwargs):
            return turns.pop(0)

    monkeypatch.setattr(cli.desk, "AisuiteGateway", Gateway)
    inputs = iter(["buy 4 abc", "y", "exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    (tmp_path / "ABC.csv").write_text(CSV)
    journal = tmp_path / "journal.db"
    argv = ["chat", "--model", "fake:model", "--data", "csv", "--data-dir", str(tmp_path)]
    assert cli.main([*argv, "--paper-state", "", "--journal", str(journal)]) == 0
    out = capsys.readouterr().out
    assert "BUY 4 ABC market, about $42.00 at 10.5" in out and "Bought 4 ABC." in out

    assert cli.main(["journal", "--journal", str(journal)]) == 0
    log = capsys.readouterr().out
    for kind in ("proposal", "risk_check", "approval", "order", "fill"):
        assert kind in log
    assert "buy 4 ABC market (test)" in log and "filled at 10.5" in log
    cli.main(["journal", "--journal", str(journal), "--all"])
    assert "model_turn" in capsys.readouterr().out


def test_journal_without_a_file(tmp_path, capsys):
    assert cli.main(["journal", "--journal", str(tmp_path / "none.db")]) == 0
    assert "no journal yet" in capsys.readouterr().out


def test_empty_opentrader_home_falls_back_to_the_default(monkeypatch):
    from pathlib import Path

    monkeypatch.setenv("OPENTRADER_HOME", "")
    assert cli.home() == Path("~/.opentrader").expanduser()


def test_ctrl_c_at_a_prompt_means_no(monkeypatch):
    def interrupt(prompt=""):
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", interrupt)
    assert cli._confirm("ok? ") is False


def test_journal_command_with_the_journal_off(capsys):
    assert cli.main(["journal", "--journal", ""]) == 0
    assert "in-memory" in capsys.readouterr().out


# -- connect, disconnect and connectors ------------------------------------------------------


def answers(monkeypatch, *values):
    it = iter(values)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(it))


def test_connect_checks_then_saves_and_chat_finds_it(
    monkeypatch, capsys, tmp_path, memory_keychain
):
    (tmp_path / "ABC.csv").write_text(CSV)
    answers(monkeypatch, str(tmp_path))
    assert cli.main(["connect", "csv:mine"]) == 0
    out = capsys.readouterr().out
    assert f"Checked: {tmp_path}" in out and "chat --data csv:mine" in out
    assert memory_keychain.saved == {("opentrader", "csv:mine:directory"): str(tmp_path)}
    data, _ = cli.open_connectors("csv:mine", None, None)
    assert isinstance(data, CsvMarketData)
    assert cli.main(["connectors", "--check", "csv:mine"]) == 0
    assert "from the OS keychain" in capsys.readouterr().out


def test_connect_saves_nothing_when_the_check_fails(monkeypatch, capsys, tmp_path, memory_keychain):
    answers(monkeypatch, str(tmp_path / "missing"))
    assert cli.main(["connect", "csv:mine"]) == 1
    assert "nothing was saved" in capsys.readouterr().err
    assert memory_keychain.saved == {}
    answers(monkeypatch, str(tmp_path / "missing"))
    assert cli.main(["connect", "csv:mine", "--no-check"]) == 0
    assert memory_keychain.saved


def test_connect_requires_values_and_survives_ctrl_c(monkeypatch, capsys, memory_keychain):
    answers(monkeypatch, "")
    assert cli.main(["connect", "csv"]) == 2
    assert "is required" in capsys.readouterr().err

    def interrupt(prompt=""):
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", interrupt)
    assert cli.main(["connect", "csv"]) == 1
    assert "cancelled" in capsys.readouterr().out
    assert memory_keychain.saved == {}


def test_connect_without_a_keychain_names_the_env_vars(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr("opentrader.connectors.credentials._keyring", lambda: None)
    answers(monkeypatch, str(tmp_path))
    assert cli.main(["connect", "csv"]) == 1
    err = capsys.readouterr().err
    assert "keyring package" in err and "OPENTRADER_CSV_DIRECTORY" in err


def test_connect_handles_unknown_and_keyless_connectors(capsys, memory_keychain):
    assert cli.main(["connect", "nope:x"]) == 2
    assert "unknown connector" in capsys.readouterr().err
    assert cli.main(["connect", "paper"]) == 0
    assert "needs no keys" in capsys.readouterr().out
    assert memory_keychain.saved == {}


def test_disconnect_removes_saved_values(monkeypatch, capsys, tmp_path, memory_keychain):
    answers(monkeypatch, str(tmp_path))
    cli.main(["connect", "csv:mine"])
    capsys.readouterr()
    assert cli.main(["disconnect", "csv:mine"]) == 0
    assert "Removed 1" in capsys.readouterr().out and memory_keychain.saved == {}
    assert cli.main(["disconnect", "csv:mine"]) == 0
    assert "Nothing was saved" in capsys.readouterr().out


def test_connectors_lists_installed_and_checks(monkeypatch, capsys, memory_keychain):
    assert cli.main(["connectors"]) == 0
    out = capsys.readouterr().out
    assert "paper" in out and "csv" in out and "yfinance" in out
    monkeypatch.delenv("OPENTRADER_CSV_DIRECTORY", raising=False)
    assert cli.main(["connectors", "--check", "paper", "--check", "csv"]) == 1
    out = capsys.readouterr().out
    assert "check: ok, paper account" in out
    assert "missing Folder" in out and "opentrader connect csv" in out


# -- standing rules --------------------------------------------------------------------------


def test_rules_add_list_revoke(capsys, tmp_path):
    journal = str(tmp_path / "journal.db")
    assert cli.main(["rules", "--journal", journal]) == 0
    assert "no standing rules" in capsys.readouterr().out
    add = ["rules", "--journal", journal, "add", "--max-notional", "500", "--symbol", "aapl,msft"]
    assert cli.main([*add, "--side", "buy", "--per-day", "3", "--days", "7"]) == 0
    out = capsys.readouterr().out
    rule_id = out.split()[3].rstrip(":")
    assert rule_id.startswith("r-") and "in AAPL, MSFT, buys only, at most 3 a day" in out
    assert cli.main(["rules", "--journal", journal]) == 0
    assert rule_id in capsys.readouterr().out
    assert cli.main(["rules", "--journal", journal, "revoke", rule_id]) == 0
    assert cli.main(["rules", "--journal", journal]) == 0
    assert "no standing rules" in capsys.readouterr().out
    assert cli.main(["rules", "--journal", journal, "--all"]) == 0
    assert "[revoked]" in capsys.readouterr().out
    assert cli.main(["rules", "--journal", journal, "revoke", rule_id]) == 1
    assert "already revoked" in capsys.readouterr().err


def test_rules_refuse_bad_values_and_need_the_journal(capsys, tmp_path):
    journal = str(tmp_path / "journal.db")
    assert cli.main(["rules", "--journal", journal, "add", "--max-notional", "30000"]) == 2
    assert "hard limit" in capsys.readouterr().err
    assert cli.main(["rules", "--journal", journal, "add", "--max-notional", "lots"]) == 2
    assert "not a number" in capsys.readouterr().err
    assert (
        cli.main(["rules", "--journal", journal, "add", "--max-notional", "5", "--days", "0"]) == 2
    )
    assert cli.main(["rules", "--journal", "", "add", "--max-notional", "5"]) == 2
    assert "journal" in capsys.readouterr().err


@pytest.mark.usefixtures("old_quotes_ok")
def test_chat_places_a_rule_covered_order_without_asking(monkeypatch, capsys, tmp_path):
    from opentrader.models import AssistantTurn, ToolCall

    journal = str(tmp_path / "journal.db")
    assert cli.main(["rules", "--journal", journal, "add", "--max-notional", "100"]) == 0
    args = {"symbol": "ABC", "side": "buy", "quantity": 4}
    turns = [
        AssistantTurn(None, (ToolCall("c1", "propose_order", args, ""),)),
        AssistantTurn("Done."),
    ]

    class Gateway:
        def complete(self, **kwargs):
            return turns.pop(0)

    monkeypatch.setattr(cli.desk, "AisuiteGateway", Gateway)
    inputs = iter(["buy 4 abc", "exit"])  # no "y": the rule approves
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    (tmp_path / "ABC.csv").write_text(CSV)
    argv = ["chat", "--model", "m", "--data", "csv", "--data-dir", str(tmp_path)]
    assert cli.main([*argv, "--paper-state", "", "--journal", journal]) == 0
    out = capsys.readouterr().out
    assert "1 standing rule approves some paper orders" in out
    assert "Approved by standing rule r-" in out and "Done." in out
    cli.main(["journal", "--journal", journal])
    assert "approved by rule:r-" in capsys.readouterr().out


def test_risk_shows_hard_limits_and_holidays(capsys):
    assert cli.main(["risk"]) == 0
    out = capsys.readouterr().out
    assert "hard limits" in out and "max_position_pct <= 100" in out
    assert "next market holidays" in out


# -- playbooks and skills --------------------------------------------------------------------


def test_playbooks_and_skills_commands(capsys):
    assert cli.main(["playbooks"]) == 0
    out = capsys.readouterr().out
    assert "swing" in out and "max_position_pct = 15" in out
    assert cli.main(["skills"]) == 0
    out = capsys.readouterr().out
    assert "position-sizing" in out and "trade-plan" in out


@pytest.mark.usefixtures("old_quotes_ok")
def test_chat_with_a_playbook(monkeypatch, capsys, tmp_path, isolated_home):
    from opentrader.models import AssistantTurn, ToolCall

    folder = isolated_home / "playbooks" / "tiny"
    folder.mkdir(parents=True)
    (folder / "PLAYBOOK.md").write_text(
        "---\ndescription: tiny desk\nmodel: fake:desk-model\nskills: [trade-plan]\n"
        "tools: [get_quote, propose_order, made_up]\nrisk:\n  max_order_notional: 30\n---\n"
        "Only tiny trades.\n"
    )
    seen = {}
    args = {"symbol": "ABC", "side": "buy", "quantity": 4}
    turns = [
        AssistantTurn(None, (ToolCall("c0", "load_skill", {"name": "trade-plan"}, ""),)),
        AssistantTurn(None, (ToolCall("c1", "propose_order", args, ""),)),
        AssistantTurn("Too big for this desk."),
    ]

    class Gateway:
        def complete(self, model, messages, tools):
            seen.setdefault("model", model)
            seen.setdefault("system", messages[0]["content"])
            seen.setdefault("tools", sorted(t["function"]["name"] for t in tools))
            seen["last"] = messages[-1]
            return turns.pop(0)

    monkeypatch.setattr(cli.desk, "AisuiteGateway", Gateway)
    inputs = iter(["buy 4 abc", "exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    (tmp_path / "ABC.csv").write_text(CSV)
    argv = ["chat", "--playbook", "tiny", "--data", "csv", "--data-dir", str(tmp_path)]
    assert cli.main([*argv, "--paper-state", "", "--journal", ""]) == 0
    captured = capsys.readouterr()
    assert seen["model"] == "fake:desk-model" and "tiny playbook" in captured.out
    assert "Only tiny trades." in seen["system"] and "- trade-plan:" in seen["system"]
    assert "position-sizing" not in seen["system"]
    assert seen["tools"] == ["get_quote", "load_skill", "propose_order", "read_skill_file"]
    assert "made_up" in captured.err
    assert "order_notional" in seen["last"]["content"]  # $42 is over the playbook's $30 cap


def test_chat_with_an_unknown_playbook_stops(capsys):
    assert cli.main(["chat", "--playbook", "nope", "--model", "m"]) == 2
    assert "unknown playbook 'nope'" in capsys.readouterr().err


def test_risk_with_a_playbook(capsys):
    assert cli.main(["risk", "--playbook", "swing"]) == 0
    out = capsys.readouterr().out
    assert "tightened by the swing playbook" in out and "max_position_pct = 15" in out


def _doctor_argv(tmp_path, *extra):
    (tmp_path / "AAPL.csv").write_text(CSV)
    return ["doctor", "--data", "csv", "--data-dir", str(tmp_path), "--symbol", "AAPL", *extra]


def test_doctor_checks_everything_but_the_model(capsys, tmp_path):
    assert cli.main(_doctor_argv(tmp_path, "--skip-model")) == 0
    out = capsys.readouterr().out
    assert "ok    risk limits from defaults" in out
    assert "ok    account paper:main: equity $100,000.00" in out
    assert "quote AAPL 10.5" in out and "model anthropic:claude-sonnet-5-5: skipped" in out
    assert out.rstrip().endswith("all good")


def test_doctor_model_call(monkeypatch, capsys, tmp_path):
    from opentrader.models import AssistantTurn, ToolCall, Usage

    answers = {
        "tools": AssistantTurn(None, (ToolCall("c1", "ping", {"reply": "ok"}),), usage=Usage(9, 3)),
        "talks": AssistantTurn("ok!"),
    }

    class Gateway:
        def complete(self, *, model, messages, tools=None, **settings):
            assert [t["function"]["name"] for t in tools] == ["ping"]
            if model == "x:broken":
                raise RuntimeError("bad key")
            return answers[model.split(":")[1]]

    monkeypatch.setattr(cli.checks, "AisuiteGateway", Gateway)
    assert cli.main(_doctor_argv(tmp_path, "--model", "x:tools")) == 0
    assert "ok    model x:tools answered and called a tool (12 tokens)" in capsys.readouterr().out
    assert cli.main(_doctor_argv(tmp_path, "--model", "x:talks")) == 0
    assert "warn  model x:talks answered without calling the tool" in capsys.readouterr().out
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setitem(cli.PROVIDER_KEYS, "x", "ANTHROPIC_API_KEY")
    assert cli.main(_doctor_argv(tmp_path, "--model", "x:broken")) == 1
    out = capsys.readouterr().out
    assert "FAIL  model x:broken: RuntimeError: bad key" in out
    assert "ANTHROPIC_API_KEY is not set" in out and "1 problem found" in out


def test_doctor_reports_bad_settings_and_missing_data(capsys, tmp_path):
    bad = tmp_path / "risk.toml"
    bad.write_text("nope = 1\n")
    argv = _doctor_argv(tmp_path, "--skip-model", "--risk", str(bad), "--symbol", "ZZZZ")
    assert cli.main(argv) == 1
    out = capsys.readouterr().out
    assert "FAIL  risk settings" in out and "FAIL  quote for ZZZZ" in out
    assert "2 problems found" in out


def test_chat_ends_when_the_token_budget_is_spent(monkeypatch, capsys, tmp_path):
    from opentrader.models import AssistantTurn, Usage

    class Gateway:
        def complete(self, **kwargs):
            return AssistantTurn("hi", usage=Usage(400, 200))

    monkeypatch.setattr(cli.desk, "AisuiteGateway", Gateway)
    inputs = iter(["one", "two", "never asked"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    (tmp_path / "ABC.csv").write_text(CSV)
    argv = ["chat", "--model", "m", "--data", "csv", "--data-dir", str(tmp_path)]
    assert cli.main([*argv, "--paper-state", "", "--token-budget", "500"]) == 0
    assert "used 600 tokens; its budget is 500" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main([*argv, "--token-budget", "-1"])


@pytest.mark.parametrize("days", ["nan", "inf", "1e12", "-1"])
def test_rules_add_rejects_bad_days_without_a_traceback(capsys, tmp_path, days):
    journal = str(tmp_path / "journal.db")
    argv = ["rules", "--journal", journal, "add", "--max-notional", "5", "--days", days]
    assert cli.main(argv) == 2
    assert "positive number of days" in capsys.readouterr().err


def test_ticket_shows_the_bracket():
    from datetime import UTC, datetime
    from decimal import Decimal

    from opentrader.core import Instrument, OrderIntent, Side
    from opentrader.governance import RiskReport, Ticket

    intent = OrderIntent(
        "paper:main",
        Instrument("AAPL"),
        Side.BUY,
        Decimal("10"),
        stop_loss=Decimal("220"),
        take_profit=Decimal("250"),
    )
    ticket = Ticket("t-1", intent, "paper", Decimal("231.5"), None, RiskReport(), datetime.now(UTC))
    text = cli.format_ticket(ticket)
    assert "Protected by: stop-loss 220 (loses about $115.00), take-profit 250" in text
