"""End to end: a paper order from a chat message to a fill, through every real layer.

Only the language model is replaced. A local HTTP server speaks the OpenAI-compatible chat API
that aisuite's Ollama provider uses, so the real model client, tool schemas, agent loop, tool
registry, risk engine, approval ticket, paper broker, state file and journal all run.
"""

import json
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from opentrader import cli
from opentrader.journal import Journal

CSV = (
    "date,open,high,low,close,volume\n"
    "2026-10-13,230,233,229,231.5,1000\n"
    "2026-10-14,231.5,234,230.5,233.25,1200\n"
)


def tool_call(name, **args):
    return {"name": name, "arguments": args}


class FakeModelServer:
    """Answers each chat request with the next scripted reply and keeps every request."""

    def __init__(self):
        self.script = []
        self.requests = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                server.requests.append(body)
                data = json.dumps(server.reply(body)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.http = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def reply(self, body):
        step = self.script.pop(0)
        message = {"role": "assistant", "content": None}
        if isinstance(step, str):
            message["content"], finish = step, "stop"
        else:
            message["tool_calls"] = [
                {
                    "id": f"call_{len(self.requests)}_{i}",
                    "type": "function",
                    "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])},
                }
                for i, c in enumerate(step)
            ]
            finish = "tool_calls"
        return {
            "id": f"chatcmpl-{len(self.requests)}",
            "object": "chat.completion",
            "created": 0,
            "model": body["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }

    def tool_results(self, request):
        return {
            m["tool_call_id"]: json.loads(m["content"])
            for m in request["messages"]
            if m["role"] == "tool"
        }


@pytest.fixture
def model(monkeypatch):
    server = FakeModelServer()
    monkeypatch.setenv("OLLAMA_API_URL", server.url)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    yield server
    server.http.shutdown()


@pytest.fixture
def workspace(tmp_path, old_quotes_ok):
    data = tmp_path / "data"
    data.mkdir()
    (data / "AAPL.csv").write_text(CSV)
    return tmp_path


def run_chat(monkeypatch, workspace, lines):
    answers = iter(lines)
    prompts = []

    def fake_input(prompt=""):
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr("builtins.input", fake_input)
    argv = [
        "chat",
        "--model",
        "ollama:fake-model",
        "--data",
        "csv",
        "--data-dir",
        str(workspace / "data"),
        "--paper-state",
        str(workspace / "paper.json"),
        "--journal",
        str(workspace / "journal.db"),
    ]
    assert cli.main(argv) == 0
    return prompts


def test_paper_order_end_to_end(model, workspace, monkeypatch, capsys):
    # Session 1: look up the price, propose a buy, the user approves, it fills.
    model.script = [
        [tool_call("get_quote", symbol="AAPL")],
        [
            tool_call(
                "propose_order",
                symbol="AAPL",
                side="buy",
                quantity=4,
                rationale="Closed at a new high",
            )
        ],
        "Bought 4 AAPL at 233.25.",
    ]
    prompts = run_chat(monkeypatch, workspace, ["buy 4 apple", "y", "exit"])
    out = capsys.readouterr().out

    assert "  Place this order? [y/N] " in prompts
    assert "BUY 4 AAPL market, about $933.00 at 233.25" in out
    assert "Why: Closed at a new high" in out and "Bought 4 AAPL at 233.25." in out

    first, second, third = model.requests
    assert first["model"] == "fake-model"
    tool_names = {t["function"]["name"] for t in first["tools"]}
    assert {"get_quote", "get_account", "propose_order", "cancel_order"} <= tool_names
    quote = model.tool_results(second)["call_1_0"]
    assert quote["ok"] and quote["result"]["last"] == "233.25"
    proposal = model.tool_results(third)["call_2_0"]["result"]
    assert proposal["outcome"] == "submitted"
    assert proposal["order"]["status"] == "filled"
    ticket = proposal["ticket_id"]

    state = json.loads((workspace / "paper.json").read_text())
    assert state["positions"] == {"AAPL": ["4", "233.25"]}
    assert Decimal(state["cash"]) == Decimal("100000") - Decimal("933.00")

    # Session 2, a fresh process state: the position is still there, a sell is approved,
    # and an oversized buy is blocked before the user is asked.
    model.requests.clear()
    model.script = [
        [tool_call("propose_order", symbol="AAPL", side="sell", quantity=4)],
        "Sold.",
        [tool_call("propose_order", symbol="AAPL", side="buy", quantity=500)],
        "That is over your per-order limit.",
    ]
    prompts = run_chat(monkeypatch, workspace, ["sell it all", "y", "buy 500", "exit"])
    assert prompts.count("  Place this order? [y/N] ") == 1
    blocked = model.tool_results(model.requests[3])["call_3_0"]["result"]
    assert blocked["outcome"] == "blocked" and "order_notional" in blocked["failed_checks"]

    state = json.loads((workspace / "paper.json").read_text())
    assert state["positions"] == {} and Decimal(state["cash"]) == Decimal("100000")

    # The journal tells the whole story, tied together by ticket.
    journal = Journal(workspace / "journal.db")
    assert [e.kind for e in journal.events(ticket_id=ticket)] == [
        "proposal",
        "risk_check",
        "approval",
        "order",
        "fill",
    ]
    assert journal.count("approval") == 2 and journal.count("fill") == 2
    assert [e.payload["passed"] for e in journal.events(kind="risk_check")] == [True, True, False]
    assert len({e.session_id for e in journal.events(kind="session_start")}) == 2
    turns = journal.events(kind="model_turn")
    assert turns[0].payload["tool_calls"][0]["name"] == "get_quote"
    assert turns[0].payload["usage"]["input_tokens"] == 10

    capsys.readouterr()
    cli.main(["journal", "--journal", str(workspace / "journal.db")])
    log = capsys.readouterr().out
    assert "buy 4 AAPL market (Closed at a new high)" in log
    assert "blocked: order_notional" in log


def test_declined_ticket_places_nothing_end_to_end(model, workspace, monkeypatch, capsys):
    model.script = [
        [tool_call("propose_order", symbol="AAPL", side="buy", quantity=1)],
        "Okay, I did not place it.",
    ]
    run_chat(monkeypatch, workspace, ["buy one", "n", "exit"])
    result = model.tool_results(model.requests[1])["call_1_0"]["result"]
    assert result["outcome"] == "declined" and "order" not in result
    assert not (workspace / "paper.json").exists()  # the account never changed
    assert Journal(workspace / "journal.db").count("order") == 0


def test_halted_trading_end_to_end(model, workspace, monkeypatch, capsys):
    assert cli.main(["halt"]) == 0
    model.script = [
        [tool_call("propose_order", symbol="AAPL", side="buy", quantity=1)],
        "Trading is halted.",
    ]
    prompts = run_chat(monkeypatch, workspace, ["buy one", "exit"])
    assert "  Place this order? [y/N] " not in prompts
    assert "trading is halted" in capsys.readouterr().out
    result = model.tool_results(model.requests[1])["call_1_0"]["result"]
    assert result["outcome"] == "blocked" and "kill_switch" in result["failed_checks"]
