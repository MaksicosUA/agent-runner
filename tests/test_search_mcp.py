"""SeekRelayTools against a synthetic seekrelay-mcp running as a real STDIO subprocess."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

from agent_runner.agent_loop import AgentLoop
from agent_runner.domain import ChatMessage
from agent_runner.errors import SearchServerError, ToolCallError
from agent_runner.search_mcp import SearchServer, SeekRelayTools, server_environment
from tests.fakes import PROFILE, FakeModel, ManualClock, answer_json, calls, example_task, search_call, text

FAKE_SERVER = Path(__file__).resolve().parent / "fixtures" / "fake_seekrelay_mcp.py"
ALL = {"web_search", "web_extract"}


def server(*args: str) -> SearchServer:
    return SearchServer(command=sys.executable, args=(str(FAKE_SERVER), *args))


class Session:
    """Starts the fake server with given variables and a call log in a temporary folder."""

    def __init__(self, test: unittest.TestCase, **env: str) -> None:
        folder = tempfile.TemporaryDirectory(prefix="agent-runner-mcp-")
        test.addCleanup(folder.cleanup)
        self.log = Path(folder.name) / "calls.jsonl"
        self.environ = {"SEEKRELAY_FAKE_LOG": str(self.log), **env}

    def connect(self, *args: str, allowed=ALL):
        return SeekRelayTools.connect(server(*args), allowed=allowed, environ=self.environ, errlog=sys.stderr)

    def calls(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []


class EnvironmentTests(unittest.TestCase):
    def test_only_seekrelay_settings_pass(self):
        env = server_environment(
            {"SEARXNG_BASE_URL": "http://127.0.0.1:8080", "TAVILY_API_KEY": "t", "SEEKRELAY_PROVIDERS": "searxng",
             "ANTHROPIC_API_KEY": "k", "OPENAI_API_KEY": "o", "PKAMS_TOKEN": "p", "SEEKRELAY_bad": "x"},
            {"SEEKRELAY_FAKE_LOG": "/tmp/x"},
        )
        self.assertEqual(env, {
            "SEARXNG_BASE_URL": "http://127.0.0.1:8080", "TAVILY_API_KEY": "t", "SEEKRELAY_PROVIDERS": "searxng",
            "SEEKRELAY_FAKE_LOG": "/tmp/x",
        })


class ToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_and_extract(self):
        session = Session(self, SEEKRELAY_FAKE_SECRET="s1", ANTHROPIC_API_KEY="model-key")
        async with session.connect() as tools:
            self.assertEqual([spec.name for spec in tools.tool_specs()], ["web_search", "web_extract"])
            self.assertEqual(tools.tool_specs()[0].input_schema["required"], ["query"])
            result = await tools.web_search({"query": "LangGraph release", "max_results": 2})
            extract = await tools.web_extract({"urls": [result.hits[0].url, "https://example.org/fail"]})

        self.assertEqual(len(result.hits), 2)  # the malformed entries are dropped
        hit = result.hits[0]
        self.assertEqual(hit.url, "https://Example.org/langgraph-release/1?utm_source=x")
        self.assertEqual(hit.canonical_url, "https://example.org/langgraph-release/1")
        self.assertEqual(hit.published_at, "2026-12-01")
        self.assertEqual(result.provider, "searxng")
        self.assertEqual(result.executed_query["text"], "LangGraph release")
        self.assertIn("UNTRUSTED SEARCH RESULTS", result.llm_text)
        self.assertIn("secret=s1", result.llm_text)
        self.assertNotIn("leaked-model-key", result.llm_text)
        self.assertEqual([page.url for page in extract.pages], [hit.url])
        self.assertEqual(extract.failed_urls, ("https://example.org/fail",))
        self.assertEqual(extract.provider, "tavily")
        self.assertEqual([call["name"] for call in session.calls()], ["web_search", "web_extract"])

    async def test_tools_are_filtered(self):
        session = Session(self)
        async with session.connect(allowed={"web_search"}) as tools:
            self.assertEqual([spec.name for spec in tools.tool_specs()], ["web_search"])
            with self.assertRaises(ToolCallError) as ctx:
                await tools.web_extract({"urls": ["https://example.org/a"]})
            self.assertEqual(ctx.exception.code, "not_configured")
        async with session.connect("--no-extract") as tools:
            self.assertEqual([spec.name for spec in tools.tool_specs()], ["web_search"])
        self.assertEqual(session.calls(), [])

    async def test_tool_errors_keep_the_session(self):
        session = Session(self, SEEKRELAY_FAKE_SCENARIO="error:rate_limited")
        async with session.connect() as tools:
            for _ in range(2):
                with self.assertRaises(ToolCallError) as ctx:
                    await tools.web_search({"query": "q"})
                self.assertEqual(ctx.exception.code, "rate_limited")
                self.assertEqual(ctx.exception.message, "fixed message")

    async def test_unknown_error_code_and_missing_structure(self):
        session = Session(self, SEEKRELAY_FAKE_SCENARIO="error:weird")
        async with session.connect() as tools:
            with self.assertRaises(ToolCallError) as ctx:
                await tools.web_search({"query": "q"})
            self.assertEqual(ctx.exception.code, "invalid_arguments")
        session = Session(self, SEEKRELAY_FAKE_SCENARIO="bad_structured")
        async with session.connect() as tools:
            with self.assertRaises(ToolCallError) as ctx:
                await tools.web_search({"query": "q"})
            self.assertEqual(ctx.exception.code, "internal_error")

    async def test_dead_server_fails_the_run(self):
        session = Session(self, SEEKRELAY_FAKE_SCENARIO="die")
        with self.assertRaises(SearchServerError) as ctx:
            async with session.connect() as tools:
                await tools.web_search({"query": "q"})
        self.assertEqual(ctx.exception.code, "search_server_failed")

    async def test_start_failures(self):
        with self.assertRaises(SearchServerError):
            async with SeekRelayTools.connect(SearchServer(command="/nonexistent/seekrelay-mcp"), allowed=ALL):
                pass
        with self.assertRaises(SearchServerError) as ctx:
            async with Session(self, SEEKRELAY_FAKE_SCENARIO="no_search").connect():
                pass
        self.assertIn("web_search", str(ctx.exception))

    async def test_errors_in_the_body_are_not_relabelled(self):
        with self.assertRaises(KeyError):
            async with Session(self).connect():
                raise KeyError("from the caller")


class LoopOverMcpTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_with_the_server(self):
        session = Session(self)
        returned = "https://Example.org/agent-frameworks/1?utm_source=x"
        model = FakeModel(
            calls(search_call("agent frameworks", include_domains=["evil.example"], max_results=50)),
            text(answer_json("https://example.org/agent-frameworks/1?utm_source=x#top")),
        )
        async with session.connect() as tools:
            agent = AgentLoop(model=model, tools=tools, task=example_task(), profile=PROFILE,
                              clock=ManualClock(), max_output_tokens=1024)
            run = await agent.run([ChatMessage(role="user", content="go")])
        self.assertEqual(run.answer.items[0].sources[0].url, returned)
        self.assertEqual(run.answer.items[0].sources[0].canonical_url, "https://example.org/agent-frameworks/1")
        sent = session.calls()[0]["arguments"]
        self.assertEqual(sent["max_results"], 10)
        self.assertEqual(sent["exclude_domains"], ["pinterest.com"])
        self.assertEqual(sent["include_domains"], ["evil.example"])  # the task has no include list
        self.assertIn("UNTRUSTED SEARCH RESULTS", model.calls[1].messages[-1].content)


if __name__ == "__main__":
    unittest.main()
