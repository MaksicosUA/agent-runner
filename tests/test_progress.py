"""A4-11: the live progress of a run — the current step and the timeline of finished steps.

Everything runs on the fakes: no network and no real waiting. The manual clock moves only when a fake sleep
or a fake slow tool moves it, so the expected times are exact.
"""

import asyncio
import dataclasses
import unittest

from agent_runner.agent_loop import AgentLoop
from agent_runner.config import load_config
from agent_runner.domain import ToolCall
from agent_runner.errors import ModelError, ToolCallError
from agent_runner.journal import RunJournal
from agent_runner.orchestrator import Orchestrator, RunRequest
from agent_runner.progress import MAX_TIMELINE, RunProgress

from tests.fakes import (
    PROFILE, FakeModel, FakeSearchTools, FakeVault, ManualClock, answer_json, calls, example_task, fixed,
    search_call, text,
)
from tests.helpers import make_sandbox

ANSWER = answer_json("https://example.org/1-1")
TWO_SEARCHES = calls(search_call("a", "c1"), search_call("b", "c2"))


def loop(model, tools, *, interval=0, clock=None, sleep=None, runtime=900, max_searches=None, progress=None):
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
                     max_output_tokens=2048, progress=progress, **kwargs)


def steps_of(timeline: list[dict], step: str) -> list[dict]:
    return [entry for entry in timeline if entry["step"] == step]


class RunProgressTests(unittest.TestCase):
    def setUp(self):
        self.clock = ManualClock()
        self.changes = 0
        self.progress = RunProgress(self.clock, on_change=self._change)

    def _change(self) -> None:
        self.changes += 1

    def test_begin_and_end_record_times_and_counts(self):
        self.progress.begin("context", notes=2)
        self.clock.now_s += 1.25
        self.progress.end(count=3)
        self.assertEqual(self.progress.timeline(), [
            {"step": "context", "start_s": 0.0, "duration_s": 1.2, "notes": 2, "count": 3},
        ])

    def test_the_error_key_is_only_there_when_it_is_given(self):
        self.progress.begin("model")
        self.progress.end(error="boom")
        self.assertEqual(self.progress.timeline()[0]["error"], "boom")
        self.progress.begin("model")
        self.progress.end()
        self.assertNotIn("error", self.progress.timeline()[1])

    def test_begin_while_a_step_is_open_ends_it_first(self):
        self.progress.begin("context")
        self.assertEqual(self.changes, 1)
        self.progress.begin("model", turn=1)
        timeline = self.progress.timeline()
        self.assertEqual([entry["step"] for entry in timeline], ["context"])
        self.assertNotIn("error", timeline[0])
        self.assertEqual(self.progress.current()["step"], "model")
        self.assertEqual(self.changes, 3)  # the implicit end and the begin call on_change once each

    def test_end_without_an_open_step_does_nothing(self):
        self.progress.end(count=1)
        self.assertEqual(self.progress.timeline(), [])
        self.assertEqual(self.changes, 0)

    def test_an_unknown_step_is_refused(self):
        with self.assertRaises(ValueError):
            self.progress.begin("sleep")

    def test_the_timeline_is_capped(self):
        for _ in range(MAX_TIMELINE):
            self.progress.begin("context")
            self.progress.end()
        self.assertFalse(self.progress.truncated)
        self.progress.begin("context")
        self.progress.end()
        self.assertTrue(self.progress.truncated)
        self.assertEqual(len(self.progress.timeline()), MAX_TIMELINE)

    def test_close_names_the_step_that_never_finished(self):
        self.progress.begin("model")
        self.progress.close("x")
        self.assertEqual(self.progress.timeline()[-1]["error"], "x")
        self.progress.close("y")
        self.assertEqual(len(self.progress.timeline()), 1)

    def test_current(self):
        self.assertIsNone(self.progress.current())
        self.progress.begin("search", turn=1)
        self.clock.now_s += 2.5
        self.assertEqual(self.progress.current(),
                         {"step": "search", "start_s": 0.0, "turn": 1, "now_s": 2.5})

    def test_timeline_is_a_copy(self):
        self.progress.begin("context")
        self.progress.end()
        timeline = self.progress.timeline()
        timeline[0]["step"] = "changed"
        timeline.append({"step": "fake"})
        self.assertEqual(self.progress.timeline(), [
            {"step": "context", "start_s": 0.0, "duration_s": 0.0},
        ])


class AgentLoopProgressTests(unittest.TestCase):
    def test_the_steps_of_a_run(self):
        clock = ManualClock()
        progress = RunProgress(clock)
        model = FakeModel(TWO_SEARCHES, text(ANSWER))
        run = asyncio.run(loop(model, FakeSearchTools(), clock=clock, progress=progress).run([]))
        timeline = progress.timeline()
        self.assertEqual([entry["step"] for entry in timeline],
                         ["model", "search", "search", "model", "review"])
        self.assertEqual([entry["turn"] for entry in timeline], [1, 1, 1, 2, 2])
        self.assertEqual(timeline[0]["tokens_in"], 100)
        self.assertEqual(timeline[0]["tokens_out"], 10)
        self.assertEqual(timeline[0]["tool_calls"], 2)
        self.assertEqual(timeline[3]["tool_calls"], 0)
        self.assertEqual(steps_of(timeline, "review")[0]["items"], 1)
        self.assertNotIn("error", steps_of(timeline, "review")[0])
        self.assertEqual(run.searches, 2)

    def test_a_paced_search_reports_the_wait(self):
        clock = ManualClock()
        progress = RunProgress(clock)

        async def sleep(seconds: float) -> None:
            clock.now_s += seconds

        model = FakeModel(TWO_SEARCHES, text(ANSWER))
        asyncio.run(loop(model, FakeSearchTools(), interval=5, clock=clock, sleep=sleep,
                         progress=progress).run([]))
        searches = steps_of(progress.timeline(), "search")
        self.assertEqual(len(searches), 2)
        self.assertNotIn("waited_s", searches[0])
        self.assertEqual(searches[1]["waited_s"], 5.0)

    def test_a_search_that_failed_is_a_step_with_its_error(self):
        progress = RunProgress(ManualClock())
        tools = FakeSearchTools(errors=[ToolCallError("slow down", code="rate_limited"), None])
        model = FakeModel(TWO_SEARCHES, text(ANSWER))
        asyncio.run(loop(model, tools, progress=progress).run([]))
        searches = steps_of(progress.timeline(), "search")
        self.assertEqual(searches[0]["error"], "rate_limited")
        self.assertNotIn("error", searches[1])

    def test_a_call_to_a_tool_that_is_not_offered(self):
        progress = RunProgress(ManualClock())
        model = FakeModel(
            calls(ToolCall(id="c9", name="web_fetch", arguments={"url": "https://example.org/1-1"})),
            text(ANSWER),
        )
        asyncio.run(loop(model, FakeSearchTools(), progress=progress).run([]))
        entry = steps_of(progress.timeline(), "tool")[0]
        self.assertEqual(entry["error"], "unknown_tool")

    def test_a_search_over_budget(self):
        progress = RunProgress(ManualClock())
        model = FakeModel(TWO_SEARCHES, text(ANSWER))
        asyncio.run(loop(model, FakeSearchTools(), max_searches=1, progress=progress).run([]))
        searches = steps_of(progress.timeline(), "search")
        self.assertEqual(len(searches), 2)
        self.assertNotIn("error", searches[0])
        self.assertEqual(searches[1]["error"], "budget_exhausted")

    def test_an_invalid_answer_is_a_review_step_with_an_error(self):
        progress = RunProgress(ManualClock())
        # The valid answer's source must come from a search of this run, or the item is rejected.
        model = FakeModel(calls(search_call("a", "c1")), text("not json"), text(ANSWER))
        asyncio.run(loop(model, FakeSearchTools(), progress=progress).run([]))
        reviews = steps_of(progress.timeline(), "review")
        self.assertEqual(len(reviews), 2)
        self.assertEqual(reviews[0]["error"], "invalid_answer")
        self.assertEqual(reviews[1]["items"], 1)

    def test_a_model_that_raises_leaves_its_step_open(self):
        progress = RunProgress(ManualClock())
        model = FakeModel(calls(search_call("a", "c1")), ModelError("the server failed", code="model_error"))
        with self.assertRaises(ModelError):
            asyncio.run(loop(model, FakeSearchTools(), progress=progress).run([]))
        current = progress.current()
        self.assertEqual(current["step"], "model")
        self.assertEqual(current["turn"], 2)

    def test_a_loop_without_progress_still_runs(self):
        model = FakeModel(calls(search_call("a", "c1")), text(ANSWER))
        run = asyncio.run(loop(model, FakeSearchTools()).run([]))
        self.assertEqual(run.searches, 1)
        self.assertEqual(run.searches_ok, 1)
        self.assertEqual(run.turns, 2)


class ReadingSearchTools(FakeSearchTools):
    """A search that reads the journal while the run is still going, as `GET /runs/{id}` would."""

    def __init__(self, runs_dir) -> None:
        super().__init__()
        self.runs_dir = runs_dir
        self.read: list[dict] = []

    async def web_search(self, arguments):
        self.read.append(RunJournal(self.runs_dir).records()[0])
        return await super().web_search(arguments)


class OrchestratorProgressTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.config = load_config(self.sandbox.paths)

    def execute(self, *, model, tools, dry_run=True, config=None):
        orchestrator = Orchestrator(
            paths=self.sandbox.paths, config=config or self.config, vault=FakeVault(),
            tools_factory=fixed(tools), model_factory=fixed(model), clock=ManualClock(),
        )
        return asyncio.run(orchestrator.execute(RunRequest(task="tech-radar", dry_run=dry_run)))

    def assert_clean_timeline(self, record: dict) -> None:
        for entry in record["detail"]["timeline"]:
            for key, value in entry.items():
                if key in ("step", "error"):
                    continue
                if key in ("start_s", "duration_s", "waited_s"):
                    self.assertIsInstance(value, float, key)
                else:
                    self.assertIsInstance(value, int, key)
                    self.assertNotIsInstance(value, bool, key)

    def test_the_journal_is_rewritten_during_the_run(self):
        model = FakeModel(TWO_SEARCHES, text(ANSWER))
        tools = ReadingSearchTools(self.sandbox.paths.runs_dir)
        self.execute(model=model, tools=tools)
        self.assertTrue(tools.read)
        live = tools.read[0]
        self.assertEqual(live["status"], "running")
        self.assertEqual(live["progress"]["step"], "search")
        self.assertEqual(live["summary"]["turns"], 1)
        self.assertEqual([entry["step"] for entry in live["detail"]["timeline"]][:2], ["context", "model"])

    def test_a_finished_dry_run(self):
        model = FakeModel(TWO_SEARCHES, text(ANSWER))
        record = self.execute(model=model, tools=FakeSearchTools())
        self.assertEqual(record["status"], "succeeded")
        self.assertIsNone(record["progress"])
        timeline = record["detail"]["timeline"]
        self.assertEqual([entry["step"] for entry in timeline][:2], ["context", "model"])
        self.assertEqual([entry["step"] for entry in timeline][-4:], ["dedupe", "write", "archive", "digest"])
        self.assertEqual(steps_of(timeline, "write")[0]["count"], record["summary"]["items_accepted"])
        self.assert_clean_timeline(record)

    def test_a_finished_write_run(self):
        model = FakeModel(TWO_SEARCHES, text(ANSWER))
        record = self.execute(model=model, tools=FakeSearchTools(), dry_run=False)
        self.assertEqual(record["status"], "succeeded")
        self.assertIsNone(record["progress"])
        timeline = record["detail"]["timeline"]
        self.assertEqual([entry["step"] for entry in timeline][-4:], ["dedupe", "write", "archive", "digest"])
        self.assertEqual(steps_of(timeline, "write")[0]["count"], record["summary"]["notes_created"])
        self.assert_clean_timeline(record)

    def test_a_model_failure_closes_the_open_step(self):
        model = FakeModel(calls(search_call("a", "c1")), ModelError("the server failed", code="model_error"))
        record = self.execute(model=model, tools=FakeSearchTools())
        self.assertEqual(record["status"], "failed")
        self.assertIsNone(record["progress"])
        timeline = record["detail"]["timeline"]
        self.assertEqual(timeline[-1]["step"], "model")
        self.assertEqual(timeline[-1]["error"], record["error"])

    def test_a_task_without_a_digest_has_no_digest_step(self):
        task = self.config.tasks["tech-radar"]
        task = dataclasses.replace(
            task, output=dataclasses.replace(
                task.output, digest=dataclasses.replace(task.output.digest, enabled=False),
            ),
        )
        config = dataclasses.replace(self.config, tasks={**self.config.tasks, "tech-radar": task})
        model = FakeModel(TWO_SEARCHES, text(ANSWER))
        record = self.execute(model=model, tools=FakeSearchTools(), config=config)
        self.assertNotIn("digest", [entry["step"] for entry in record["detail"]["timeline"]])
