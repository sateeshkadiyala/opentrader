"""Tool registry: turns Python functions into tool schemas tagged with a risk tier.

Schemas come from aisuite (signature and docstring to JSON schema). The registry only
describes and executes tools; whether a call may run is decided by the engine's policy, and
the tier is set by whoever registers the tool, never by the model.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from aisuite.utils.tools import Tools


class Tier(StrEnum):
    READ = "read"  # quotes, positions, news
    ANALYZE = "analyze"  # indicators, sizing, backtests
    NOTIFY = "notify"  # messages to the user's own channels
    TRADE = "trade"  # anything that proposes or changes orders or risk settings


_TIER_ATTR = "__opentrader_tier__"


def tool(tier: Tier) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Mark a function as a tool of the given tier."""

    def mark(func: Callable[..., Any]) -> Callable[..., Any]:
        setattr(func, _TIER_ATTR, tier)
        return func

    return mark


@dataclass(frozen=True)
class ToolSpec:
    name: str
    tier: Tier
    schema: dict[str, Any]  # OpenAI function-tool format
    func: Callable[..., Any]


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, func: Callable[..., Any], tier: Tier | None = None) -> ToolSpec:
        name = getattr(func, "__name__", "")
        if not name:
            raise ValueError("a tool must have a __name__")
        resolved = tier or getattr(func, _TIER_ATTR, None)
        if resolved is None:
            raise ValueError(f"tool {name!r} has no tier; use @tool(Tier.X) or pass tier=")
        if name in self._tools:
            raise ValueError(f"tool {name!r} is already registered")
        spec = ToolSpec(name, Tier(resolved), Tools([func]).tools(format="openai")[0], func)
        self._tools[name] = spec
        return spec

    def register_all(self, funcs: list[Callable[..., Any]]) -> None:
        for func in funcs:
            self.register(func)

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return list(self._tools)

    def only(self, names: set[str] | frozenset[str]) -> ToolRegistry:
        """A copy holding only the named tools that are registered here."""
        out = ToolRegistry()
        out._tools = {n: spec for n, spec in self._tools.items() if n in names}
        return out

    def schemas(self) -> list[dict[str, Any]]:
        return [spec.schema for spec in self._tools.values()]
