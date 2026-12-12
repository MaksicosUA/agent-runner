import json
import unittest
from unittest import mock

import httpx2

from agent_runner import model_openai
from agent_runner.domain import ChatMessage, ModelProfile, ToolCall, ToolSpec
from agent_runner.errors import ModelError, server_error_fields, SERVER_MESSAGE_LEN
from agent_runner.model_openai import OpenAICompatibleClient
from agent_runner.models import make_model_client, resolve_api_key

SCHEMA = {"type": "object", "required": ["items"], "properties": {"items": {"type": "array"}}}
TOOL = ToolSpec(name="web_search", description="Search the web", input_schema={"type": "object"})


def profile(**changes) -> ModelProfile:
    values = {
        "name": "local-qwen",
        "provider": "openai-compatible",
        "model": "synthetic-model",
        "base_url": "http://127.0.0.1:9/v1",
        "structured_output": "json_schema",
        "max_output_tokens": 4096,
    }
    values.update(changes)
    return ModelProfile(**values)


def reply(message: dict, *, finish: str = "stop", usage: dict | None = None) -> dict:
    payload = {"choices": [{"index": 0, "message": message, "finish_reason": finish}]}
    if usage is not None:
        payload["usage"] = usage
    return payload


class Server:
    """Scripted model server: each request takes the next response from the list."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests: list[httpx2.Request] = []
        self.sleeps: list[float] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, httpx2.Response):
            return response
        return httpx2.Response(200, json=response)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def client(self, prof: ModelProfile | None = None, **kwargs) -> OpenAICompatibleClient:
        return OpenAICompatibleClient(
            prof or profile(), transport=httpx2.MockTransport(self.handler), sleep=self.sleep, **kwargs
        )

    def body(self, index: int = 0) -> dict:
        return json.loads(self.requests[index].content)


async def complete(client: OpenAICompatibleClient, *, tools=(), schema=None, messages=None):
    async with client:
        return await client.complete(
            messages or [ChatMessage(role="user", content="hi")],
            tools=tools,
            output_schema=schema,
            max_output_tokens=512,
        )


class RequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_messages_tools_and_no_response_format_with_tools(self):
        server = Server(reply({"role": "assistant", "content": "ok"}))
        history = [
            ChatMessage(role="system", content="sys"),
            ChatMessage(role="user", content="find"),
            ChatMessage(
                role="assistant",
                content="",
                tool_calls=(ToolCall(id="c1", name="web_search", arguments={"query": "ЄС"}),),
            ),
            ChatMessage(role="tool", content="results", tool_call_id="c1"),
        ]
        await complete(server.client(), tools=[TOOL], schema=SCHEMA, messages=history)
        request = server.requests[0]
        self.assertEqual(str(request.url), "http://127.0.0.1:9/v1/chat/completions")
        self.assertNotIn("authorization", request.headers)
        body = server.body()
        self.assertEqual(body["model"], "synthetic-model")
        self.assertEqual(body["max_tokens"], 512)
        self.assertFalse(body["stream"])
        self.assertEqual(body["tool_choice"], "auto")
        self.assertEqual(
            body["tools"],
            [{"type": "function", "function": {"name": "web_search", "description": "Search the web",
                                                "parameters": {"type": "object"}}}],
        )
        self.assertNotIn("response_format", body)
        self.assertEqual(body["messages"][0], {"role": "system", "content": "sys"})
        call = body["messages"][2]["tool_calls"][0]
        self.assertEqual(call["id"], "c1")
        self.assertEqual(call["type"], "function")
        self.assertEqual(json.loads(call["function"]["arguments"]), {"query": "ЄС"})
        self.assertEqual(body["messages"][3], {"role": "tool", "tool_call_id": "c1", "content": "results"})

    async def test_json_schema_on_turn_without_tools(self):
        server = Server(reply({"role": "assistant", "content": "{}"}))
        await complete(server.client(profile(base_url="http://127.0.0.1:9/v1/")), schema=SCHEMA)
        self.assertEqual(str(server.requests[0].url), "http://127.0.0.1:9/v1/chat/completions")
        body = server.body()
        self.assertEqual(
            body["response_format"],
            {"type": "json_schema", "json_schema": {"name": "agent_output", "schema": SCHEMA}},
        )
        self.assertNotIn("tools", body)
        self.assertNotIn("tool_choice", body)

    async def test_json_object_and_no_structured_output(self):
        server = Server(reply({"role": "assistant", "content": "{}"}), reply({"role": "assistant", "content": "{}"}))
        await complete(server.client(profile(structured_output="json_object")), schema=SCHEMA)
        await complete(server.client(profile(structured_output=None)), schema=SCHEMA)
        self.assertEqual(server.body(0)["response_format"], {"type": "json_object"})
        self.assertNotIn("response_format", server.body(1))

    async def test_api_key_header(self):
        server = Server(reply({"role": "assistant", "content": "ok"}))
        await complete(server.client(api_key="sk-test"))
        self.assertEqual(server.requests[0].headers["authorization"], "Bearer sk-test")

    async def test_tool_message_without_id_is_a_programming_error(self):
        server = Server()
        with self.assertRaises(ValueError):
            await complete(server.client(), messages=[ChatMessage(role="tool", content="x")])
        self.assertEqual(server.requests, [])


class ResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_text_answer_with_usage(self):
        server = Server(reply({"role": "assistant", "content": "answer"}, usage={"prompt_tokens": 7, "completion_tokens": 3}))
        turn = await complete(server.client())
        self.assertEqual(turn.text, "answer")
        self.assertEqual(turn.tool_calls, ())
        self.assertEqual((turn.tokens_in, turn.tokens_out), (7, 3))
        self.assertEqual(turn.stop_reason, "end_turn")

    async def test_tool_calls_force_tool_use_stop_reason(self):
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "a", "type": "function", "function": {"name": "web_search", "arguments": '{"query": "x"}'}}],
        }
        turn = await complete(Server(reply(message, finish="stop")).client(), tools=[TOOL])
        self.assertIsNone(turn.text)
        self.assertEqual(turn.stop_reason, "tool_use")
        self.assertEqual(turn.tool_calls, (ToolCall(id="a", name="web_search", arguments={"query": "x"}),))

    async def test_truncated_tool_calls_keep_max_tokens(self):
        message = {"role": "assistant", "tool_calls": [{"id": "a", "function": {"name": "web_search", "arguments": '{"q'}}]}
        turn = await complete(Server(reply(message, finish="length")).client(), tools=[TOOL])
        self.assertEqual(turn.stop_reason, "max_tokens")
        self.assertTrue(turn.tool_calls[0].invalid_arguments)

    async def test_stop_reason_mapping(self):
        for finish, expected in (("length", "max_tokens"), ("content_filter", "refusal"), ("weird", "other"), (None, "other")):
            turn = await complete(Server(reply({"role": "assistant", "content": "x"}, finish=finish)).client())
            self.assertEqual(turn.stop_reason, expected, finish)

    async def test_invalid_arguments(self):
        cases = ["not json", "[1, 2]", '"text"', "x" * (model_openai.MAX_ARGUMENTS_CHARS + 1), 5]
        for raw in cases:
            message = {"role": "assistant", "tool_calls": [{"id": "a", "function": {"name": "web_search", "arguments": raw}}]}
            turn = await complete(Server(reply(message)).client(), tools=[TOOL])
            call = turn.tool_calls[0]
            self.assertTrue(call.invalid_arguments, repr(raw)[:20])
            self.assertEqual(call.arguments, {})

    async def test_object_and_empty_arguments_are_valid(self):
        message = {
            "role": "assistant",
            "tool_calls": [
                {"id": "a", "function": {"name": "web_search", "arguments": {"query": "x"}}},
                {"id": "b", "function": {"name": "web_search", "arguments": "  "}},
            ],
        }
        turn = await complete(Server(reply(message)).client(), tools=[TOOL])
        self.assertEqual([c.arguments for c in turn.tool_calls], [{"query": "x"}, {}])
        self.assertFalse(any(c.invalid_arguments for c in turn.tool_calls))

    async def test_missing_and_duplicate_ids_get_unique_ids(self):
        message = {
            "role": "assistant",
            "tool_calls": [
                {"function": {"name": "web_search", "arguments": "{}"}},
                {"id": "same", "function": {"name": "web_search", "arguments": "{}"}},
                {"id": "same", "function": {"name": "web_search", "arguments": "{}"}},
            ],
        }
        turn = await complete(Server(reply(message)).client(), tools=[TOOL])
        ids = [c.id for c in turn.tool_calls]
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual(ids[1], "same")
        self.assertTrue(ids[0].startswith("call_"))

    async def test_think_block(self):
        cases = {
            "<think>plan</think>\n{\"items\": []}": '{"items": []}',
            "  <think>a\nb</think>answer": "answer",
            "<think>cut in the middle": None,
            "<think>only</think>  ": None,
            "text <think>kept</think>": "text <think>kept</think>",
        }
        for content, expected in cases.items():
            turn = await complete(Server(reply({"role": "assistant", "content": content})).client())
            self.assertEqual(turn.text, expected, content)

    async def test_content_parts(self):
        content = [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]
        turn = await complete(Server(reply({"role": "assistant", "content": content})).client())
        self.assertEqual(turn.text, "ab")

    async def test_token_estimate_without_usage(self):
        for usage in (None, {"prompt_tokens": True, "completion_tokens": -1}):
            turn = await complete(Server(reply({"role": "assistant", "content": "x" * 40}, usage=usage)).client())
            self.assertGreater(turn.tokens_in, 0)
            self.assertEqual(turn.tokens_out, 10)

    async def test_unusable_shapes(self):
        payloads = [
            [],
            {"choices": []},
            {"choices": ["x"]},
            {"choices": [{"message": "x"}]},
            reply({"role": "assistant", "content": 5}),
            reply({"role": "assistant", "content": [{"type": "image_url"}]}),
            reply({"role": "assistant", "tool_calls": "x"}),
            reply({"role": "assistant", "tool_calls": ["x"]}),
            reply({"role": "assistant", "tool_calls": [{"id": "a"}]}),
            reply({"role": "assistant", "tool_calls": [{"id": "a", "function": {"name": 5}}]}),
            reply({"role": "assistant", "tool_calls": [{"id": "a", "function": {"name": "n" * 129}}]}),
        ]
        for payload in payloads:
            with self.assertRaises(ModelError) as ctx:
                await complete(Server(payload).client())
            self.assertEqual(ctx.exception.code, "model_bad_response", payload)

    async def test_not_json_and_too_large(self):
        with self.assertRaises(ModelError) as ctx:
            await complete(Server(httpx2.Response(200, content=b"<html>")).client())
        self.assertEqual(ctx.exception.code, "model_bad_response")
        with mock.patch.object(model_openai, "MAX_RESPONSE_BYTES", 100):
            with self.assertRaises(ModelError) as ctx:
                await complete(Server(reply({"role": "assistant", "content": "x" * 200})).client())
        self.assertEqual(ctx.exception.code, "model_bad_response")


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_error_is_not_retried_and_hides_body_and_url(self):
        secret_profile = profile(base_url="http://user:secret@127.0.0.1:9/v1")
        server = Server(httpx2.Response(400, content=b"prompt echo: private"))
        with self.assertRaises(ModelError) as ctx:
            await complete(server.client(secret_profile))
        self.assertEqual(ctx.exception.code, "model_http_error")
        self.assertIn("400", str(ctx.exception))
        self.assertNotIn("private", str(ctx.exception))
        self.assertNotIn("secret", str(ctx.exception))
        self.assertIsNone(ctx.exception.server_type)
        self.assertIsNone(ctx.exception.server_message)
        self.assertEqual(len(server.requests), 1)

    async def test_redirect_is_not_followed(self):
        server = Server(httpx2.Response(307, headers={"location": "http://elsewhere.example/v1/chat/completions"}))
        with self.assertRaises(ModelError) as ctx:
            await complete(server.client(api_key="sk-test"))
        self.assertEqual(ctx.exception.code, "model_http_error")
        self.assertEqual(len(server.requests), 1)

    async def test_environment_and_redirects_are_not_trusted(self):
        # A mock transport hides proxy variables, so the client settings are checked directly.
        client = Server().client()
        self.assertFalse(client._client.trust_env)
        self.assertFalse(client._client.follow_redirects)
        await client.aclose()

    async def test_retry_after_then_success(self):
        server = Server(
            httpx2.Response(503, headers={"retry-after": "3"}),
            httpx2.Response(429, headers={"retry-after": "120"}),
            reply({"role": "assistant", "content": "ok"}),
        )
        turn = await complete(server.client())
        self.assertEqual(turn.text, "ok")
        self.assertEqual(server.sleeps, [3.0, model_openai.MAX_RETRY_DELAY])
        self.assertEqual(len(server.requests), 3)

    async def test_retries_are_limited(self):
        server = Server(*[httpx2.Response(503) for _ in range(3)])
        with self.assertRaises(ModelError) as ctx:
            await complete(server.client())
        self.assertEqual(ctx.exception.code, "model_http_error")
        self.assertEqual(len(server.requests), 1 + model_openai.MAX_RETRIES)
        self.assertEqual(server.sleeps, [2.0, 4.0])

    async def test_unreachable_after_retries(self):
        request = httpx2.Request("POST", "http://127.0.0.1:9/v1/chat/completions")
        server = Server(*[httpx2.ConnectError("refused", request=request) for _ in range(3)])
        with self.assertRaises(ModelError) as ctx:
            await complete(server.client())
        self.assertEqual(ctx.exception.code, "model_unreachable")
        self.assertEqual(len(server.requests), 3)

    async def test_timeout_is_not_retried(self):
        request = httpx2.Request("POST", "http://127.0.0.1:9/v1/chat/completions")
        server = Server(httpx2.ReadTimeout("slow", request=request))
        with self.assertRaises(ModelError) as ctx:
            await complete(server.client())
        self.assertEqual(ctx.exception.code, "model_timeout")
        self.assertEqual(len(server.requests), 1)

    async def test_error_body_is_read_with_a_limit(self):
        server = Server(httpx2.Response(400, json={"error": {"type": "server_error", "message": "x" * 10000}}))
        with self.assertRaises(ModelError) as ctx:
            await complete(server.client())
        self.assertIsNone(ctx.exception.server_type)
        self.assertIsNone(ctx.exception.server_message)
        self.assertNotIn("xxx", str(ctx.exception))

    async def test_500_is_retried_then_success(self):
        server = Server(
            httpx2.Response(500),
            reply({"role": "assistant", "content": "ok"}),
        )
        turn = await complete(server.client())
        self.assertEqual(turn.text, "ok")
        self.assertEqual(len(server.requests), 2)
        self.assertEqual(server.sleeps, [2.0])

    async def test_500_retries_are_limited_and_hide_the_body(self):
        server = Server(*[httpx2.Response(500, json={"error": {"code": 500, "type": "server_error", "message": "The model produced output that does not match the expected peg-native format"}}) for _ in range(3)])
        with self.assertRaises(ModelError) as ctx:
            await complete(server.client())
        self.assertEqual(ctx.exception.code, "model_http_error")
        self.assertIn("500", str(ctx.exception))
        self.assertNotIn("peg-native", str(ctx.exception))
        self.assertEqual(ctx.exception.server_type, "server_error")
        self.assertEqual(ctx.exception.server_message, "The model produced output that does not match the expected peg-native format")
        self.assertEqual(len(server.requests), 1 + model_openai.MAX_RETRIES)
        self.assertEqual(server.sleeps, [2.0, 4.0])


class ServerErrorFieldsTests(unittest.TestCase):
    def test_bytes_json(self):
        st, sm = server_error_fields(b'{"error": {"type": "server_error", "message": "ok"}}')
        self.assertEqual(st, "server_error")
        self.assertEqual(sm, "ok")

    def test_str_and_dict_input(self):
        st1, sm1 = server_error_fields('{"error": {"type": "server_error", "message": "ok"}}')
        st2, sm2 = server_error_fields({"error": {"type": "server_error", "message": "ok"}})
        self.assertEqual((st1, sm1), (st2, sm2))

    def test_invalid_type(self):
        st, sm = server_error_fields('{"error": {"type": "Server Error!", "message": "ok"}}')
        self.assertIsNone(st)
        self.assertEqual(sm, "ok")

    def test_message_cleaning(self):
        st, sm = server_error_fields({"error": {"type": "server_error", "message": "line1\nline2\x00\x1b[31m  end"}})
        self.assertEqual(sm, "line1 line2 [31m end")

    def test_message_truncation(self):
        _, sm = server_error_fields({"error": {"type": "server_error", "message": "a" * 1000}})
        self.assertEqual(len(sm), SERVER_MESSAGE_LEN)

    def test_none_and_invalid_inputs(self):
        for inp in [None, b"not json", b"[]", {"error": "text"}, {"error": {"type": 5, "message": 5}}]:
            st, sm = server_error_fields(inp)
            self.assertIsNone(st)
            self.assertIsNone(sm)


class FactoryTests(unittest.IsolatedAsyncioTestCase):
    def test_resolve_api_key(self):
        self.assertIsNone(resolve_api_key(profile()))
        keyed = profile(api_key_env="PKAMS_TEST_KEY")
        self.assertEqual(resolve_api_key(keyed, {"PKAMS_TEST_KEY": " sk-1 "}), "sk-1")
        with self.assertRaises(ModelError) as ctx:
            resolve_api_key(keyed, {"PKAMS_TEST_KEY": "  "})
        self.assertEqual(ctx.exception.code, "model_key_missing")
        self.assertIn("PKAMS_TEST_KEY", str(ctx.exception))

    async def test_make_model_client(self):
        server = Server(reply({"role": "assistant", "content": "ok"}))
        client = make_model_client(
            profile(api_key_env="PKAMS_TEST_KEY"),
            environ={"PKAMS_TEST_KEY": "sk-2"},
            transport=httpx2.MockTransport(server.handler),
        )
        turn = await complete(client)
        self.assertEqual(turn.text, "ok")
        self.assertEqual(server.requests[0].headers["authorization"], "Bearer sk-2")


if __name__ == "__main__":
    unittest.main()
