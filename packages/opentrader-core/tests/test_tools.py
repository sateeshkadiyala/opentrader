import pytest

from opentrader.tools import Tier, ToolRegistry, tool
from opentrader.tools.builtin import position_size, risk_reward


def test_registry_builds_schema_with_tier():
    reg = ToolRegistry()
    spec = reg.register(position_size)
    assert spec.tier is Tier.ANALYZE
    params = spec.schema["function"]["parameters"]
    assert set(params["properties"]) == {"account_equity", "risk_percent", "entry", "stop"}


def test_untiered_tool_is_rejected():
    def naked(x: int) -> int:
        """Doc."""
        return x

    with pytest.raises(ValueError, match="tier"):
        ToolRegistry().register(naked)


def test_duplicate_tool_is_rejected():
    reg = ToolRegistry()
    reg.register(risk_reward)
    with pytest.raises(ValueError, match="already"):
        reg.register(risk_reward)


def test_explicit_tier_overrides_marker():
    @tool(Tier.READ)
    def peek(symbol: str) -> str:
        """Peek.

        Args:
            symbol: Ticker.
        """
        return symbol

    assert ToolRegistry().register(peek, tier=Tier.TRADE).tier is Tier.TRADE


def test_position_size_long_and_short():
    long = position_size(10_000, 1, 100, 95)
    assert long == {
        "shares": 20,
        "risk_amount": 100.0,
        "risk_per_share": 5,
        "position_value": 2000,
        "side": "long",
    }
    assert position_size(10_000, 2, 50, 52)["side"] == "short"


def test_risk_reward():
    assert risk_reward(100, 95, 115) == {"ratio": 3.0, "side": "long"}
    with pytest.raises(ValueError):
        risk_reward(100, 95, 90)
