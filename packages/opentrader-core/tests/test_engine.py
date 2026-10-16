import json
from types import SimpleNamespace

import pytest

from opentrader.models import AssistantTurn, ToolCall, parse_openai_response
from opentrader.runtime import Engine, Session, TierPolicy
from opentrader.tools import BUILTIN_TOOLS, Tier, ToolRegistry, tool


class ScriptedGateway:
    """Returns pre-scripted turns and records what the engine sent."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.calls = []

    def complete(self, *, model, messages, tools=None, **settings):
        self.calls.append({"model": model, "messages": [dict(m) for m in messages], "tools": tools})
        return self.turns.pop(0)


@tool(Tier.TRADE)
def propose_order(symbol: str, quantity: int) -> dict:
    """Propose an order.

    Args:
        symbol: Ticker.
        quantity: Shares.
    """
    return {"proposed": symbol, "quantity": quantity}


def registry(*extra):
    reg = ToolRegistry()
    reg.register_all([*BUILTIN_TOOLS, *extra])
    return reg


def call(name, **args):
    return ToolCall(id=f"call_{name}", name=name, arguments=args, raw_arguments=json.dumps(args))


def tool_messages(session):
    return [json.loads(m["content"]) for m in session.messages if m["role"] == "tool"]


def test_plain_answer_in_one_step():
    gw = ScriptedGateway([AssistantTurn(text="Hello")])
    session = Session(model="fake:model")
    result = Engine(gw, registry()).run(session, "hi")
    assert (result.text, result.steps, result.stop_reason) == ("Hello", 1, "answered")
    assert gw.calls[0]["model"] == "fake:model"
    assert {t["function"]["name"] for t in gw.calls[0]["tools"]} == {"position_size", "risk_reward"}
    assert [m["role"] for m in session.messages] == ["system", "user", "assistant"]


def test_analyze_tool_runs_and_result_goes_back_to_model():
    args = dict(account_equity=10000, risk_percent=1, entry=100, stop=95)
    gw = ScriptedGateway(
        [AssistantTurn(text=None, tool_calls=(call("position_size", **args),)), AssistantTurn("20")]
    )
    session = Session(model="m")
    result = Engine(gw, registry()).run(session, "size it")
    assert result.text == "20" and result.steps == 2
    assert result.tool_runs[0].ok and result.tool_runs[0].result["shares"] == 20
    assert tool_messages(session) == [{"ok": True, "result": result.tool_runs[0].result}]
    sent = gw.calls[1]["messages"]
    assert sent[2]["tool_calls"][0]["function"]["name"] == "position_size"
    assert sent[3]["tool_call_id"] == "call_position_size"


def test_trade_tool_is_blocked_without_approver():
    gw = ScriptedGateway(
        [
            AssistantTurn(None, (call("propose_order", symbol="AAPL", quantity=5),)),
            AssistantTurn("ok"),
        ]
    )
    session = Session(model="m")
    result = Engine(gw, registry(propose_order)).run(session, "buy")
    run = result.tool_runs[0]
    assert not run.ok and not run.decision.allowed
    assert "approver" in tool_messages(session)[0]["result"]


def test_trade_tool_asks_the_approver():
    seen = []

    def approver(spec, c):
        seen.append((spec.tier, c.arguments))
        return True

    gw = ScriptedGateway(
        [
            AssistantTurn(None, (call("propose_order", symbol="AAPL", quantity=5),)),
            AssistantTurn("ok"),
        ]
    )
    result = Engine(gw, registry(propose_order), TierPolicy(approver)).run(Session("m"), "buy")
    assert seen == [(Tier.TRADE, {"symbol": "AAPL", "quantity": 5})]
    assert result.tool_runs[0].ok and result.tool_runs[0].decision.decided_by == "user"


def test_declined_trade_is_not_executed():
    gw = ScriptedGateway(
        [
            AssistantTurn(None, (call("propose_order", symbol="AAPL", quantity=5),)),
            AssistantTurn("ok"),
        ]
    )
    result = Engine(gw, registry(propose_order), TierPolicy(lambda s, c: False)).run(
        Session("m"), "x"
    )
    assert result.tool_runs[0].result == "not run: declined by the user"


def test_tool_errors_and_unknown_tools_are_reported_to_the_model():
    bad = call("position_size", account_equity=1000, risk_percent=1, entry=10, stop=10)
    gw = ScriptedGateway([AssistantTurn(None, (bad, call("nope"))), AssistantTurn("sorry")])
    session = Session(model="m")
    result = Engine(gw, registry()).run(session, "x")
    first, second = tool_messages(session)
    assert not first["ok"] and "entry and stop must differ" in first["result"]
    assert not second["ok"] and "unknown tool" in second["result"]
    assert result.text == "sorry"


def test_unparseable_arguments_do_not_run_the_tool():
    broken = ToolCall("c1", "position_size", {}, "{not json", parse_error="bad json")
    gw = ScriptedGateway([AssistantTurn(None, (broken,)), AssistantTurn("ok")])
    result = Engine(gw, registry()).run(Session("m"), "x")
    assert "invalid arguments" in result.tool_runs[0].result


def test_step_limit_stops_a_looping_model():
    looping = [AssistantTurn(None, (call("risk_reward", entry=10, stop=9, target=12),))] * 3
    result = Engine(ScriptedGateway(looping), registry(), max_steps=3).run(Session("m"), "x")
    assert result.stop_reason == "step_limit" and len(result.tool_runs) == 3


def test_parse_openai_response():
    fn = SimpleNamespace(name="risk_reward", arguments='{"entry": 10, "stop": 9, "target": 12}')
    msg = SimpleNamespace(content=None, tool_calls=[SimpleNamespace(id="t1", function=fn)])
    resp = SimpleNamespace(
        choices=[SimpleNamespace(message=msg, finish_reason="tool_calls")],
        usage=SimpleNamespace(prompt_tokens=12, completion_tokens=3),
    )
    turn = parse_openai_response(resp)
    assert turn.tool_calls[0].arguments == {"entry": 10, "stop": 9, "target": 12}
    assert turn.usage.input_tokens == 12 and turn.finish_reason == "tool_calls"


def test_parse_openai_response_flags_bad_arguments():
    fn = SimpleNamespace(name="x", arguments="[1, 2]")
    msg = SimpleNamespace(content="", tool_calls=[SimpleNamespace(id="t1", function=fn)])
    turn = parse_openai_response(SimpleNamespace(choices=[SimpleNamespace(message=msg)]))
    assert turn.tool_calls[0].parse_error


def test_empty_answer_is_stored_as_a_placeholder():
    session = Session(model="m")
    result = Engine(ScriptedGateway([AssistantTurn(text=None)]), registry()).run(session, "hi")
    assert result.text == ""
    assert session.messages[-1] == {"role": "assistant", "content": "(no answer)"}


def test_interrupt_during_a_tool_still_answers_every_tool_call():
    def stop(spec, call):
        raise KeyboardInterrupt

    calls = (
        call("position_size", account_equity=1, risk_percent=1, entry=2, stop=1),
        call("propose_order", symbol="AAPL", quantity=1),
        call("risk_reward", entry=1, stop=0.5, target=2),
    )
    session = Session(model="m")
    gw = ScriptedGateway([AssistantTurn(None, calls)])
    engine = Engine(gw, registry(propose_order), TierPolicy(approver=stop))
    with pytest.raises(KeyboardInterrupt):
        engine.run(session, "go")
    tool_ids = [m["tool_call_id"] for m in session.messages if m["role"] == "tool"]
    assert tool_ids == [c.id for c in calls]
    assert tool_messages(session)[1:] == [{"ok": False, "result": "not run: interrupted"}] * 2


def test_non_finite_tool_results_never_reach_the_provider():
    @tool(Tier.ANALYZE)
    def blowup() -> dict:
        """Return infinity."""
        return {"x": float("inf")}

    gw = ScriptedGateway([AssistantTurn(None, (call("blowup"),)), AssistantTurn("ok")])
    session = Session(model="m")
    Engine(gw, registry(blowup)).run(session, "go")
    assert tool_messages(session) == [
        {"ok": False, "result": "the tool returned a non-finite number"}
    ]
