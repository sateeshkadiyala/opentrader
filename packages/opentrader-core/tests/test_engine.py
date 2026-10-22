import json
from types import SimpleNamespace

import pytest

from opentrader.models import AssistantTurn, ToolCall, parse_openai_response
from opentrader.runtime import Engine, Session, TierPolicy
from opentrader.runtime.engine import EMPTY_NUDGE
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


def test_an_empty_reply_is_asked_once_more():
    args = dict(account_equity=10000, risk_percent=1, entry=100, stop=95)
    gw = ScriptedGateway(
        [
            AssistantTurn(text=None, tool_calls=(call("position_size", **args),)),
            AssistantTurn(text="  "),
            AssistantTurn(text="Buy 20 shares."),
        ]
    )
    session = Session(model="m")
    result = Engine(gw, registry()).run(session, "plan PANW")
    assert (result.text, result.steps, result.stop_reason) == ("Buy 20 shares.", 3, "answered")
    assert gw.calls[2]["messages"][-1] == {"role": "user", "content": EMPTY_NUDGE}
    assert session.messages[-1] == {"role": "assistant", "content": "Buy 20 shares."}
    # asked that once: it isn't kept, so a saved chat doesn't show it as the user's words
    assert all(m.get("content") != EMPTY_NUDGE for m in session.messages)


def test_trimming_before_the_retry_keeps_the_question_and_its_tool_results():
    @tool(Tier.READ)
    def get_bars(symbol: str) -> str:
        """Bars.

        Args:
            symbol: The symbol.
        """
        return "x" * 3000

    gw = ScriptedGateway(
        [
            AssistantTurn(text=None, tool_calls=(call("get_bars", symbol="ABC"),)),
            AssistantTurn(text=""),
            AssistantTurn(text="Hold."),
        ]
    )
    session = Session(model="m")
    session.messages += [
        {"role": "user", "content": "old " * 200},
        {"role": "assistant", "content": "ok"},
    ]
    Engine(gw, registry(get_bars), max_history_chars=2500).run(session, "Buy ABC at 10?")
    retry = [m.get("content") for m in gw.calls[2]["messages"]]
    assert "Buy ABC at 10?" in retry and any("xxxx" in str(c) for c in retry)
    assert retry[-1] == EMPTY_NUDGE and "old old" not in "".join(str(c) for c in retry)


def test_an_empty_reply_twice_says_what_to_try():
    gw = ScriptedGateway([AssistantTurn(text=None), AssistantTurn(text="")])
    session = Session(model="ollama:qwen3.5")
    result = Engine(gw, registry()).run(session, "hi")
    assert "empty reply, twice" in result.text and "OLLAMA_CONTEXT_LENGTH" in result.text
    assert session.messages[-1] == {"role": "assistant", "content": result.text}
    hosted = Engine(ScriptedGateway([AssistantTurn(text=None)] * 2), registry())
    assert "OLLAMA" not in hosted.run(Session(model="anthropic:x"), "hi").text


def test_an_empty_reply_on_the_last_step_is_not_retried():
    gw = ScriptedGateway([AssistantTurn(text=None)])
    result = Engine(gw, registry(), max_steps=1).run(Session(model="m"), "hi")
    assert "empty reply" in result.text and len(gw.calls) == 1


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


def test_long_history_drops_the_oldest_whole_exchanges():
    from opentrader.runtime.engine import trim_history

    args = dict(account_equity=10000, risk_percent=1, entry=100, stop=95)
    turns = []
    for n in range(4):
        turns += [AssistantTurn(None, (call("position_size", **args),)), AssistantTurn(f"a{n}")]
    gw = ScriptedGateway(turns)
    events = []
    engine = Engine(gw, registry(), max_history_chars=600, on_event=lambda k, d: events.append(k))
    session = Session(model="m", system_prompt="sys")
    for n in range(4):
        engine.run(session, f"question {n} " + "x" * 100)
    assert "trimmed" in events
    sent = gw.calls[-1]["messages"]
    assert sent[0] == {"role": "system", "content": "sys"} and sent[1]["role"] == "user"
    assert sent[1]["content"].startswith("question 3")
    # every tool result still follows the call that asked for it
    ids = {c["id"] for m in sent for c in m.get("tool_calls") or ()}
    assert all(m["tool_call_id"] in ids for m in sent if m["role"] == "tool")
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "x" * 50}]
    assert trim_history(messages, 10) == 0 and len(messages) == 2  # the latest ask stays
    assert trim_history(messages, 0) == 0


def test_token_budget_stops_the_chat():
    from opentrader.models import Usage

    used = Usage(input_tokens=600, output_tokens=50)
    gw = ScriptedGateway([AssistantTurn("one", usage=used), AssistantTurn("two", usage=used)])
    engine = Engine(gw, registry(), token_budget=1000)
    session = Session(model="m")
    assert engine.run(session, "a").stop_reason == "answered"
    assert engine.run(session, "b").stop_reason == "answered"
    assert session.tokens_used == 1300
    before = list(session.messages)
    result = engine.run(session, "c")
    assert result.stop_reason == "token_budget" and "1,300 tokens" in result.text
    assert session.messages == before and len(gw.calls) == 2
    assert Engine(gw, registry(), token_budget=0).over_budget(session) is False


def test_token_budget_can_stop_between_tool_steps():
    from opentrader.models import Usage

    args = dict(account_equity=10000, risk_percent=1, entry=100, stop=95)
    big = Usage(input_tokens=5000, output_tokens=0)
    gw = ScriptedGateway([AssistantTurn(None, (call("position_size", **args),), usage=big)])
    session = Session(model="m")
    result = Engine(gw, registry(), token_budget=1000).run(session, "size it")
    assert result.stop_reason == "token_budget" and len(result.tool_runs) == 1
    assert session.messages[-1]["role"] == "assistant"
