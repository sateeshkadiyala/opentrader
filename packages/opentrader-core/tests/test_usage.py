"""Model usage: every call metered in the journal, and the monthly caps in usage.toml."""

from __future__ import annotations

import urllib.parse
from datetime import UTC, datetime
from decimal import Decimal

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
    assert [n.title for n in notifier.sent] == ["Model usage cap reached"]  # not "s1 failed"


def chat(monkeypatch, tmp_path, isolated_home, usage):
    (isolated_home / "usage.toml").parent.mkdir(parents=True, exist_ok=True)
    (isolated_home / "usage.toml").write_text(usage)
    model = Model()
    monkeypatch.setattr(cli, "AisuiteGateway", lambda: model)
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
    monkeypatch.setattr(cli, "Journal", lambda path, **kw: Journal(path, clock=clock))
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
