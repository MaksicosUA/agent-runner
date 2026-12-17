"""A4-9: the pause between `web_search` calls and the run status `search_unavailable`.

Everything runs on the fakes: no network and no real waiting. The manual clock moves only when a fake
sleep or a fake slow tool moves it, so the expected waits are exact.
"""

import asyncio
import dataclasses
import shutil
import tempfile
import unittest
from pathlib import Path

from agent_runner.agent_loop import AgentLoop
from agent_runner.config import load_config, load_task
from agent_runner.domain import ToolCall
from agent_runner.errors import BudgetExceeded, ConfigError, SearchUnavailable, ToolCallError
from agent_runner.orchestrator import Orchestrator, RunRequest

from tests.fakes import (
    PROFILE, FakeModel, FakeSearchTools, FakeVault, ManualClock, answer_json, calls, example_task, fixed,
    search_call, text,
)
from tests.helpers import make_sandbox

EXAMPLE_TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks" / "tech-radar.yaml"
ANSWER = answer_json("https://example.org/1-1")
THREE_SEARCHES = calls(search_call("a", "c1"), search_call("b", "c2"), search_call("c", "c3"))


def loop(model, tools, *, interval=0, clock=None, sleep=None, runtime=900, max_searches=None):
    task = example_task()
    limits = dataclasses.replace(task.limits, max_runtime_seconds=runtime)
    if max_searches is not None:
        limits = dataclasses.replace(limits, max_searches=max_searches)
    task = dataclasses.replace(
        task,
        search=dataclasses.replace(task.search, min_interval_seconds=interval),
        limits=limits,
    )
    kwargs = {} if sleep is None else {"sleep": sleep}
    return AgentLoop(model=model, tools=tools, task=task, profile=PROFILE, clock=clock or ManualClock(),
                     max_output_tokens=2048, **kwargs)


class SlowSearchTools(FakeSearchTools):
    """A search that spends 3 s of the manual clock, as a real SearXNG call would."""

    def __init__(self, clock: ManualClock) -> None:
        super().__init__()
        self.clock = clock

    async def web_search(self, arguments):
        self.clock.now_s += 3
        return await super().web_search(arguments)


class PacingTests(unittest.TestCase):
    def setUp(self):
        self.clock = ManualClock()
        self.waits: list[float] = []

        async def sleep(seconds: float) -> None:
            self.waits.append(seconds)
            self.clock.now_s += seconds

        self.sleep = sleep

    def test_interval_waits_between_the_starts_of_searches(self):
        model = FakeModel(THREE_SEARCHES, text(ANSWER))
        run = asyncio.run(loop(model, FakeSearchTools(), interval=5, clock=self.clock, sleep=self.sleep).run([]))
        self.assertEqual(self.waits, [5, 5])
        self.assertEqual(run.searches, 3)
        self.assertEqual(run.searches_ok, 3)

    def test_the_wait_is_measured_between_the_starts(self):
        tools = SlowSearchTools(self.clock)
        model = FakeModel(THREE_SEARCHES, text(ANSWER))
        run = asyncio.run(loop(model, tools, interval=5, clock=self.clock, sleep=self.sleep).run([]))
        self.assertEqual(self.waits, [2, 2])

    def test_zero_interval_never_sleeps(self):
        model = FakeModel(THREE_SEARCHES, text(ANSWER))
        run = asyncio.run(loop(model, FakeSearchTools(), clock=self.clock, sleep=self.sleep).run([]))
        self.assertEqual(self.waits, [])
        self.assertEqual(self.clock.now_s, 1000.0)

    def test_the_default_sleep_is_not_used_at_all(self):
        model = FakeModel(THREE_SEARCHES, text(ANSWER))
        run = asyncio.run(loop(model, FakeSearchTools()).run([]))
        self.assertEqual(run.searches, 3)
        self.assertEqual(run.searches_ok, 3)

    def test_web_extract_is_not_paced(self):
        tools = FakeSearchTools()
        extract = ToolCall(id="c2", name="web_extract", arguments={"urls": ["https://example.org/1-1"]})
        model = FakeModel(calls(search_call("a", "c1"), extract, search_call("b", "c3")), text(ANSWER))
        run = asyncio.run(loop(model, tools, interval=5, clock=self.clock, sleep=self.sleep).run([]))
        self.assertEqual(self.waits, [5])
        self.assertEqual(len(tools.extracts), 1)

    def test_a_call_refused_by_the_runner_does_not_wait(self):
        model = FakeModel(calls(search_call("a", "c1"), search_call("b", "c2")), text(ANSWER))
        run = asyncio.run(loop(model, FakeSearchTools(), interval=5, clock=self.clock, sleep=self.sleep,
                               max_searches=1).run([]))
        self.assertEqual(self.waits, [])
        tool_messages = [message for message in model.calls[1].messages if message.role == "tool"]
        self.assertEqual(len(tool_messages), 2)
        self.assertTrue(tool_messages[1].content.startswith("budget_exhausted:"))

    def test_a_search_that_reached_the_tools_still_moves_the_start(self):
        tools = FakeSearchTools(errors=[ToolCallError("down", code="search_unavailable"), None])
        model = FakeModel(calls(search_call("a", "c1"), search_call("b", "c2")), text(ANSWER))
        run = asyncio.run(loop(model, tools, interval=5, clock=self.clock, sleep=self.sleep).run([]))
        self.assertEqual(self.waits, [5])
        self.assertEqual(run.searches, 2)
        self.assertEqual(run.searches_ok, 1)

    def test_a_wait_longer_than_the_time_left_fails_the_run(self):
        model = FakeModel(calls(search_call("a", "c1"), search_call("b", "c2")), text(ANSWER))
        with self.assertRaises(BudgetExceeded):
            asyncio.run(loop(model, FakeSearchTools(), interval=60, clock=self.clock, sleep=self.sleep,
                             runtime=30).run([]))
        self.assertEqual(self.waits, [])


class SearchUnavailableTests(unittest.TestCase):
    def test_every_search_failing_fails_the_run(self):
        tools = FakeSearchTools(errors=[ToolCallError("down", code="search_unavailable")] * 2)
        model = FakeModel(calls(search_call("a", "c1"), search_call("b", "c2")), text(ANSWER))
        with self.assertRaises(SearchUnavailable) as caught:
            asyncio.run(loop(model, tools).run([]))
        self.assertEqual(caught.exception.code, "search_unavailable")

    def test_one_failure_of_two_is_enough(self):
        tools = FakeSearchTools(errors=[ToolCallError("down", code="search_unavailable"), None])
        model = FakeModel(calls(search_call("a", "c1"), search_call("b", "c2")), text(ANSWER))
        run = asyncio.run(loop(model, tools).run([]))
        self.assertEqual(run.searches, 2)
        self.assertEqual(run.searches_ok, 1)

    def test_a_run_without_searches_is_not_affected(self):
        model = FakeModel(text(ANSWER))
        run = asyncio.run(loop(model, FakeSearchTools()).run([]))
        self.assertEqual(run.searches, 0)
        self.assertEqual(run.searches_ok, 0)

    def test_a_call_refused_by_the_runner_is_not_a_search(self):
        model = FakeModel(
            calls(ToolCall(id="c1", name="web_search", arguments={}, invalid_arguments=True)),
            text(ANSWER),
        )
        run = asyncio.run(loop(model, FakeSearchTools()).run([]))
        self.assertEqual(run.searches, 0)
        self.assertEqual(run.tool_errors, ("invalid_arguments",))


class OrchestratorStatusTests(unittest.TestCase):
    def test_a_run_without_a_single_search_fails(self):
        sandbox = make_sandbox(self)
        config = load_config(sandbox.paths)
        vault = FakeVault()
        clock = ManualClock()
        tools = FakeSearchTools(errors=[ToolCallError("down", code="search_unavailable")] * 2)
        model = FakeModel(
            calls(search_call("a", "c1"), search_call("b", "c2")),
            text(ANSWER),
        )
        orchestrator = Orchestrator(
            paths=sandbox.paths, config=config, vault=vault, tools_factory=fixed(tools),
            model_factory=fixed(model), clock=clock,
        )
        record = asyncio.run(orchestrator.execute(RunRequest(task="tech-radar", dry_run=False)))
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["error"], "search_unavailable")
        self.assertEqual(vault.created, [])
        self.assertEqual(record["detail"]["tool_errors"], ["search_unavailable", "search_unavailable"])
        self.assertEqual(len(record["detail"]["queries"]), 2)


class TaskFieldTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.source = EXAMPLE_TASK.read_text(encoding="utf-8")

    def write(self, line: str | None) -> Path:
        body = self.source if line is None else self.source.replace("search:\n", f"search:\n{line}\n", 1)
        path = self.folder / "tech-radar.yaml"
        path.write_text(body, encoding="utf-8")
        return path

    def test_the_field_is_read(self):
        self.assertEqual(load_task(self.write("  min_interval_seconds: 5")).search.min_interval_seconds, 5)

    def test_the_default_is_zero(self):
        self.assertEqual(load_task(self.write(None)).search.min_interval_seconds, 0)

    def test_out_of_range_and_wrong_types_are_rejected(self):
        for value in ("-1", "61", '"5"', "2.5", "true"):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError):
                    load_task(self.write(f"  min_interval_seconds: {value}"))
