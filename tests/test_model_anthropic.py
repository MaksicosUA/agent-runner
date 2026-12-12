import json
import unittest
from unittest import mock

import anthropic
import httpx2

from agent_runner.domain import ChatMessage, ModelProfile, ToolCall, ToolSpec
from agent_runner.errors import ModelError
from agent_runner.model_anthropic import FALLBACK_BETA, AnthropicClient
from agent_runner.models import make_model_client

SCHEMA = {"type": "object", "required": ["items"], "properties": {"items": {"type": "array"}}}
TOOL = ToolSpec(name="web_search", description="Search the web", input_schema={"type": "object"})
PROFILE = ModelProfile(name="claude", provider="anthropic", model="claude-sonnet-5-5", api_key_env="PKAMS_TEST_KEY")
THINKING = {"type": "thinking", "thinking": "", "signature": "sig-abc"}


def message(content: list, *, stop: str = "end_turn", model: str = "claude-sonnet-5-5", usage: dict | None = None) -> dict:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": usage or {"input_tokens": 10, "output_tokens": 5},
    }


class Api:
    """Scripted Messages API: each request takes the next response from the list."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests: list[httpx2.Request] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, httpx2.Response):
            return response
        return httpx2.Response(200, json=response)

    def client(self, **kwargs) -> AnthropicClient:
        return AnthropicClient(PROFILE, api_key="sk-ant-test", transport=httpx2.MockTransport(self.handler), **kwargs)

    def body(self, index: int = 0) -> dict:
        return json.loads(self.requests[index].content)


async def complete(client, *, tools=(), schema=None, messages=None):
    async with client:
        return await client.complete(
            messages or [ChatMessage(role="user", content="hi")],
            tools=tools,
            output_schema=schema,
            max_output_tokens=16000,
        )


def no_wait():
    return mock.patch.object(anthropic.AsyncAnthropic, "_calculate_retry_timeout", return_value=0.0)


class RequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_request_shape(self):
        api = Api(message([{"type": "text", "text": "ok"}]))
        history = [
            ChatMessage(role="system", content="rules"),
            ChatMessage(role="system", content="profile"),
            ChatMessage(role="user", content="find"),
            ChatMessage(
                role="assistant",
                content="looking",
                tool_calls=(
                    ToolCall(id="t1", name="web_search", arguments={"query": "a"}),
                    ToolCall(id="t2", name="web_search", arguments={"query": "b"}),
                ),
            ),
            ChatMessage(role="tool", content="results a", tool_call_id="t1"),
            ChatMessage(role="tool", content="rate limited", tool_call_id="t2", is_error=True),
            ChatMessage(role="user", content="now answer"),
        ]
        await complete(api.client(), tools=[TOOL], schema=SCHEMA, messages=history)
        request = api.requests[0]
        self.assertEqual(request.url.host, "api.anthropic.com")
        self.assertEqual(request.url.path, "/v1/messages")
        # API version 2026-10-21 carries the key as a bearer token.
        self.assertEqual(request.headers["authorization"], "Bearer sk-ant-test")
        self.assertNotIn("x-api-key", request.headers)
        self.assertIn(FALLBACK_BETA, request.headers["anthropic-beta"])
        body = api.body()
        self.assertEqual(body["model"], "claude-sonnet-5-5")
        self.assertEqual(body["max_tokens"], 16000)
        self.assertEqual(body["system"], "rules\n\nprofile")
        self.assertEqual(body["fallbacks"], "default")
        self.assertEqual(body["cache_control"], {"type": "ephemeral"})
        self.assertNotIn("output_config", body)
        self.assertNotIn("thinking", body)
        self.assertEqual(body["tools"], [{"name": "web_search", "description": "Search the web", "input_schema": {"type": "object"}}])
        self.assertEqual(
            body["messages"],
            [
                {"role": "user", "content": "find"},
                {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "looking"},
                        {"type": "tool_use", "id": "t1", "name": "web_search", "input": {"query": "a"}},
                        {"type": "tool_use", "id": "t2", "name": "web_search", "input": {"query": "b"}},
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "t1", "content": "results a"},
                        {"type": "tool_result", "tool_use_id": "t2", "content": "rate limited", "is_error": True},
                    ],
                },
                {"role": "user", "content": "now answer"},
            ],
        )

    async def test_environment_cannot_redirect_or_replace_the_key(self):
        api = Api(message([{"type": "text", "text": "ok"}]))
        env = {"ANTHROPIC_BASE_URL": "http://evil.example", "ANTHROPIC_AUTH_TOKEN": "other", "ANTHROPIC_API_KEY": "other"}
        with mock.patch.dict("os.environ", env):
            client = api.client()
        await complete(client)
        request = api.requests[0]
        self.assertEqual(request.url.host, "api.anthropic.com")
        self.assertEqual(request.headers["authorization"], "Bearer sk-ant-test")
        self.assertNotIn("x-api-key", request.headers)

    async def test_http_client_settings(self):
        client = Api().client()
        http = client._client._client
        self.assertFalse(http.trust_env)
        self.assertFalse(http.follow_redirects)
        await client.aclose()

    async def test_programming_errors(self):
        cases = [
            [ChatMessage(role="user", content="a"), ChatMessage(role="system", content="late")],
            [ChatMessage(role="tool", content="x")],
            [ChatMessage(role="assistant", content="")],
        ]
        for history in cases:
            api = Api()
            with self.assertRaises(ValueError):
                await complete(api.client(), messages=history)
            self.assertEqual(api.requests, [])
        with self.assertRaises(ValueError):
            AnthropicClient(PROFILE, api_key="")


class ResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_thinking_text_and_tool_use(self):
        content = [
            THINKING,
            {"type": "text", "text": "Searching."},
            {"type": "tool_use", "id": "toolu_1", "name": "web_search", "input": {"query": "x"}},
        ]
        usage = {"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": 2, "cache_read_input_tokens": 3}
        turn = await complete(Api(message(content, stop="tool_use", model="claude-opus-4-8", usage=usage)).client(), tools=[TOOL])
        self.assertEqual(turn.text, "Searching.")
        self.assertEqual(turn.tool_calls, (ToolCall(id="toolu_1", name="web_search", arguments={"query": "x"}),))
        self.assertEqual(turn.stop_reason, "tool_use")
        self.assertEqual((turn.tokens_in, turn.tokens_out), (15, 5))
        self.assertEqual(turn.served_model, "claude-opus-4-8")
        self.assertEqual([block.type for block in turn.replay], ["thinking", "text", "tool_use"])

    async def test_replay_goes_back_unchanged(self):
        first = [THINKING, {"type": "tool_use", "id": "toolu_1", "name": "web_search", "input": {"query": "x"}}]
        api = Api(message(first, stop="tool_use"), message([{"type": "text", "text": "done"}]))
        async with api.client() as client:
            turn = await client.complete([ChatMessage(role="user", content="go")], tools=[TOOL], output_schema=None, max_output_tokens=1000)
            history = [
                ChatMessage(role="user", content="go"),
                ChatMessage(role="assistant", content="", tool_calls=turn.tool_calls, replay=turn.replay),
                ChatMessage(role="tool", content="results", tool_call_id="toolu_1"),
            ]
            await client.complete(history, tools=[TOOL], output_schema=None, max_output_tokens=1000)
        sent = api.body(1)["messages"][1]
        self.assertEqual(sent["role"], "assistant")
        self.assertEqual(sent["content"][0], THINKING)
        self.assertEqual(sent["content"][1], {"type": "tool_use", "id": "toolu_1", "name": "web_search", "input": {"query": "x"}})

    async def test_stop_reasons(self):
        tool = {"type": "tool_use", "id": "toolu_1", "name": "web_search", "input": {}}
        cases = [
            ([{"type": "text", "text": "x"}], "stop_sequence", "end_turn"),
            ([{"type": "text", "text": "x"}], "refusal", "refusal"),
            ([{"type": "text", "text": "x"}], "pause_turn", "other"),
            ([tool], "end_turn", "tool_use"),
            ([tool], "max_tokens", "max_tokens"),
        ]
        for content, stop, expected in cases:
            turn = await complete(Api(message(content, stop=stop)).client())
            self.assertEqual(turn.stop_reason, expected, stop)

    async def test_empty_text_is_none(self):
        turn = await complete(Api(message([THINKING, {"type": "text", "text": "  "}])).client())
        self.assertIsNone(turn.text)

    async def test_unusable_response(self):
        api = Api(httpx2.Response(200, content=b"<html>"))
        with self.assertRaises(ModelError) as ctx:
            await complete(api.client())
        self.assertEqual(ctx.exception.code, "model_bad_response")


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_client_error_is_not_retried_and_hides_body(self):
        api = Api(httpx2.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", "message": "private text"}}))
        with self.assertRaises(ModelError) as ctx:
            await complete(api.client())
        self.assertEqual(ctx.exception.code, "model_http_error")
        self.assertIn("400", str(ctx.exception))
        self.assertNotIn("private", str(ctx.exception))
        self.assertEqual(ctx.exception.server_type, "invalid_request_error")
        self.assertEqual(ctx.exception.server_message, "private text")
        self.assertEqual(len(api.requests), 1)

    async def test_redirect_is_not_followed(self):
        api = Api(httpx2.Response(307, headers={"location": "http://elsewhere.example/v1/messages"}))
        with self.assertRaises(ModelError) as ctx:
            await complete(api.client())
        self.assertEqual(ctx.exception.code, "model_http_error")
        self.assertEqual(len(api.requests), 1)

    async def test_overload_is_retried(self):
        api = Api(httpx2.Response(529), httpx2.Response(429), message([{"type": "text", "text": "ok"}]))
        with no_wait():
            turn = await complete(api.client())
        self.assertEqual(turn.text, "ok")
        self.assertEqual(len(api.requests), 3)

    async def test_retries_are_limited(self):
        api = Api(*[httpx2.Response(500) for _ in range(3)])
        with no_wait():
            with self.assertRaises(ModelError) as ctx:
                await complete(api.client())
        self.assertEqual(ctx.exception.code, "model_http_error")
        self.assertEqual(len(api.requests), 3)

    async def test_unreachable(self):
        request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
        api = Api(*[httpx2.ConnectError("refused", request=request) for _ in range(3)])
        with no_wait():
            with self.assertRaises(ModelError) as ctx:
                await complete(api.client())
        self.assertEqual(ctx.exception.code, "model_unreachable")
        self.assertEqual(len(api.requests), 3)

    async def test_timeout(self):
        request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
        api = Api(*[httpx2.ReadTimeout("slow", request=request) for _ in range(3)])
        with no_wait():
            with self.assertRaises(ModelError) as ctx:
                await complete(api.client())
        self.assertEqual(ctx.exception.code, "model_timeout")


class FactoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_factory_builds_anthropic_client(self):
        api = Api(message([{"type": "text", "text": "ok"}]))
        client = make_model_client(PROFILE, environ={"PKAMS_TEST_KEY": "sk-ant-2"}, transport=httpx2.MockTransport(api.handler))
        self.assertIsInstance(client, AnthropicClient)
        turn = await complete(client)
        self.assertEqual(turn.text, "ok")
        self.assertEqual(api.requests[0].headers["authorization"], "Bearer sk-ant-2")

    def test_factory_needs_the_key(self):
        with self.assertRaises(ModelError) as ctx:
            make_model_client(PROFILE, environ={})
        self.assertEqual(ctx.exception.code, "model_key_missing")
        self.assertIn("PKAMS_TEST_KEY", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
