"""`context.notes`: extra Vault notes about the user, read like the profile and given to the model as data."""

import asyncio
from dataclasses import replace
from datetime import date
import json
import unittest
from types import MappingProxyType

import yaml

from agent_runner.config import RunnerConfig, load_config
from agent_runner.context import build_messages
from agent_runner.errors import ConfigError, ProfileError
from agent_runner.orchestrator import Orchestrator, RunRequest
from agent_runner.profile import (
    MAX_CONTEXT_NOTE_CHARS, ContextNote, EMPTY_PROFILE, check_personal_data, load_context_notes,
)

from tests.fakes import (
    FakeModel, FakeSearchTools, FakeVault, ManualClock, answer_json, calls, fixed, search_call, text,
)
from tests.helpers import make_sandbox

DAY = date(2026, 12, 10)
NOTE_PATH = "05_knowledge/profile/Досвід і проєкти.md"
OTHER_PATH = "05_knowledge/cv.md"
NOTE_TEXT = "Python, RAG, FastAPI."
MARKER = "NOTE-MARKER"
QUERY_RULE = (
    "Never put names, employers, places or other personal details from these notes into search queries."
)


class _ExplodingVault:
    """A vault that fails the test if anything is read from it."""

    def read_note(self, path: str) -> str:
        raise AssertionError(f"nothing must be read, but {path} was")


class ConfigContextNotesTests(unittest.TestCase):
    """`context.notes` in a task file."""

    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.paths = self.sandbox.paths

    def write_notes(self, notes) -> None:
        path = self.paths.tasks_dir / "jobs.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data["context"]["notes"] = notes
        path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")

    def test_example_tasks_have_no_context_notes(self):
        config = load_config(self.paths)
        self.assertTrue(config.tasks)
        for task in config.tasks.values():
            self.assertEqual((), task.context.notes)

    def test_context_notes_load_in_order(self):
        self.write_notes([NOTE_PATH, OTHER_PATH])
        task = load_config(self.paths).tasks["jobs"]
        self.assertEqual((NOTE_PATH, OTHER_PATH), task.context.notes)

    def test_bad_context_notes_are_refused(self):
        cases = {
            "four notes": [f"05_knowledge/n{i}.md" for i in range(4)],
            "absolute path": ["/x.md"],
            "no .md suffix": ["05_knowledge/cv"],
            "the same path twice": [OTHER_PATH, OTHER_PATH],
        }
        for name, notes in cases.items():
            with self.subTest(name):
                self.write_notes(notes)
                with self.assertRaises(ConfigError):
                    load_config(self.paths)


class LoadContextNotesTests(unittest.TestCase):
    """Reading the notes: order, size, the personal-data guard and the messages."""

    def test_reads_and_strips_each_note(self):
        vault = FakeVault()
        vault.bodies[NOTE_PATH] = f"\n\n{NOTE_TEXT}\n"
        vault.bodies[OTHER_PATH] = "Second note."
        notes = load_context_notes(vault, (NOTE_PATH, OTHER_PATH))
        self.assertEqual(
            (ContextNote("Досвід і проєкти", NOTE_TEXT), ContextNote("cv", "Second note.")), notes,
        )

    def test_no_paths_reads_nothing(self):
        self.assertEqual((), load_context_notes(_ExplodingVault(), ()))

    def test_a_missing_note_is_refused(self):
        with self.assertRaises(ProfileError) as caught:
            load_context_notes(FakeVault(), (NOTE_PATH,))
        error = caught.exception
        self.assertEqual("profile_unavailable", error.code)
        self.assertIn("not_found", str(error))
        self.assertNotIn(NOTE_PATH, str(error))

    def test_personal_data_in_a_note_is_refused(self):
        vault = FakeVault()
        vault.bodies[OTHER_PATH] = "Write to me@example.org about my work."
        with self.assertRaises(ProfileError) as caught:
            load_context_notes(vault, (OTHER_PATH,))
        error = caught.exception
        self.assertEqual("profile_personal_data", error.code)
        message = str(error)
        self.assertIn("email", message)
        self.assertIn("context note", message)
        self.assertNotIn("me@example.org", message)

    def test_the_size_bound(self):
        vault = FakeVault()
        vault.bodies[OTHER_PATH] = "x" * (MAX_CONTEXT_NOTE_CHARS + 1)
        with self.assertRaises(ProfileError) as caught:
            load_context_notes(vault, (OTHER_PATH,))
        self.assertEqual("profile_invalid", caught.exception.code)

        vault.bodies[OTHER_PATH] = "x" * MAX_CONTEXT_NOTE_CHARS
        notes = load_context_notes(vault, (OTHER_PATH,))
        self.assertEqual(MAX_CONTEXT_NOTE_CHARS, len(notes[0].text))

    def test_check_personal_data_keeps_its_message(self):
        with self.assertRaises(ProfileError) as caught:
            check_personal_data("me@example.org")
        self.assertTrue(
            str(caught.exception).startswith("the skills profile contains personal data: email"),
            str(caught.exception),
        )


class ContextMessageTests(unittest.TestCase):
    """The user message: where the notes go and what happens without them."""

    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.task = load_config(self.sandbox.paths).tasks["tech-radar"]

    def messages(self, notes):
        return build_messages(
            self.task, prompt="Find vacancies.", profile=EMPTY_PROFILE, history_titles=["An old title"],
            day=DAY, notes=notes,
        )

    def test_the_notes_section_is_added(self):
        user = self.messages((ContextNote("Досвід і проєкти", NOTE_TEXT),))[-1]
        self.assertEqual("user", user.role)
        content = user.content
        self.assertIn("## About the user", content)
        self.assertIn(QUERY_RULE, content)
        self.assertIn("### Досвід і проєкти", content)
        self.assertIn(NOTE_TEXT, content)
        self.assertLess(content.index("## Skills profile"), content.index("## About the user"))
        self.assertLess(content.index("## About the user"), content.index("## Already found"))

    def test_without_notes_the_message_is_unchanged(self):
        without = build_messages(
            self.task, prompt="Find vacancies.", profile=EMPTY_PROFILE, history_titles=["An old title"], day=DAY,
        )
        empty = build_messages(
            self.task, prompt="Find vacancies.", profile=EMPTY_PROFILE, history_titles=["An old title"], day=DAY,
            notes=(),
        )
        self.assertEqual(without, empty)
        self.assertNotIn("## About the user", without[-1].content)


class RunContextNotesTests(unittest.TestCase):
    """A dry run of `tech-radar` with one context note."""

    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.paths = self.sandbox.paths
        self.config = load_config(self.paths)
        self.vault = FakeVault()

    def model(self) -> FakeModel:
        return FakeModel(calls(search_call()), text(answer_json("https://example.org/1-1")))

    def with_task(self, task_id: str, **changes) -> RunnerConfig:
        tasks = dict(self.config.tasks)
        tasks[task_id] = replace(tasks[task_id], **changes)
        return RunnerConfig(tasks=MappingProxyType(tasks), models=self.config.models)

    def config_with_note(self) -> RunnerConfig:
        task = self.config.tasks["tech-radar"]
        return self.with_task("tech-radar", context=replace(task.context, notes=(NOTE_PATH,)))

    def run_task(self, model, *, config) -> dict:
        orchestrator = Orchestrator(
            paths=self.paths, config=config, vault=self.vault,
            tools_factory=fixed(FakeSearchTools()), model_factory=fixed(model), clock=ManualClock(),
        )
        return asyncio.run(orchestrator.execute(RunRequest(task="tech-radar", dry_run=True)))

    def test_the_note_reaches_the_model(self):
        self.vault.bodies[NOTE_PATH] = f"{MARKER}: {NOTE_TEXT}"
        model = self.model()
        record = self.run_task(model, config=self.config_with_note())
        self.assertEqual("succeeded", record["status"])
        first = model.calls[0].messages
        self.assertTrue(
            any(MARKER in message.content for message in first), "the context note never reached the model",
        )

    def test_a_missing_note_fails_the_run(self):
        record = self.run_task(self.model(), config=self.config_with_note())
        self.assertEqual("failed", record["status"])
        self.assertEqual("profile_unavailable", record["error"])

    def test_the_note_text_never_reaches_the_journal(self):
        self.vault.bodies[NOTE_PATH] = f"{MARKER}: {NOTE_TEXT}"
        record = self.run_task(self.model(), config=self.config_with_note())
        self.assertEqual("succeeded", record["status"])
        self.assertNotIn(MARKER, json.dumps(record, ensure_ascii=False))
