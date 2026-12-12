"""A3-10: one run from Vault context to journal, with a fake model, fake search and an in-memory Vault."""

import asyncio
import dataclasses
from datetime import date
import hashlib
import json
from pathlib import Path
import stat
from types import MappingProxyType
import unittest

from agent_runner.config import RunnerConfig, load_config
from agent_runner.dedupe import DedupeLog
from agent_runner.domain import RunReason, VaultNote
from agent_runner.errors import (
    InvalidRequest, ModelError, TaskDisabled, UnknownModel, UnknownPrompt, UnknownTask, VaultError,
)
from agent_runner.journal import RunJournal
from agent_runner.orchestrator import Orchestrator, RunRequest
from tests.fakes import (
    PROFILE_PATH, FakeModel, FakeSearchTools, FakeVault, ManualClock, StoredNote, answer_json, calls, fixed,
    search_call, text,
)
from tests.helpers import make_sandbox

RADAR = "04_research/agent-feeds/tech-radar"
JOBS = "00_inbox/agent-feeds/jobs"


def two_items(*urls: str) -> str:
    first = json.loads(answer_json(urls[0], title="LangGraph Platform 1.0"))
    second = json.loads(answer_json(urls[1], title="Model Context Protocol 2"))
    first["items"] += second["items"]
    return json.dumps(first)


def searched_answer(answer: str | None = None) -> FakeModel:
    return FakeModel(calls(search_call()), text(answer or answer_json("https://example.org/1-1")))


class OrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.paths = self.sandbox.paths
        self.config = load_config(self.paths)
        self.vault = FakeVault()
        self.tools = FakeSearchTools()
        self.clock = ManualClock()

    def orchestrator(self, model, *, config=None) -> Orchestrator:
        return Orchestrator(
            paths=self.paths, config=config or self.config, vault=self.vault,
            tools_factory=fixed(self.tools), model_factory=fixed(model), clock=self.clock,
        )

    def run_task(self, agent, *, config=None, **request) -> dict:
        request.setdefault("task", "tech-radar")
        request.setdefault("dry_run", False)
        return asyncio.run(self.orchestrator(agent, config=config).execute(RunRequest(**request)))

    def with_task(self, task_id: str, **changes) -> RunnerConfig:
        tasks = dict(self.config.tasks)
        tasks[task_id] = dataclasses.replace(tasks[task_id], **changes)
        return RunnerConfig(tasks=MappingProxyType(tasks), models=self.config.models)

    def journal_file(self, record) -> Path:
        return self.paths.runs_dir / f"{record['run_id']}.json"

    # --- happy paths --------------------------------------------------------------------------------

    def test_write_run_creates_notes_digest_and_dedupe_keys(self):
        record = self.run_task(searched_answer())
        self.assertEqual(record["status"], "succeeded", record)
        self.assertEqual(record["run_id"], "r-20261210-1100-tech-radar")  # 09:00 UTC is 11:00 in Kyiv
        (note, note_scopes), (digest, digest_scopes) = self.vault.created
        self.assertEqual(note.path, f"{RADAR}/2026-12-10 · LangGraph Platform 1.0.md")
        self.assertEqual(note_scopes, (RADAR,))
        self.assertEqual(digest.path, "08_daily/agent-feeds/2026-12-10 tech-radar.md")
        self.assertEqual(digest_scopes, ("08_daily/agent-feeds",))
        self.assertIn("[[2026-12-10 · LangGraph Platform 1.0]]", digest.body)
        summary = record["summary"]
        self.assertIn(f"Ходи: {summary['turns']} · пошуки: {summary['searches']} · токени: вхід {summary['tokens_in']}, вихід {summary['tokens_out']} · час: 0 с", digest.body)
        self.assertEqual(record["notes"], [note.path])
        self.assertEqual(record["digest_path"], digest.path)
        self.assertEqual(record["summary"]["notes_created"], 1)
        self.assertEqual(record["summary"]["searches"], 1)
        self.assertEqual(record["summary"]["items_accepted"], 1)
        keys = DedupeLog(self.paths.dedupe_log).load("tech-radar", since=date(2026, 1, 1))
        self.assertEqual(len(keys), 2)  # url and title
        self.assertIsNone(record["detail"]["server_error"])
        self.assertEqual(json.loads(self.journal_file(record).read_text(encoding="utf-8")), record)

    def test_dry_run_writes_nothing_and_keeps_drafts(self):
        record = self.run_task(searched_answer(), dry_run=True)
        self.assertEqual(record["status"], "succeeded")
        self.assertTrue(record["dry_run"])
        self.assertEqual(self.vault.created, [])
        self.assertFalse(self.paths.dedupe_log.exists())
        self.assertEqual(record["notes"], [])
        self.assertIsNone(record["digest_path"])
        drafts = record["detail"]["drafts"]
        self.assertEqual([draft["path"] for draft in drafts], [
            f"{RADAR}/2026-12-10 · LangGraph Platform 1.0.md", "08_daily/agent-feeds/2026-12-10 tech-radar.md",
        ])
        self.assertIn("## Джерела", drafts[0]["body"])

    def test_second_run_rejects_duplicates(self):
        self.run_task(searched_answer())
        self.tools = FakeSearchTools()
        record = self.run_task(searched_answer())
        self.assertEqual(record["run_id"], "r-20261210-1100-tech-radar-2")
        self.assertEqual(record["summary"]["notes_created"], 0)
        self.assertEqual(record["detail"]["rejected"][0]["reason"], "duplicate")
        self.assertEqual(len(self.vault.created), 3)  # note, digest, second digest
        self.assertEqual(self.vault.created[2][0].path, "08_daily/agent-feeds/2026-12-10 tech-radar (2).md")

    def test_vault_title_is_a_duplicate_even_without_the_log(self):
        old = VaultNote(path=f"{RADAR}/2026-12-01 · LangGraph Platform 1.0.md", title="LangGraph Platform 1.0",
                        revision="r", note_type="research", status="planned")
        self.vault.notes.append(StoredNote(old, date(2026, 12, 1), ("agent-feed", "agent-task/tech-radar")))
        record = self.run_task(searched_answer())
        self.assertEqual(record["summary"]["notes_created"], 0)
        self.assertEqual(record["detail"]["rejected"][0]["detail"], "duplicate title key")

    def test_prompt_has_history_titles_but_not_digests(self):
        note = VaultNote(path=f"{RADAR}/2026-12-01 · Old Finding.md", title="Old Finding", revision="r",
                         note_type="research", status="planned")
        digest = VaultNote(path="08_daily/agent-feeds/2026-12-01 tech-radar.md", title="Digest Title", revision="r",
                           note_type="daily", status="closed")
        tags = ("agent-feed", "agent-task/tech-radar")
        self.vault.notes += [StoredNote(note, date(2026, 12, 1), tags), StoredNote(digest, date(2026, 12, 1), tags)]
        model = searched_answer()
        self.run_task(model, dry_run=True)
        system, user = model.calls[0].messages[:2]
        self.assertEqual(system.role, "system")
        self.assertIn('"items"', system.content)  # the answer schema
        self.assertIn("- Old Finding", user.content)
        self.assertNotIn("Digest Title", user.content)
        self.assertIn("- Python: senior", user.content)
        self.assertIn("Знайди нові технології", user.content)  # the prompt file
        self.assertEqual(self.vault.queries[0]["created_from"], date(2026, 6, 13))  # history_days 180

    def test_model_override_is_recorded(self):
        record = self.run_task(searched_answer(), model="claude", dry_run=True)
        self.assertEqual(record["model"], "claude")

    # --- prompt variants ------------------------------------------------------------------------------

    def test_dry_run_with_a_prompt_variant(self):
        variant = "Знайди нове коротко.\n"
        (self.paths.prompts_dir / "tech-radar.v3.3.md").write_text(variant, encoding="utf-8")
        model = searched_answer()
        record = self.run_task(model, dry_run=True, prompt="v3.3")
        self.assertEqual(record["status"], "succeeded", record)
        user = model.calls[0].messages[1].content
        self.assertIn(variant, user)
        self.assertNotIn("Знайди нові технології", user)
        self.assertEqual(record["prompt"], {"variant": "v3.3", "sha256": hashlib.sha256(variant.encode()).hexdigest()})

    def test_run_without_a_variant_records_the_main_prompt_hash(self):
        record = self.run_task(searched_answer(), dry_run=True)
        main = (self.paths.prompts_dir / "tech-radar.md").read_text(encoding="utf-8")
        self.assertEqual(record["prompt"], {"variant": None, "sha256": hashlib.sha256(main.encode()).hexdigest()})

    def test_prompt_variant_is_refused_for_a_write_run_and_when_unknown(self):
        orchestrator = self.orchestrator(searched_answer())
        with self.assertRaises(InvalidRequest):
            orchestrator.prepare(RunRequest(task="tech-radar", dry_run=False, prompt="v3.3"))
        with self.assertRaises(UnknownPrompt):
            orchestrator.prepare(RunRequest(task="tech-radar", dry_run=True, prompt="nope"))
        self.assertEqual(RunJournal(self.paths.runs_dir).records(), [])

    # --- failures -----------------------------------------------------------------------------------

    def test_budget_exhausted_writes_nothing(self):
        config = self.with_task("tech-radar", limits=dataclasses.replace(self.config.tasks["tech-radar"].limits, max_turns=2))
        model = FakeModel(calls(search_call()), text("not json"))
        record = self.run_task(model, config=config)
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["error"], "budget_exceeded")
        self.assertEqual(self.vault.created, [])
        self.assertEqual(record["detail"]["queries"], ["agent frameworks"])
        self.assertEqual(record["summary"]["turns"], 2)

    def test_invalid_answer_twice_writes_nothing(self):
        record = self.run_task(FakeModel(calls(search_call()), text("not json"), text("still not json")))
        self.assertEqual(record["error"], "output_invalid")
        self.assertEqual(self.vault.created, [])
        self.assertFalse(self.paths.dedupe_log.exists())

    def test_profile_with_personal_data_stops_before_the_model(self):
        self.vault.bodies[PROFILE_PATH] += "\nПишіть на someone@example.com\n"
        model = searched_answer()
        record = self.run_task(model)
        self.assertEqual(record["error"], "profile_personal_data")
        self.assertEqual(model.calls, [])
        self.assertNotIn("someone@example.com", self.journal_file(record).read_text(encoding="utf-8"))

    def test_failure_mid_write_keeps_published_notes_and_their_keys(self):
        self.vault.fail_create[1] = VaultError("refused", code="folder_missing")
        answer = two_items("https://example.org/1-1", "https://example.org/1-2")
        record = self.run_task(searched_answer(answer))
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["error"], "folder_missing")
        self.assertEqual(record["notes"], [f"{RADAR}/2026-12-10 · LangGraph Platform 1.0.md"])
        keys = DedupeLog(self.paths.dedupe_log).load("tech-radar", since=date(2026, 1, 1))
        self.assertEqual(len(keys), 2)  # only the published item's url and title

    def test_unexpected_error_message_is_not_copied(self):
        record = self.run_task(FakeModel(ValueError("page text with a secret")))
        self.assertEqual(record["error"], "internal_error")
        self.assertNotIn("secret", self.journal_file(record).read_text(encoding="utf-8"))

    def test_cancelled_run_is_journaled_and_reraised(self):
        orchestrator = self.orchestrator(FakeModel(asyncio.CancelledError()))
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(orchestrator.execute(RunRequest(task="tech-radar", dry_run=True)))
        record = RunJournal(self.paths.runs_dir).records()[0]
        self.assertEqual(record["status"], "cancelled")
        self.assertIsNotNone(record["finished_at"])

    def test_requests_checked_before_any_journal(self):
        cases = (
            (RunRequest(task="missing"), UnknownTask),
            (RunRequest(task="tech-radar", model="missing"), UnknownModel),
            (RunRequest(task="jobs", dry_run=False), TaskDisabled),  # jobs.yaml is disabled
        )
        for request, error in cases:
            with self.subTest(request), self.assertRaises(error):
                asyncio.run(self.orchestrator(searched_answer()).execute(request))
        self.assertEqual(RunJournal(self.paths.runs_dir).records(), [])

    def test_disabled_task_allows_a_dry_run(self):
        record = self.run_task(searched_answer(), task="jobs", dry_run=True)
        self.assertEqual(record["status"], "succeeded", record)

    def test_dead_run_is_closed_as_interrupted(self):
        journal = RunJournal(self.paths.runs_dir)
        journal.write({"run_id": "r-20261210-0800-tech-radar", "task": "tech-radar", "status": "running",
                       "created_at": "2026-12-10T08:00:00+02:00", "finished_at": None, "error": None})
        self.run_task(searched_answer(), dry_run=True)
        dead = journal.read("r-20261210-0800-tech-radar")
        self.assertEqual((dead["status"], dead["error"]), ("failed", "interrupted"))

    def test_model_server_error_is_journaled(self):
        model = FakeModel(ModelError(
            "model server of profile local returned HTTP 500",
            code="model_http_error",
            server_type="server_error",
            server_message="The model produced output that does not match the expected peg-native format",
        ))
        record = self.run_task(model)
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["error"], "model_http_error")
        self.assertEqual(record["detail"]["server_error"], {"type": "server_error", "message": "The model produced output that does not match the expected peg-native format"})
        self.assertIn("server_error", record["detail"]["untrusted"])
        self.assertNotIn("peg-native", record["detail"]["error_message"])
        self.assertIn("peg-native", self.journal_file(record).read_text(encoding="utf-8"))
        self.assertEqual(self.vault.created, [])

    def test_model_error_without_server_fields_has_no_server_error(self):
        model = FakeModel(ModelError("model server of profile local timed out", code="model_timeout"))
        record = self.run_task(model)
        self.assertEqual(record["error"], "model_timeout")
        self.assertIsNone(record["detail"]["server_error"])

    # --- archive ------------------------------------------------------------------------------------

    def jobs_config(self) -> RunnerConfig:
        return self.with_task("jobs", enabled=True)

    def job(self, name: str, created: date) -> StoredNote:
        note = VaultNote(path=f"{JOBS}/{name}.md", title=name, revision=f"rev-{name}", note_type="inbox", status="new")
        return StoredNote(note, created, ("agent-feed", "agent-task/jobs"))

    def test_old_notes_are_archived_and_blocked_ones_reported(self):
        self.vault.notes += [self.job("Old", date(2026, 11, 1)), self.job("Linked", date(2026, 11, 2)),
                             self.job("Fresh", date(2026, 11, 10))]
        self.vault.block[f"{JOBS}/Linked.md"] = "move_link_conflict"
        record = self.run_task(searched_answer(), task="jobs", config=self.jobs_config())
        self.assertEqual(record["status"], "partial", record)
        self.assertEqual(self.vault.archived, [(f"{JOBS}/Old.md", "09_archive/agent-feeds/jobs/Old.md", False)])
        self.assertEqual(record["summary"]["notes_archived"], 1)
        self.assertEqual(record["summary"]["archive_blocked"], 1)
        self.assertEqual(self.vault.queries[-1]["created_to"], date(2026, 11, 9))  # 30 days old is kept, 31 days old is archived
        digest = self.vault.created[-1][0]
        self.assertIn("[[Linked]] залишилася на місці: move_link_conflict", digest.body)

    def test_archive_failure_does_not_fail_the_run(self):
        self.vault.notes.append(self.job("Old", date(2026, 11, 1)))

        def refuse(*args, **kwargs):
            raise VaultError("refused", code="target_exists")
        self.vault.archive_note = refuse
        record = self.run_task(searched_answer(), task="jobs", config=self.jobs_config())
        self.assertEqual(record["status"], "partial")
        self.assertEqual(record["summary"]["notes_created"], 1)
        self.assertIn("archiving was refused: target_exists", record["detail"]["warnings"])

    def test_dry_run_archives_with_dry_run(self):
        self.vault.notes.append(self.job("Old", date(2026, 11, 1)))
        self.run_task(searched_answer(), task="jobs", config=self.jobs_config(), dry_run=True)
        self.assertEqual(self.vault.archived, [(f"{JOBS}/Old.md", "09_archive/agent-feeds/jobs/Old.md", True)])

    # --- journal ------------------------------------------------------------------------------------

    def test_journal_is_private_and_free_of_profile_text(self):
        record = self.run_task(searched_answer())
        path = self.journal_file(record)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.paths.runs_dir.stat().st_mode), 0o700)
        self.assertNotIn("GOAL-MARKER", path.read_text(encoding="utf-8"))
        self.assertEqual(record["reason"], RunReason.MANUAL.value)
        self.assertEqual(record["detail"]["urls_seen"], ["https://example.org/1-1", "https://example.org/1-2"])

    def test_scheduled_run_records_its_slot(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        slot = datetime(2026, 12, 10, 9, 0, tzinfo=ZoneInfo("Europe/Kyiv"))
        record = self.run_task(searched_answer(), reason=RunReason.SCHEDULE, slot=slot)
        self.assertEqual((record["reason"], record["slot"]), ("schedule", "2026-12-10T09:00:00+02:00"))


if __name__ == "__main__":
    unittest.main()
