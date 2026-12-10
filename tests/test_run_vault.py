"""A3-10: whole runs against the real knowledge-service CLI on a copy of the synthetic Vault.

The model and the search server are fakes; everything from the profile read to the archive goes through
knowledge-service, and `audit --strict` must stay clean afterwards.
"""

import asyncio
import dataclasses
import json
import subprocess
import unittest
from types import MappingProxyType

from agent_runner.config import RunnerConfig, load_config
from agent_runner.context import MAX_HISTORY_TITLES, build_messages
from agent_runner.orchestrator import Orchestrator, RunRequest
from agent_runner.vault_cli import KnowledgeServiceCLI
from tests.fakes import PROFILE, FakeModel, FakeSearchTools, ManualClock, answer_json, calls, example_task, fixed, search_call, text
from tests.helpers import make_sandbox
from tests.test_vault_cli import KS_PYTHON, KS_ROOT, OLD_JOB


@unittest.skipUnless(KS_PYTHON.is_file(), f"knowledge-service venv not found at {KS_ROOT}")
class VaultRunTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.vault = KnowledgeServiceCLI(
            command=(str(KS_PYTHON), "-m", "knowledge_service"), vault_root=self.sandbox.vault_root,
            env={"PYTHONPATH": str(KS_ROOT / "src")}, timeout_s=60,
        )
        config = load_config(self.sandbox.paths)
        tasks = dict(config.tasks)
        tasks["jobs"] = dataclasses.replace(tasks["jobs"], enabled=True)
        self.config = RunnerConfig(tasks=MappingProxyType(tasks), models=config.models)

    def run_task(self, task: str, answer: str, *, dry_run: bool = False) -> dict:
        orchestrator = Orchestrator(
            paths=self.sandbox.paths, config=self.config, vault=self.vault, tools_factory=fixed(FakeSearchTools()),
            model_factory=fixed(FakeModel(calls(search_call()), text(answer))), clock=ManualClock(),
        )
        return asyncio.run(orchestrator.execute(RunRequest(task=task, dry_run=dry_run)))

    def audit(self) -> None:
        """No errors. Links to machine notes by file name are `noncanonical_wikilink` warnings by design
        (docs/specification.md, «Посилання між машинними нотатками»); nothing else may be reported."""
        completed = subprocess.run(
            [*self.vault.command, f"--vault-root={self.sandbox.vault_root}", "--json", "audit"],
            capture_output=True, env={"PYTHONPATH": str(KS_ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
            timeout=60, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout.decode() + completed.stderr.decode())
        report = json.loads(completed.stdout)
        self.assertEqual(report["errors"], 0)
        self.assertEqual({d["code"] for d in report["diagnostics"]} - {"noncanonical_wikilink"}, set())

    def test_tech_radar_writes_notes_and_digest_then_dedupes(self):
        record = self.run_task("tech-radar", answer_json("https://example.org/1-1"))
        self.assertEqual(record["status"], "succeeded", record)
        note = self.sandbox.vault_root / record["notes"][0]
        digest = self.sandbox.vault_root / record["digest_path"]
        self.assertTrue(note.is_file() and digest.is_file())
        self.assertIn("agent-task/tech-radar", note.read_text(encoding="utf-8"))
        self.audit()

        again = self.run_task("tech-radar", answer_json("https://example.org/1-1"))
        self.assertEqual(again["summary"]["notes_created"], 0)
        self.assertEqual(again["detail"]["rejected"][0]["reason"], "duplicate")
        self.audit()

    def test_dry_run_leaves_the_vault_unchanged(self):
        before = sorted(p.relative_to(self.sandbox.vault_root) for p in self.sandbox.vault_root.rglob("*"))
        record = self.run_task("jobs", answer_json("https://example.org/1-1"), dry_run=True)
        self.assertEqual(record["status"], "succeeded", record)
        after = sorted(p.relative_to(self.sandbox.vault_root) for p in self.sandbox.vault_root.rglob("*"))
        self.assertEqual(before, after)

    def test_jobs_archives_notes_past_retention(self):
        record = self.run_task("jobs", answer_json("https://example.org/1-1"))
        self.assertEqual(record["status"], "succeeded", record)
        self.assertEqual(record["summary"]["notes_archived"], 1)  # created 2026-11-01, kept 30 days
        self.assertFalse((self.sandbox.vault_root / OLD_JOB).exists())
        archived = self.sandbox.vault_root / "09_archive/agent-feeds/jobs/2026-11-01 · Synthetic Engineer at Example Corp.md"
        self.assertTrue(archived.is_file())
        digest = (self.sandbox.vault_root / record["digest_path"]).read_text(encoding="utf-8")
        self.assertIn("[[2026-11-01 · Synthetic Engineer at Example Corp]] → `09_archive/agent-feeds/jobs`", digest)
        self.audit()


class ContextTests(unittest.TestCase):
    def test_history_is_capped_and_one_line(self):
        titles = [f"Title {n}\nwith a break" for n in range(MAX_HISTORY_TITLES + 50)]
        messages = build_messages(example_task(), prompt="Find things.", profile=PROFILE, history_titles=titles,
                                  day=ManualClock().now().date())
        user = messages[1].content
        self.assertIn("- Title 0 with a break", user)
        self.assertNotIn(f"Title {MAX_HISTORY_TITLES}", user)
        self.assertIn("web_search up to 12 times", user)
        self.assertIn("never these domains: pinterest.com", user)


if __name__ == "__main__":
    unittest.main()
