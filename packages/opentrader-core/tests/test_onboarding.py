import urllib.parse
from decimal import Decimal

from opentrader import cli
from opentrader.core import Account
from opentrader.journal import Journal
from opentrader.surfaces.chat import WebChat
from opentrader.surfaces.web import Snapshot, Step, WebApp

D = Decimal
HEADERS = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}


def Chat(model):  # noqa: N802
    return WebChat(lambda c: None, str, model=model)


def app(tmp_path, *, account="alpaca:paper", mode="paper", chat=None, risk=None, doctor=None):
    acct = Account(account, "USD", D(10000), D(10000), D(10000)) if account else None
    snap = Snapshot(account=acct) if acct else Snapshot(error="no keys for alpaca:paper")
    return WebApp(
        Journal(check_same_thread=False),
        snapshot=lambda: snap,
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {"max_order_notional": "10000", "max_position_pct": "25"},
        describe=cli.summarize,
        key="k3y",
        port=8700,
        broker_mode=lambda: mode,
        chat=chat,
        risk_path=risk,
        doctor=doctor,
    )


def get(web, path):
    return web.handle("GET", path, HEADERS).body


def post(web, path, body=""):
    resp = web.handle("POST", path, HEADERS, body.encode())
    return urllib.parse.unquote(dict(resp.headers).get("Location", ""))


def steps(web):
    return [(s.title, s.done) for s in web._onboarding(web.snapshot())]


def test_each_step_reads_the_real_state(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    chat = Chat("anthropic:claude-sonnet-5-5")
    risk = tmp_path / "risk.toml"
    web = app(tmp_path, chat=chat, risk=risk, doctor=lambda skip, model: [("ok", "fine")])
    assert steps(web) == [
        ("Connect a paper account", True),
        ("Pick a model", False),
        ("Check the setup", False),
        ("Set your risk limits", False),
        ("Ask for a first trade idea", False),
        ("Approve or decline it", False),
    ]
    page = get(web, "/start")
    assert "0 of 6" not in page and "1 of 6 done" in page
    assert "<code>ANTHROPIC_API_KEY</code>" in page
    assert "You're on the defaults (max order notional 10000, max position pct 25)" in page
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    risk.write_text("max_order_notional = 5000\n")
    assert post(web, "/settings/doctor/run") == "/settings/doctor?msg=All good."
    web.journal.record("proposal", {"intent": None}, ticket_id="t-1")
    web.journal.record("decline", {"by": "web:local"}, ticket_id="t-1")
    assert all(done for _, done in steps(web))
    assert "6 of 6 done" in get(web, "/start")


def test_a_failed_check_leaves_the_step_open(tmp_path):
    web = app(tmp_path, doctor=lambda skip, model: [("fail", "no broker keys")])
    post(web, "/settings/doctor/run")
    assert dict(steps(web))["Check the setup"] is False
    assert web.journal.events(kind="doctor_run")[0].payload == {"problems": 1, "model": False}


def test_broker_notes_for_the_simulator_a_live_desk_and_no_account(tmp_path):
    assert "built-in simulator" in get(app(tmp_path, account="paper:main"), "/start")
    live = get(app(tmp_path, account="alpaca:live", mode="live"), "/start")
    assert "This desk runs a real-money account. Practise on paper first" in live
    none = app(tmp_path, account=None)
    assert dict(steps(none))["Connect a paper account"] is False
    assert "No account yet: no keys for alpaca:paper" in get(none, "/start")


def test_local_models_get_the_context_tip_and_the_ask_button_sends_a_plan_request(tmp_path):
    chat = Chat("ollama:qwen3.5")
    web = app(tmp_path, chat=chat)
    page = get(web, "/start")
    assert "OLLAMA_CONTEXT_LENGTH=32768" in page
    assert '<form method="post" action="/chat/send"' in page
    text = page.split('name="text" value="')[1].split('"')[0]
    assert post(web, "/chat/send", f"back=/start&text={urllib.parse.quote(text)}") == "/start"
    said = [e.text for e in chat.state().entries if e.role == "you"]
    assert said == [text.replace("&#x27;", "'")] and "AAPL" in text


def test_the_desk_shows_get_started_until_hidden_or_done(tmp_path):
    web = app(tmp_path)
    desk = get(web, "/")
    assert '<div class="card started"><strong>Get started</strong>' in desk
    assert "Next: Pick a model." in desk
    assert 'href="/start"' in get(web, "/settings")
    assert post(web, "/start/hide") == "/?msg=Hidden. Get started is still under Settings."
    assert "card started" not in get(web, "/")
    assert "Get started" in get(web, "/start")  # still there


def test_a_live_desk_is_not_a_paper_account_even_without_a_broker_mode(tmp_path):
    for web in (
        app(tmp_path, account="alpaca:live", mode="live"),
        app(tmp_path, account="alpaca:live", mode=None),
    ):
        assert dict(steps(web))["Connect a paper account"] is False
        assert "Practise on paper first" in get(web, "/start")


def test_a_broken_or_empty_risk_file_never_breaks_the_desk(tmp_path):
    risk = tmp_path / "risk.toml"

    def limits():
        raise ValueError("bad risk.toml")

    web = app(tmp_path, risk=risk)
    web.limits = limits
    risk.write_text("max_order_notional = = 5\n")
    assert "Get started" in get(web, "/")
    page = get(web, "/start")
    assert "Can't read risk.toml" in page and dict(steps(web))["Set your risk limits"] is False
    risk.write_text("max_order_notional = -5\n")
    assert dict(steps(web))["Set your risk limits"] is False
    risk.write_text("")
    assert dict(steps(web))["Set your risk limits"] is False
    assert "You're on the defaults." in get(web, "/start")
    risk.write_text("max_order_notional = 5000\n")
    assert dict(steps(web))["Set your risk limits"] is True


def test_only_your_own_decisions_tick_the_last_step(tmp_path):
    web = app(tmp_path)
    web.journal.record("decline", {"by": "system", "reason": "no approver"}, ticket_id="t-1")
    web.journal.record("approval", {"approval": {"approved_by": "rule:r-1"}}, ticket_id="t-2")
    assert dict(steps(web))["Approve or decline it"] is False
    web.journal.record("inbox_resolved", {"status": "declined", "by": "web:local"}, ticket_id="t-3")
    assert dict(steps(web))["Approve or decline it"] is True


def test_the_broker_error_is_escaped(tmp_path):
    web = app(tmp_path, account=None)
    web.snapshot = lambda: Snapshot(error="<script>alert(1)</script>")
    page = get(web, "/start")
    assert "<script>alert(1)" not in page and "&lt;script&gt;" in page


def test_the_card_stays_gone_once_every_step_was_done(tmp_path):
    web = app(tmp_path)
    web._onboarding = lambda snap: [Step("a", True, "")]
    assert "card started" not in get(web, "/")
    assert web.journal.count("onboarding_done") == 1
    web._onboarding = lambda snap: [Step("a", False, "")]
    assert "card started" not in get(web, "/")
