"""Model adapter for OpenAI-compatible chat servers (llama.cpp, Ollama, vLLM, LM Studio).

The server is untrusted input: every field of the response is checked before it becomes a ModelTurn,
and errors never carry the response body, the prompt or the base URL (it may hold credentials).

Rules that are not obvious from the OpenAI API:

- `response_format` is sent only on turns without tools. With tools present the answer schema stays in
  the prompt, because a grammar-constrained answer can no longer call a tool on llama.cpp.
- A leading `<think>…</think>` block in the text is dropped (Qwen3 when the server does not split
  reasoning out). An unclosed block means the answer was cut inside reasoning: the text is empty.
- Tool-call arguments that are not a JSON object become `invalid_arguments=True`, so the loop can answer
  with a tool error instead of failing the run.
- Without `usage` in the response, tokens are estimated as characters / 4, so token budgets still bind.
- Proxy variables and .netrc are ignored (`trust_env=False`) and redirects are not followed, so the key
  never leaves for another host.
- HTTP 500 is retried like 429 and 502–504: llama.cpp returns it when the sampled output does not match
  the chat format, and a new sample usually passes.
"""

import asyncio
import json
import math
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

import httpx2

from .domain import ChatMessage, ModelProfile, ModelTurn, ToolCall, ToolSpec
from .errors import ModelError, server_error_fields

MAX_RESPONSE_BYTES = 8 << 20
MAX_ERROR_BYTES = 4096
MAX_ARGUMENTS_CHARS = 64 << 10
MAX_TOOL_NAME_CHARS = 128
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_RETRIES = 2
MAX_RETRY_DELAY = 10.0
DEFAULT_READ_TIMEOUT = 600.0

_THINK = re.compile(r"\A\s*<think>(?P<body>.*?)</think>\s*", re.DOTALL)
_STOP_REASONS = {
    "stop": "end_turn",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "length": "max_tokens",
    "content_filter": "refusal",
}

Sleep = Callable[[float], Awaitable[None]]


class OpenAICompatibleClient:
    """ModelClient for one `openai-compatible` profile. Use as an async context manager or call aclose()."""

    def __init__(
        self,
        profile: ModelProfile,
        *,
        api_key: str | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        read_timeout: float = DEFAULT_READ_TIMEOUT,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        if profile.provider != "openai-compatible" or not profile.base_url:
            raise ValueError("profile is not an openai-compatible profile with base_url")
        self.profile = profile
        self._url = profile.base_url.rstrip("/") + "/chat/completions"
        headers = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._client = httpx2.AsyncClient(
            headers=headers,
            timeout=httpx2.Timeout(connect=10.0, read=read_timeout, write=30.0, pool=10.0),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )
        self._sleep = sleep

    async def __aenter__(self) -> "OpenAICompatibleClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolSpec],
        output_schema: Mapping[str, Any] | None,
        max_output_tokens: int,
    ) -> ModelTurn:
        body = self._request_body(messages, tools, output_schema, max_output_tokens)
        payload = await self._post(body)
        return self._parse(payload, body)

    # --- request -----------------------------------------------------------------------------------

    def _request_body(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec],
        output_schema: Mapping[str, Any] | None,
        max_output_tokens: int,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.profile.model,
            "messages": [_message(message) for message in messages],
            "max_tokens": max_output_tokens,
            "stream": False,
        }
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": dict(tool.input_schema),
                    },
                }
                for tool in tools
            ]
            body["tool_choice"] = "auto"
        elif output_schema is not None:
            if self.profile.structured_output == "json_schema":
                body["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": "agent_output", "schema": dict(output_schema)},
                }
            elif self.profile.structured_output == "json_object":
                body["response_format"] = {"type": "json_object"}
        return body

    async def _post(self, body: dict[str, Any]) -> Any:
        attempt = 0
        while True:
            try:
                status, retry_after, raw = await self._send(body)
            except httpx2.TimeoutException:
                raise ModelError(self._say("timed out"), code="model_timeout") from None
            except httpx2.HTTPError:
                if attempt < MAX_RETRIES:
                    attempt += 1
                    await self._sleep(float(2**attempt))
                    continue
                raise ModelError(self._say("is unreachable"), code="model_unreachable") from None

            if status == 200:
                break
            if status in RETRY_STATUSES and attempt < MAX_RETRIES:
                attempt += 1
                await self._sleep(_retry_delay(retry_after, attempt))
                continue
            server_type, server_message = server_error_fields(raw)
            raise ModelError(self._say(f"returned HTTP {status}"), code="model_http_error",
                             server_type=server_type, server_message=server_message)

        try:
            return json.loads(raw)
        except (ValueError, RecursionError):
            raise ModelError(self._say("returned a response that is not JSON"), code="model_bad_response") from None

    async def _send(self, body: dict[str, Any]) -> tuple[int, str | None, bytes]:
        async with self._client.stream("POST", self._url, json=body) as response:
            if response.status_code != 200:
                raw: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    raw.append(chunk)
                    size += len(chunk)
                    if size >= MAX_ERROR_BYTES:
                        break
                return response.status_code, response.headers.get("retry-after"), b"".join(raw)[:MAX_ERROR_BYTES]
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES:
                    raise ModelError(self._say("returned a response that is too large"), code="model_bad_response")
                chunks.append(chunk)
            return 200, None, b"".join(chunks)

    # --- response ----------------------------------------------------------------------------------

    def _parse(self, payload: Any, body: dict[str, Any]) -> ModelTurn:
        bad = ModelError(self._say("returned a response without a usable message"), code="model_bad_response")
        if not isinstance(payload, dict):
            raise bad
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise bad
        choice = choices[0]
        message = choice.get("message")
        if not isinstance(message, dict):
            raise bad

        text = _text(message.get("content"))
        if text is _BAD:
            raise bad
        raw_calls = message.get("tool_calls")
        if raw_calls is None:
            raw_calls = []
        if not isinstance(raw_calls, list):
            raise bad
        calls = _tool_calls(raw_calls)
        if calls is None:
            raise bad

        finish = choice.get("finish_reason")
        stop_reason = _STOP_REASONS.get(finish, "other") if isinstance(finish, str) else "other"
        if calls and stop_reason != "max_tokens":
            stop_reason = "tool_use"

        tokens_in, tokens_out = _usage(payload.get("usage"))
        if tokens_in is None:
            tokens_in = _estimate(json.dumps(body["messages"], ensure_ascii=False))
        if tokens_out is None:
            produced = (text or "") + "".join(json.dumps(call.arguments, ensure_ascii=False) for call in calls)
            tokens_out = _estimate(produced)

        return ModelTurn(
            text=text if text else None,
            tool_calls=calls,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            stop_reason=stop_reason,
            served_model=payload["model"] if isinstance(payload.get("model"), str) and payload["model"] else None,
        )

    def _say(self, what: str) -> str:
        return f"model server of profile {self.profile.name} {what}"


_BAD = object()


def _message(message: ChatMessage) -> dict[str, Any]:
    if message.role == "tool":
        if not message.tool_call_id:
            raise ValueError("a tool message needs tool_call_id")
        return {"role": "tool", "tool_call_id": message.tool_call_id, "content": message.content}
    result: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.role == "assistant" and message.tool_calls:
        result["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": json.dumps(dict(call.arguments), ensure_ascii=False)},
            }
            for call in message.tool_calls
        ]
    return result


def _text(content: Any) -> Any:
    """Answer text without a leading think block; None for no text; _BAD for an unusable shape."""
    if content is None:
        return None
    if isinstance(content, list):
        parts = []
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str):
                return _BAD
            parts.append(part["text"])
        content = "".join(parts)
    if not isinstance(content, str):
        return _BAD
    match = _THINK.match(content)
    if match:
        content = content[match.end():]
    elif content.lstrip().startswith("<think>"):
        return None
    return content if content.strip() else None


def _tool_calls(raw_calls: list[Any]) -> tuple[ToolCall, ...] | None:
    calls: list[ToolCall] = []
    seen_ids: set[str] = set()
    for raw in raw_calls:
        if not isinstance(raw, dict):
            return None
        function = raw.get("function")
        if not isinstance(function, dict):
            return None
        name = function.get("name")
        if not isinstance(name, str) or not name or len(name) > MAX_TOOL_NAME_CHARS:
            return None
        call_id = raw.get("id")
        if not isinstance(call_id, str) or not call_id or len(call_id) > 128 or call_id in seen_ids:
            call_id = "call_" + uuid.uuid4().hex
        seen_ids.add(call_id)
        arguments, invalid = _arguments(function.get("arguments"))
        calls.append(ToolCall(id=call_id, name=name, arguments=arguments, invalid_arguments=invalid))
    return tuple(calls)


def _arguments(raw: Any) -> tuple[dict[str, Any], bool]:
    if isinstance(raw, dict):
        return raw, False
    if not isinstance(raw, str) or len(raw) > MAX_ARGUMENTS_CHARS:
        return {}, True
    if not raw.strip():
        return {}, False
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return {}, True
    if not isinstance(value, dict):
        return {}, True
    return value, False


def _usage(usage: Any) -> tuple[int | None, int | None]:
    if not isinstance(usage, dict):
        return None, None

    def count(key: str) -> int | None:
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        return None

    return count("prompt_tokens"), count("completion_tokens")


def _estimate(text: str) -> int:
    return max(1, math.ceil(len(text) / 4))


def _retry_delay(retry_after: str | None, attempt: int) -> float:
    if retry_after is not None:
        try:
            value = float(retry_after)
        except ValueError:
            value = math.nan
        if math.isfinite(value) and value >= 0:
            return min(value, MAX_RETRY_DELAY)
    return float(2**attempt)
