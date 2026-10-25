"""Model access. The runtime talks to a `ModelGateway`, never to a provider SDK.

`AisuiteGateway` is the default: it routes `"provider:model"` strings through aisuite, so any
provider aisuite supports works here. The gateway makes one round-trip per call; the engine
owns the agent loop so governance can sit between a tool proposal and its execution.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str = ""
    parse_error: str | None = None


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True)
class AssistantTurn:
    text: str | None
    tool_calls: tuple[ToolCall, ...] = ()
    finish_reason: str | None = None
    usage: Usage | None = None
    raw: Any = field(default=None, repr=False, compare=False)


class UsageCapReached(Exception):
    """A metered gateway refused the call: a monthly model usage cap is reached. The message
    says which cap and when calls resume, in words for the user."""


class ModelGateway(Protocol):
    def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **settings: Any,
    ) -> AssistantTurn: ...


class AisuiteGateway:
    def __init__(self, provider_configs: dict[str, dict[str, Any]] | None = None) -> None:
        import aisuite

        self._client = aisuite.Client(provider_configs or {})

    def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **settings: Any,
    ) -> AssistantTurn:
        kwargs = dict(settings)
        if tools:
            kwargs["tools"] = tools
        response = self._client.chat.completions.create(model=model, messages=messages, **kwargs)
        return parse_openai_response(response)


def parse_openai_response(response: Any) -> AssistantTurn:
    """Normalize an OpenAI-shaped response (what aisuite returns for every provider)."""
    choice = response.choices[0]
    message = choice.message
    calls = tuple(_parse_tool_call(tc) for tc in (getattr(message, "tool_calls", None) or ()))
    usage_obj = getattr(response, "usage", None)
    usage = None
    if usage_obj is not None:
        usage = Usage(
            input_tokens=getattr(usage_obj, "prompt_tokens", 0) or 0,
            output_tokens=getattr(usage_obj, "completion_tokens", 0) or 0,
        )
    return AssistantTurn(
        text=getattr(message, "content", None),
        tool_calls=calls,
        finish_reason=getattr(choice, "finish_reason", None),
        usage=usage,
        raw=response,
    )


def _parse_tool_call(tc: Any) -> ToolCall:
    raw = tc.function.arguments or ""
    try:
        args = json.loads(raw) if raw else {}
        if not isinstance(args, dict):
            raise ValueError("arguments must be a JSON object")
        return ToolCall(tc.id, tc.function.name, args, raw)
    except ValueError as exc:
        return ToolCall(tc.id, tc.function.name, {}, raw, parse_error=str(exc))
