"""Runs the engine through the real aisuite Anthropic provider, faking only the HTTP call.

Guards the message and tool-schema translation, and aisuite 0.2.0's need for the mcp extra
to accept schema-dict tools.
"""

import anthropic
from anthropic.types import Message, TextBlock, ToolUseBlock, Usage

from opentrader.cli import build_registry
from opentrader.models import AisuiteGateway
from opentrader.runtime import Engine, Session

SIZE_ARGS = {"account_equity": 10000, "risk_percent": 1, "entry": 100, "stop": 95}


def reply(content, stop_reason):
    return Message(
        id="m",
        type="message",
        role="assistant",
        model="x",
        content=content,
        stop_reason=stop_reason,
        usage=Usage(input_tokens=10, output_tokens=5),
    )


def test_tool_round_trip_through_aisuite(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    replies = [
        reply(
            [ToolUseBlock(id="tu1", type="tool_use", name="position_size", input=SIZE_ARGS)],
            "tool_use",
        ),
        reply([TextBlock(type="text", text="Buy 20 shares.")], "end_turn"),
    ]
    sent = []

    def fake_create(self, **kwargs):
        sent.append(kwargs)
        return replies.pop(0)

    monkeypatch.setattr(anthropic.resources.Messages, "create", fake_create)
    session = Session("anthropic:test-model")
    result = Engine(AisuiteGateway(), build_registry()).run(session, "size it")

    assert result.text == "Buy 20 shares." and result.tool_runs[0].result["shares"] == 20
    assert [t["name"] for t in sent[0]["tools"]] == ["position_size", "risk_reward"]
    assert "opentrader" in str(sent[0]["system"])
    tool_result = sent[1]["messages"][-1]["content"][0]
    assert tool_result["type"] == "tool_result" and tool_result["tool_use_id"] == "tu1"
