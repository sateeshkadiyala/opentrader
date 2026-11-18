"""Model usage: every call metered in the journal, and the monthly caps in usage.toml."""

from __future__ import annotations

import os
import urllib.parse
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from opentrader import cli
from opentrader.core import SendResult, Side
from opentrader.governance.usage import MeteredGateway, UsageLimits, UsageMeter, on_surface
from opentrader.journal import Journal
from opentrader.models import AssistantTurn, Usage
from opentrader.models.gateway import UsageCapReached
from opentrader.runtime import Engine, Session
from opentrader.surfaces.web import Snapshot, WebApp
from opentrader.tools import ToolRegistry
from opentrader.triggers import AutomationConfig, Inbox, Notify, Outbox, manual_signal
from opentrader.triggers.runner import Agent, Automation

NOW = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)
HOST = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


USED = Usage(100, 20)


class Model:
    def __init__(self, usage=USED):
        self.usage = usage
        self.calls = []

    def complete(self, *, model, messages, tools=None, **settings):
        self.calls.append(model)
        return AssistantTurn("hi", usage=self.usage)


class Notifier:
    def __init__(self):
        self.sent = []

    def send(self, notification):
        self.sent.append(notification)
        return SendResult(True, "1")


def metered(tmp_path, text=None, clock=None):
    clock = clock or Clock()
    journal = Journal(tmp_path / "journal.db", clock=clock)
    path = tmp_path / "usage.toml"
    if text is not None:
        path.write_text(text)
    return UsageMeter(journal, path), journal, clock


def ask(gateway, model="fake:big"):
    return gateway.complete(model=model, messages=[{"role": "user", "content": "hi"}])


def test_every_call_is_recorded_with_its_model_and_surface(tmp_path):
    meter, journal, _ = metered(tmp_path)  # no usage.toml: no caps, as before
    chat = MeteredGateway(Model(), meter, "chat")
    ask(chat)
    ask(on_surface(chat, "desk:risk"))
    ask(MeteredGateway(Model(None), meter, "reviewer"), "ollama:qwen3:8b")  # no counts
    events = journal.events(kind="model_usage")
    assert [(e.payload["surface"], e.payload["known"]) for e in events] == [
        ("chat", True),
        ("desk:risk", True),
        ("reviewer", False),
    ]
    assert events[2].payload["input_tokens"] is None  # unknown, not guessed
    month = meter.month()
    assert (month.total.calls, month.total.tokens, month.total.unknown) == (3, 240, 1)
    assert month.by_model["ollama:qwen3:8b"].tokens == 0
    assert set(month.by_surface) == {"chat", "desk:risk", "reviewer"}
    assert on_surface(Model(), "chat").__class__ is Model  # an unmetered gateway stays so


def test_a_busy_journal_doesnt_lose_a_paid_call(tmp_path, monkeypatch):
    import sqlite3

    meter, journal, _ = metered(tmp_path)
    naps = []
    meter._sleep = naps.append
    real, fails = meter.journal.record, [2]

    def busy(kind, payload, **kw):  # another process holds the write lock, twice
        if kind == "model_usage" and fails[0]:
            fails[0] -= 1
            raise sqlite3.OperationalError("database is locked")
        return real(kind, payload, **kw)

    monkeypatch.setattr(meter.journal, "record", busy)
    ask(MeteredGateway(Model(), meter, "chat"))
    assert len(journal.events(kind="model_usage")) == 1 and len(naps) == 2


def test_months_are_calendar_months_in_new_york(tmp_path):
    late = Clock(datetime(2026, 11, 1, 3, 30, tzinfo=UTC))  # 23:30 on October 31 there
    meter, _, _ = metered(tmp_path, clock=late)
    ask(MeteredGateway(Model(), meter, "chat"))
    assert meter.month().total.tokens == 120 and f"{meter.month().start:%B}" == "October"
    late.now = datetime(2026, 11, 1, 4, 30, tzinfo=UTC)  # 00:30 on November 1
    assert meter.month().total.tokens == 0 and f"{meter.month().start:%B}" == "November"


def test_at_the_cap_calls_are_refused_and_each_event_comes_once(tmp_path):
    meter, journal, _ = metered(tmp_path, "monthly_tokens = 200\nwarn_pct = 50\n")
    model = Model()
    engine = Engine(MeteredGateway(model, meter, "chat"), ToolRegistry())
    session = Session(model="fake:big")
    assert engine.run(session, "one").stop_reason == "answered"  # 120: past the warning
    assert [e.payload["used"] for e in journal.events(kind="usage_warning")] == [120]
    assert engine.run(session, "two").stop_reason == "answered"  # 240: past the cap
    for _ in range(2):
        result = engine.run(session, "three")
        assert result.stop_reason == "usage_cap"
    assert "model usage cap is reached (240 of 200 tokens)" in result.text
    assert "until November 1 (New York time)" in result.text and "usage.toml" in result.text
    assert len(model.calls) == 2  # the refused turns never reached the model
    assert len(journal.events(kind="usage_warning")) == 1
    [reached] = journal.events(kind="usage_cap_reached")
    assert reached.payload == {"month": "2026-10", "scope": "all", "used": 240, "cap": 200}


def test_a_models_own_cap_and_prices(tmp_path, monkeypatch):
    meter, _, _ = metered(
        tmp_path,
        '[models."fake:big"]\nmonthly_tokens = 100\ninput_per_million = 3\n'
        "output_per_million = 15\n",
    )
    gateway = MeteredGateway(Model(), meter, "chat")
    ask(gateway)
    monkeypatch.setenv("OPENTRADER_HOSTED", "1")
    with pytest.raises(UsageCapReached, match="usage of fake:big cap.*your provider raises it"):
        ask(gateway)
    ask(gateway, "fake:small")  # no cap of its own, and none overall
    month = meter.month()
    limits = meter.limits()
    assert limits.cost("fake:big", month.by_model["fake:big"]) == Decimal("0.0006")
    assert limits.cost("fake:small", month.by_model["fake:small"]) is None


@pytest.mark.parametrize(
    "text",
    ["monthly_tokens = 'lots'\n", "monthly_tokens = -1\n", "montly_tokens = 5\n", "x = [\n"],
)
def test_a_usage_file_that_cant_be_read_refuses_every_call(tmp_path, text):
    meter, _, _ = metered(tmp_path, text)
    with pytest.raises(UsageCapReached, match="can't be read"):
        ask(MeteredGateway(Model(), meter, "chat"))


def test_at_the_cap_a_signal_is_skipped_with_why_and_the_alert_goes_once(tmp_path):
    meter, journal, clock = metered(tmp_path, "monthly_tokens = 100\n")
    notifier = Notifier()
    box = Outbox(journal, Inbox(journal), [(Notify("slack:a"), notifier)], clock=clock)
    ask(MeteredGateway(Model(), meter, "chat"))  # 120 of 100

    def make_agent(playbook, model, origin, budget):
        gateway = MeteredGateway(Model(), meter, "signal")
        return Agent(Engine(gateway, ToolRegistry()), Session(model="fake:big"))

    auto = Automation(journal, AutomationConfig(), make_agent, clock=clock)
    auto.signals.submit(manual_signal("s1", "AAPL", Side.BUY, NOW))
    [outcome] = auto.run_once()
    assert outcome.skipped and "cap is reached" in (outcome.error or "")
    assert auto.signals.unhandled() == []  # not tried again and again
    handled = auto.signals.handled()["s1"]
    assert handled["outcome"].startswith("skipped: This month's model usage cap is reached")
    assert "s1" in auto.signals.retryable()  # Signals in the web UI can retry it later
    box.run_once()
    box.run_once()
    # not "s1 failed"
    assert [n.title for n in notifier.sent] == ["Main · PAPER · Model usage cap reached"]


def chat(monkeypatch, tmp_path, isolated_home, usage):
    (isolated_home / "usage.toml").parent.mkdir(parents=True, exist_ok=True)
    (isolated_home / "usage.toml").write_text(usage)
    model = Model()
    monkeypatch.setattr(cli.desk, "AisuiteGateway", lambda: model)
    inputs = iter(["hello", "exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    journal = tmp_path / "journal.db"
    argv = ["chat", "--model", "fake:big", "--broker", "paper", "--paper-state", ""]
    assert cli.main([*argv, "--data", "csv", "--journal", str(journal)]) == 0
    return model, Journal(journal)


def test_the_chat_meters_its_calls_and_says_when_it_is_refused(
    monkeypatch, capsys, tmp_path, isolated_home
):
    model, journal = chat(monkeypatch, tmp_path, isolated_home, "warn_pct = 90\n")
    [event] = journal.events(kind="model_usage")
    assert event.payload["surface"] == "chat" and event.payload["model"] == "fake:big"
    model, _ = chat(monkeypatch, tmp_path, isolated_home, "monthly_tokens = 'lots'\n")
    assert model.calls == []
    assert "Model calls are refused: the usage caps in" in capsys.readouterr().out


def test_usage_command_shows_the_month_by_model_and_surface(
    monkeypatch, capsys, tmp_path, isolated_home
):
    meter, _, clock = metered(tmp_path)
    ask(MeteredGateway(Model(), meter, "chat"))
    ask(MeteredGateway(Model(None), meter, "signal"), "ollama:qwen3:8b")
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "usage.toml").write_text(
        'monthly_tokens = 1000\n\n[models."fake:big"]\ninput_per_million = 10\n'
    )
    monkeypatch.setattr(cli.risk, "Journal", lambda path, **kw: Journal(path, clock=clock))
    assert cli.main(["usage", "--journal", str(tmp_path / "journal.db")]) == 0
    out = capsys.readouterr().out
    assert "model usage in October 2026 (New York time)" in out
    assert "120 tokens (100 in, 20 out), 2 calls, 1 with no token count" in out
    assert "cap 1,000 tokens: 880 left (12% used)" in out
    assert "  fake:big: 120 tokens (100 in, 20 out), 1 call, about $0.00" in out
    assert "  signal: 0 tokens (0 in, 0 out), 1 call, 1 with no token count" in out


def web(tmp_path, clock):
    journal = Journal(tmp_path / "journal.db", clock=clock, check_same_thread=False)
    return WebApp(
        journal,
        snapshot=lambda: Snapshot(error="no broker"),
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=dict,
        describe=cli.summarize,
        usage_path=tmp_path / "usage.toml",
        key="k3y",
        port=8700,
    )


def test_the_usage_page_shows_the_month_and_saves_the_cap(tmp_path):
    meter, _, clock = metered(tmp_path, '# mine\n[models."fake:big"]\nmonthly_tokens = 500\n')
    ask(MeteredGateway(Model(), meter, "chat"))
    app = web(tmp_path, clock)
    page = app.handle("GET", "/settings/usage", HOST).body
    assert "October 2026 (New York time): <strong>120</strong> tokens; no monthly cap" in page
    assert 'data-label="Model">fake:big' in page and 'action="/settings/usage/save"' in page
    form = urllib.parse.urlencode({"monthly_tokens": "2,000", "warn_pct": "75"})
    resp = app.handle("POST", "/settings/usage/save", HOST, form.encode())
    assert "Saved" in urllib.parse.unquote(dict(resp.headers)["Location"])
    text = (tmp_path / "usage.toml").read_text()
    assert text.startswith("# mine\nmonthly_tokens = 2000\nwarn_pct = 75\n")
    assert UsageLimits.load(tmp_path / "usage.toml").models["fake:big"].monthly_tokens == 500
    assert (
        "120</strong> of 2,000 tokens; 1,880 left (6% used)"
        in app.handle("GET", "/settings/usage", HOST).body
    )


def test_hosted_the_cap_cant_be_changed_from_the_page(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENTRADER_HOSTED", "1")
    (tmp_path / "usage.toml").write_text("monthly_tokens = 100\n")
    app = web(tmp_path, Clock())
    page = app.handle("GET", "/settings/usage", HOST).body
    assert "Your provider sets the monthly cap" in page and "/settings/usage/save" not in page
    form = urllib.parse.urlencode({"monthly_tokens": "999999999", "warn_pct": "80"})
    resp = app.handle("POST", "/settings/usage/save", HOST, form.encode())
    assert "can't be changed here" in urllib.parse.unquote(dict(resp.headers)["Location"])
    assert (tmp_path / "usage.toml").read_text() == "monthly_tokens = 100\n"


def test_a_usage_file_that_cant_be_looked_at_refuses_calls_like_one_that_cant_be_parsed(
    tmp_path, monkeypatch
):
    (tmp_path / "plain").write_text("")
    journal = Journal(tmp_path / "journal.db", clock=Clock())
    meter = UsageMeter(journal, tmp_path / "plain" / "usage.toml")  # a file for a folder
    with pytest.raises(UsageCapReached, match="can't be read"):
        ask(MeteredGateway(Model(), meter, "chat"))

    meter, _, _ = metered(tmp_path, "monthly_tokens = 100\n")
    real = Path.stat

    def denied(self, **kw):
        if self == meter.path:
            raise PermissionError(13, "Permission denied")
        return real(self, **kw)

    monkeypatch.setattr(Path, "stat", denied)
    with pytest.raises(UsageCapReached, match="can't be read.*Permission denied"):
        ask(MeteredGateway(Model(), meter, "chat"))
    monkeypatch.setattr(Path, "stat", real)
    assert meter.limits().monthly_tokens == 100  # looked at again, and read


def test_a_same_sized_usage_file_swapped_in_is_read_again(tmp_path):
    meter, _, _ = metered(tmp_path, "monthly_tokens = 900\n")
    assert meter.limits().monthly_tokens == 900
    before = meter.path.stat()
    new = tmp_path / "new.toml"
    new.write_text("monthly_tokens = 100\n")  # the same size, swapped in within one tick
    new.replace(meter.path)
    os.utime(meter.path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert meter.limits().monthly_tokens == 100


def test_each_refusal_raises_its_own_exception(tmp_path):
    # a kept exception raised again grows its traceback, holding every refused call's frames
    meter, _, _ = metered(tmp_path, "x = [\n")
    errors = []
    for _ in range(2):
        with pytest.raises(ValueError) as caught:
            meter.limits()
        errors.append(caught.value)
    assert errors[0] is not errors[1] and str(errors[0]) == str(errors[1])


def test_odd_token_counts_never_take_tokens_off_the_month(tmp_path):
    meter, journal, _ = metered(tmp_path, "monthly_tokens = 200\n")
    ask(MeteredGateway(Model(), meter, "chat"))  # 120
    ask(MeteredGateway(Model(Usage(-1000, 50)), meter, "chat"))
    ask(MeteredGateway(Model(Usage(-5, -5)), meter, "chat"))
    last = journal.events(kind="model_usage")[-2:]
    assert [(e.payload["input_tokens"], e.payload["known"]) for e in last] == [
        (0, True),
        (None, False),
    ]
    assert meter.month().total.tokens == 170
    ask(MeteredGateway(Model(), meter, "chat"))  # 290: the cap still holds
    with pytest.raises(UsageCapReached):
        ask(MeteredGateway(Model(), meter, "chat"))


def test_past_the_warning_later_calls_take_no_write_lock(tmp_path, monkeypatch):
    meter, journal, _ = metered(tmp_path, "monthly_tokens = 1000\nwarn_pct = 10\n")
    locked = []
    real = meter.journal.record_when
    monkeypatch.setattr(
        meter.journal, "record_when", lambda *a, **kw: locked.append(a[0]) or real(*a, **kw)
    )
    gateway = MeteredGateway(Model(), meter, "chat")
    for _ in range(5):
        ask(gateway)  # 120 each: past 10% at once
    assert locked == ["usage_warning"]
    for _ in range(4):
        ask(gateway)  # 1,080: the cap
    for _ in range(3):
        with pytest.raises(UsageCapReached):
            ask(gateway)
    assert locked == ["usage_warning", "usage_cap_reached"]
    assert len(journal.events(kind="usage_warning")) == 1
    assert len(journal.events(kind="usage_cap_reached")) == 1


def test_a_cap_raised_during_the_month_warns_and_alerts_again(tmp_path):
    meter, journal, clock = metered(tmp_path, "monthly_tokens = 200\nwarn_pct = 50\n")
    notifier = Notifier()
    box = Outbox(journal, Inbox(journal), [(Notify("slack:a"), notifier)], clock=clock)
    gateway = MeteredGateway(Model(), meter, "chat")
    ask(gateway)
    ask(gateway)  # 240 of 200
    box.run_once()
    meter.path.write_text("monthly_tokens = 400\nwarn_pct = 50\n# raised\n")  # another size
    ask(gateway)  # 360 of 400: past the warning, not the cap
    ask(gateway)  # 480 of 400
    with pytest.raises(UsageCapReached, match="480 of 400"):
        ask(gateway)
    box.run_once()
    box.run_once()
    assert [
        (e.payload["cap"], e.payload["used"]) for e in journal.events(kind="usage_warning")
    ] == [
        (200, 120),
        (400, 360),
    ]
    assert [e.payload["cap"] for e in journal.events(kind="usage_cap_reached")] == [200, 400]
    assert [n.title.removeprefix("Main · PAPER · ") for n in notifier.sent] == [
        "Model usage at 50% of this month's cap",
        "Model usage cap reached",
        "Model usage at 50% of this month's cap",
        "Model usage cap reached",
    ]


def test_the_month_handed_out_is_a_copy(tmp_path):
    meter, _, _ = metered(tmp_path)
    ask(MeteredGateway(Model(), meter, "chat"))
    month = meter.month()
    ask(MeteredGateway(Model(), meter, "signal"))  # another thread's call, say
    assert (month.total.calls, set(month.by_surface)) == (1, {"chat"})
    assert meter.month().total.calls == 2


def test_sessions_on_one_journal_share_one_meter(tmp_path):
    journal = Journal(tmp_path / "journal.db", clock=Clock())

    def desk():
        return cli.build_desk(
            model="fake:big",
            playbook_name=None,
            data_ref=None,
            data_dir=None,
            paper_state=None,
            risk_config=None,
            journal=journal,
            keeps_journal=True,
            broker_ref="paper",
            token_budget=0,
            source="signal:s1",
        )

    first, second = desk().engine.gateway, desk().engine.gateway
    assert first.meter is second.meter  # one connection, and the month read once
    assert UsageMeter.of(journal, None) is not first.meter  # another usage.toml, another meter


def test_hosted_a_broken_usage_file_isnt_shown_to_the_customer(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENTRADER_HOSTED", "1")
    meter, _, clock = metered(tmp_path, "x = [\n")
    with pytest.raises(UsageCapReached) as caught:
        ask(MeteredGateway(Model(), meter, "chat"))
    assert "your provider's usage caps can't be read" in str(caught.value)
    assert str(tmp_path) not in str(caught.value)
    page = web(tmp_path, clock).handle("GET", "/settings/usage", HOST).body
    assert "your provider's usage caps" in page and str(tmp_path) not in page
    check = cli.Checkup(echo=lambda line: None)
    monkeypatch.setenv("OPENTRADER_USAGE", str(meter.path))
    assert cli._doctor_usage(str(tmp_path / "journal.db"), check) is None  # the web checkup
    assert check.failed == 1 and all(str(tmp_path) not in text for _, text in check.lines)


def test_the_doctor_makes_no_unmetered_model_call(monkeypatch, capsys, tmp_path, isolated_home):
    model = Model()
    monkeypatch.setattr(cli.checks, "AisuiteGateway", lambda: model)
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "usage.toml").write_text("monthly_tokens = 'lots'\n")
    journal = tmp_path / "journal.db"
    (tmp_path / "AAPL.csv").write_text("date,open,high,low,close,volume\n2026-10-14,10,11,9,10,1\n")
    argv = ["doctor", "--data", "csv", "--data-dir", str(tmp_path), "--symbol", "AAPL"]
    argv += ["--broker", "paper", "--paper-state", "", "--journal", str(journal)]
    cli.main([*argv, "--model", "fake:big"])
    assert "model checks skipped: their calls couldn't be metered" in capsys.readouterr().out
    assert model.calls == []

    (isolated_home / "usage.toml").write_text("monthly_tokens = 1000\n")
    risk = tmp_path / "risk.toml"
    risk.write_text('[reviewer]\nmodel = "fake:reviewer"\nmode = "block"\n')
    cli.main([*argv, "--model", "fake:big", "--risk", str(risk)])
    assert model.calls == ["fake:big", "fake:reviewer"]
    events = Journal(journal).events(kind="model_usage")
    assert [e.payload["surface"] for e in events] == ["doctor", "doctor"]  # not "reviewer"
