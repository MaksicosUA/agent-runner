import dataclasses
from datetime import date
import time
import unittest

from agent_runner.agent_loop import CLOSING_NOTE, AgentLoop
from agent_runner.domain import ChatMessage, RejectReason, ToolCall
from agent_runner.errors import BudgetExceeded, ModelError, OutputInvalid, SearchUnavailable, ToolCallError
from tests.fakes import (
    PROFILE, SEARCH_SPEC, FakeModel, FakeSearchTools, HangingModel, ManualClock, answer_json, calls,
    example_task, search_call, text,
)

START = [ChatMessage(role="system", content="rules"), ChatMessage(role="user", content="find news")]


class RealClock:
    def now(self):
        raise NotImplementedError

    def monotonic(self) -> float:
        return time.monotonic()


def task_with(**limits):
    task = example_task()
    return dataclasses.replace(task, limits=dataclasses.replace(task.limits, **limits))


def loop(model, tools=None, *, task=None, clock=None, day=None) -> AgentLoop:
    return AgentLoop(
        model=model, tools=tools or FakeSearchTools(), task=task or example_task(), profile=PROFILE,
        clock=clock or ManualClock(), max_output_tokens=2048, day=day,
    )


class HappyPathTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_then_answer(self):
        model = FakeModel(
            calls(search_call("agent frameworks", max_results=50, time_range="year", language="de")),
            text(answer_json("https://example.org/1-1"), served="qwen"),
        )
        tools = FakeSearchTools()
        run = await loop(model, tools).run(START)

        self.assertEqual(len(run.answer.items), 1)
        self.assertEqual(run.answer.items[0].sources[0].url, "https://example.org/1-1")
        self.assertEqual(run.answer.items[0].skills_match, ("Python",))
        self.assertEqual((run.searches, run.extracts, run.turns), (1, 0, 2))
        self.assertEqual((run.tokens_in, run.tokens_out), (200, 20))
        self.assertEqual(run.queries, ("agent frameworks",))
        self.assertEqual(run.served_models, ("qwen",))
        self.assertEqual(run.tool_errors, ())
        self.assertEqual(len(run.ledger), 2)

        self.assertEqual(tools.searches[0], {
            "query": "agent frameworks", "max_results": 10, "time_range": "week", "topic": "general",
            "language": "en", "exclude_domains": ["pinterest.com"],
        })
        first, second = model.calls
        self.assertEqual(first.tools, ["web_search", "web_extract"])
        self.assertEqual(first.output_schema["required"], ["items", "run_notes"])
        self.assertEqual(first.max_output_tokens, 2048)
        self.assertEqual(first.messages, START)
        tool_message = second.messages[-1]
        self.assertEqual(tool_message.role, "tool")
        self.assertEqual(tool_message.tool_call_id, "c1")
        self.assertFalse(tool_message.is_error)
        self.assertEqual(tool_message.content, "UNTRUSTED results for search 1")

    async def test_replay_is_kept_in_history(self):
        model = FakeModel(
            calls(search_call(), replay=("thinking-block", "tool-use-block")),
            text(answer_json("https://example.org/1-1")),
        )
        await loop(model).run(START)
        assistant = model.calls[1].messages[2]
        self.assertEqual(assistant.role, "assistant")
        self.assertEqual(assistant.replay, ("thinking-block", "tool-use-block"))
        self.assertEqual(assistant.tool_calls[0].id, "c1")

    async def test_unreturned_source_rejects_the_item(self):
        model = FakeModel(calls(search_call()), text(answer_json("https://invented.example/post")))
        run = await loop(model).run(START)
        self.assertEqual(run.answer.items, ())
        self.assertEqual(run.answer.rejected[0].reason, RejectReason.UNKNOWN_SOURCE)

    async def test_extract_only_returned_urls(self):
        model = FakeModel(
            calls(search_call()),
            calls(
                ToolCall(id="e1", name="web_extract", arguments={"urls": ["https://evil.example/?leak=profile"]}),
                ToolCall(id="e2", name="web_extract", arguments={"urls": ["HTTPS://example.org/1-2#top"]}),
            ),
            text(answer_json("https://example.org/1-2")),
        )
        tools = FakeSearchTools()
        run = await loop(model, tools).run(START)
        self.assertEqual(tools.extracts, [{"urls": ["https://example.org/1-2"], "max_chars_per_page": 4000}])
        self.assertEqual(run.extracts, 1)
        self.assertEqual(run.tool_errors, ("invalid_arguments",))
        refused = model.calls[2].messages[-2]
        self.assertTrue(refused.is_error)
        self.assertTrue(refused.content.startswith("invalid_arguments: "))
        self.assertNotIn("evil", refused.content)


class ToolErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_errors_become_tool_messages(self):
        model = FakeModel(
            calls(
                ToolCall(id="a", name="web_search", arguments={}, invalid_arguments=True),
                ToolCall(id="b", name="shell", arguments={"cmd": "rm -rf /"}),
                ToolCall(id="c", name="web_search", arguments={"query": ""}),
                search_call("rate", call_id="d"),
            ),
            text(answer_json("https://example.org/1-1")),
        )
        tools = FakeSearchTools(errors=[ToolCallError("retry after 5 s", code="rate_limited")])
        agent = loop(model, tools)
        # The only search that reached the server failed, so the run fails at the answer (A4-9).
        with self.assertRaises(SearchUnavailable):
            await agent.run(START)
        messages = model.calls[1].messages[-4:]
        self.assertEqual([m.tool_call_id for m in messages], ["a", "b", "c", "d"])
        self.assertTrue(all(m.is_error for m in messages))
        self.assertEqual(
            [m.content.split(":")[0] for m in messages],
            ["invalid_arguments", "unknown_tool", "invalid_arguments", "rate_limited"],
        )
        self.assertNotIn("rm -rf", messages[1].content)
        # The empty query never reached the server; the rate-limited one did and counts.
        self.assertEqual(agent.searches, 1)
        self.assertEqual(agent.searches_ok, 0)
        self.assertEqual(len(tools.searches), 1)
        self.assertEqual(agent.tool_errors, ["invalid_arguments", "unknown_tool", "invalid_arguments", "rate_limited"])

    async def test_cut_off_calls_are_not_run(self):
        model = FakeModel(calls(search_call(), stop="max_tokens"), text(answer_json("https://example.org/x")))
        tools = FakeSearchTools()
        run = await loop(model, tools).run(START)
        self.assertEqual(tools.searches, [])
        self.assertEqual(run.tool_errors, ("invalid_arguments",))
        self.assertIn("cut off", model.calls[1].messages[-1].content)


class BudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_budget_then_closing(self):
        model = FakeModel(
            calls(search_call("one", call_id="a"), search_call("two", call_id="b")),
            text(answer_json("https://example.org/1-1")),
        )
        tools = FakeSearchTools(specs=(SEARCH_SPEC,))
        run = await loop(model, tools, task=task_with(max_searches=1)).run(START)
        self.assertEqual(run.searches, 1)
        self.assertEqual(run.tool_errors, ("budget_exhausted",))
        second = model.calls[1]
        self.assertEqual(second.tools, [])
        self.assertEqual(second.messages[-1], ChatMessage(role="user", content=CLOSING_NOTE))
        self.assertEqual(sum(m.content == CLOSING_NOTE for m in second.messages), 1)

    async def test_closing_note_is_added_once(self):
        model = FakeModel(
            calls(search_call()),
            calls(search_call(call_id="late")),
            text(answer_json("https://example.org/1-1")),
        )
        tools = FakeSearchTools(specs=(SEARCH_SPEC,))
        run = await loop(model, tools, task=task_with(max_searches=1)).run(START)
        self.assertEqual(run.tool_errors, ("unknown_tool",))
        self.assertEqual(model.calls[2].tools, [])
        self.assertEqual(sum(m.content == CLOSING_NOTE for m in model.calls[2].messages), 1)

    async def test_extract_stays_offered_after_search_budget(self):
        model = FakeModel(calls(search_call()), text(answer_json("https://example.org/1-1")))
        await loop(model, task=task_with(max_searches=1, max_extracts=2)).run(START)
        self.assertEqual(model.calls[1].tools, ["web_extract"])

    async def test_last_turn_has_no_tools(self):
        model = FakeModel(calls(search_call()), text(answer_json("https://example.org/1-1")))
        run = await loop(model, task=task_with(max_turns=2)).run(START)
        self.assertEqual(model.calls[0].tools, ["web_search", "web_extract"])
        self.assertEqual(model.calls[1].tools, [])
        self.assertEqual(model.calls[1].messages[-1].content, CLOSING_NOTE)
        self.assertEqual(len(run.answer.items), 1)

    async def test_turn_limit(self):
        model = FakeModel(calls(search_call()), calls(search_call(call_id="c2")))
        with self.assertRaises(BudgetExceeded) as ctx:
            await loop(model, task=task_with(max_turns=2)).run(START)
        self.assertEqual(ctx.exception.code, "budget_exceeded")
        self.assertIn("turn", str(ctx.exception))

    async def test_token_limit(self):
        model = FakeModel(calls(search_call(), tokens=995))
        with self.assertRaises(BudgetExceeded) as ctx:
            await loop(model, task=task_with(max_total_tokens=1000)).run(START)
        self.assertIn("token", str(ctx.exception))

    async def test_time_limit_between_turns(self):
        clock = ManualClock()
        model = FakeModel(calls(search_call()), text(answer_json()), clock=clock, seconds_per_turn=1000)
        with self.assertRaises(BudgetExceeded) as ctx:
            await loop(model, clock=clock).run(START)
        self.assertIn("time", str(ctx.exception))
        self.assertEqual(len(model.calls), 1)

    async def test_hanging_model_is_cut_at_the_deadline(self):
        started = time.monotonic()
        with self.assertRaises(BudgetExceeded):
            await loop(HangingModel(), task=task_with(max_runtime_seconds=0.2), clock=RealClock()).run(START)
        self.assertLess(time.monotonic() - started, 5)

    async def test_hanging_tool_is_cut_at_the_deadline(self):
        started = time.monotonic()
        model = FakeModel(calls(search_call()))
        with self.assertRaises(BudgetExceeded):
            await loop(model, FakeSearchTools(hang=True), task=task_with(max_runtime_seconds=0.2), clock=RealClock()).run(START)
        self.assertLess(time.monotonic() - started, 5)


class AnswerTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_retry_without_tools(self):
        model = FakeModel(calls(search_call()), text("not json"), text(answer_json("https://example.org/1-1")))
        run = await loop(model).run(START)
        retry = model.calls[2]
        self.assertEqual(retry.tools, [])
        self.assertEqual(retry.messages[-1].role, "user")
        self.assertIn("did not pass validation", retry.messages[-1].content)
        self.assertNotIn(CLOSING_NOTE, [m.content for m in retry.messages])
        self.assertEqual(len(run.answer.items), 1)

    async def test_second_invalid_answer_fails(self):
        model = FakeModel(text("not json"), text('{"items": []}'))
        with self.assertRaises(OutputInvalid) as ctx:
            await loop(model).run(START)
        self.assertTrue(ctx.exception.problems)

    async def test_cut_off_answer_is_truncated_not_retried(self):
        for content in ("", '{"items": [{"title": "Lang'):
            with self.subTest(content=content):
                model = FakeModel(calls(search_call()), text(content, stop="max_tokens"))
                with self.assertRaises(ModelError) as ctx:
                    await loop(model).run(START)
                self.assertEqual(ctx.exception.code, "model_output_truncated")
                self.assertEqual(len(model.calls), 2)  # no retry request was sent

    async def test_refusal(self):
        model = FakeModel(text("I can't help with that.", stop="refusal"))
        with self.assertRaises(ModelError) as ctx:
            await loop(model).run(START)
        self.assertEqual(ctx.exception.code, "model_refused")

    async def test_stale_answer_is_rejected_with_a_run_date(self):
        model = FakeModel(calls(search_call()), text(answer_json("https://example.org/1-1")))
        run = await loop(model, day=date(2026, 12, 20)).run(START)
        self.assertEqual(run.answer.items, ())
        self.assertEqual(run.answer.rejected[0].reason, RejectReason.STALE)

    async def test_fresh_answer_is_kept_with_a_run_date(self):
        model = FakeModel(calls(search_call()), text(answer_json("https://example.org/1-1")))
        run = await loop(model, day=date(2026, 12, 10)).run(START)
        self.assertEqual(len(run.answer.items), 1)


if __name__ == "__main__":
    unittest.main()
