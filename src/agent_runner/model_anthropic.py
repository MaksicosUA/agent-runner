"""Model adapter for the Anthropic Messages API, through the official `anthropic` SDK.

Rules that are not obvious:

- The assistant content of every turn is returned in `ModelTurn.replay` and must come back unchanged in
  the assistant `ChatMessage`: thinking blocks are bound to the conversation and the API rejects edited
  history.
- `output_config.format` is never sent. agent-output.schema.json uses `facts` with free keys and string
  length limits, which structured outputs reject; the schema stays in the prompt and the runner's
  AnswerChecker validates the answer, as for `json_object` servers.
- Server-side refusal fallback is on (`fallbacks="default"`): on a policy decline the API reruns the
  request on its default substitute model; `served_model` names who answered. Top-level prompt caching
  is on, because every turn of the agent loop resends the whole history.
- Credentials and the endpoint are explicit: the key from the profile's variable, the fixed public base
  URL, so ANTHROPIC_BASE_URL, ANTHROPIC_AUTH_TOKEN and SDK profiles cannot redirect the key or replace
  it. Proxy variables are ignored and redirects are not followed.
- The SDK retries 408, 409, 429, 5xx and connection failures twice, honouring retry-after.
"""

from collections.abc import Mapping, Sequence
from typing import Any

import anthropic
import httpx2

from .domain import ChatMessage, ModelProfile, ModelTurn, ToolCall, ToolSpec
from .errors import ModelError, server_error_fields

API_BASE_URL = "https://api.anthropic.com"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_RETRIES = 2
DEFAULT_READ_TIMEOUT = 600.0

_STOP_REASONS = {
    "end_turn": "end_turn",
    "stop_sequence": "end_turn",
    "tool_use": "tool_use",
    "max_tokens": "max_tokens",
    "refusal": "refusal",
}


class AnthropicClient:
    """ModelClient for one `anthropic` profile. Use as an async context manager or call aclose()."""

    def __init__(
        self,
        profile: ModelProfile,
        *,
        api_key: str,
        transport: httpx2.AsyncBaseTransport | None = None,
        read_timeout: float = DEFAULT_READ_TIMEOUT,
    ) -> None:
        if profile.provider != "anthropic":
            raise ValueError("profile is not an anthropic profile")
        if not api_key:
            raise ValueError("an anthropic profile needs an API key")
        self.profile = profile
        timeout = httpx2.Timeout(connect=10.0, read=read_timeout, write=30.0, pool=10.0)
        http_options: dict[str, Any] = {"timeout": timeout, "follow_redirects": False, "trust_env": False}
        if transport is not None:
            http_options["transport"] = transport
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key,
            base_url=API_BASE_URL,
            max_retries=MAX_RETRIES,
            timeout=timeout,
            http_client=anthropic.DefaultAsyncHttpxClient(**http_options),
        )

    async def __aenter__(self) -> "AnthropicClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.close()

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolSpec],
        output_schema: Mapping[str, Any] | None,
        max_output_tokens: int,
    ) -> ModelTurn:
        system, conversation = _conversation(messages)
        request: dict[str, Any] = {
            "model": self.profile.model,
            "max_tokens": max_output_tokens,
            "messages": conversation,
            "cache_control": {"type": "ephemeral"},
            "fallbacks": "default",
            "betas": [FALLBACK_BETA],
        }
        if system:
            request["system"] = system
        if tools:
            request["tools"] = [
                {"name": tool.name, "description": tool.description, "input_schema": dict(tool.input_schema)}
                for tool in tools
            ]
        try:
            response = await self._client.beta.messages.create(**request)
        except anthropic.APITimeoutError:
            raise ModelError(self._say("timed out"), code="model_timeout") from None
        except anthropic.APIConnectionError:
            raise ModelError(self._say("is unreachable"), code="model_unreachable") from None
        except anthropic.APIStatusError as error:
            server_type, server_message = server_error_fields(error.body)
            raise ModelError(self._say(f"returned HTTP {error.status_code}"), code="model_http_error",
                             server_type=server_type, server_message=server_message) from None
        except anthropic.APIError:
            raise ModelError(self._say("returned an unusable response"), code="model_bad_response") from None
        try:
            return self._parse(response)
        except (AttributeError, TypeError):
            raise ModelError(self._say("returned an unusable response"), code="model_bad_response") from None

    def _parse(self, response: Any) -> ModelTurn:
        texts: list[str] = []
        calls: list[ToolCall] = []
        for block in response.content:
            kind = getattr(block, "type", None)
            if kind == "text":
                texts.append(block.text)
            elif kind == "tool_use":
                arguments = block.input
                invalid = not isinstance(arguments, dict)
                calls.append(
                    ToolCall(id=block.id, name=block.name, arguments={} if invalid else arguments, invalid_arguments=invalid)
                )
        text = "".join(texts)

        stop_reason = _STOP_REASONS.get(response.stop_reason or "", "other")
        if calls and stop_reason != "max_tokens":
            stop_reason = "tool_use"

        usage = response.usage
        tokens_in = (
            (usage.input_tokens or 0)
            + (usage.cache_creation_input_tokens or 0)
            + (usage.cache_read_input_tokens or 0)
        )
        return ModelTurn(
            text=text if text.strip() else None,
            tool_calls=tuple(calls),
            tokens_in=tokens_in,
            tokens_out=usage.output_tokens or 0,
            stop_reason=stop_reason,
            replay=tuple(response.content),
            served_model=response.model or None,
        )

    def _say(self, what: str) -> str:
        return f"Anthropic API for model profile {self.profile.name} {what}"


def _conversation(messages: Sequence[ChatMessage]) -> tuple[str, list[dict[str, Any]]]:
    """Top-level system text and Messages API turns. Consecutive tool messages share one user turn."""
    system_parts: list[str] = []
    turns: list[dict[str, Any]] = []
    for message in messages:
        if message.role == "system":
            if turns:
                raise ValueError("system messages must come before the conversation")
            system_parts.append(message.content)
        elif message.role == "user":
            turns.append({"role": "user", "content": message.content})
        elif message.role == "assistant":
            turns.append({"role": "assistant", "content": _assistant_content(message)})
        else:
            if not message.tool_call_id:
                raise ValueError("a tool message needs tool_call_id")
            result: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": message.tool_call_id,
                "content": message.content,
            }
            if message.is_error:
                result["is_error"] = True
            if turns and turns[-1].get("tool_results"):
                turns[-1]["content"].append(result)
            else:
                turns.append({"role": "user", "content": [result], "tool_results": True})
    for turn in turns:
        turn.pop("tool_results", None)
    return "\n\n".join(system_parts), turns


def _assistant_content(message: ChatMessage) -> list[Any]:
    if message.replay:
        return list(message.replay)
    content: list[Any] = []
    if message.content:
        content.append({"type": "text", "text": message.content})
    for call in message.tool_calls:
        content.append({"type": "tool_use", "id": call.id, "name": call.name, "input": dict(call.arguments)})
    if not content:
        raise ValueError("an assistant message needs text, tool calls or replay content")
    return content
