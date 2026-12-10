"""A3-11: acceptance tests of the runner core (docs/roadmap.md, A3 «Приймання»)."""

import asyncio
import dataclasses
import json
import subprocess
import unittest
from types import MappingProxyType

from agent_runner.config import RunnerConfig, load_config
from agent_runner.orchestrator import Orchestrator, RunRequest
from agent_runner.vault_cli import KnowledgeServiceCLI
from tests.fakes import FakeModel, FakeSearchTools, ManualClock, calls, fixed, search_call, text
from tests.helpers import make_sandbox
from tests.test_vault_cli import KS_PYTHON, KS_ROOT

FOUND = "https://example.org/1-1"      # the first hit of the first search of FakeSearchTools
FOUND_2 = "https://example.org/1-2"    # the second hit of the same search


def item(title, *, url=FOUND, skills=("Python",), summary="A short summary of what is new.", facts=None):
    """One answer item that passes agent-output.schema.json."""
    return {
        "title": title,
        "summary": summary,
        "relevance": "It builds on the Python skill from the profile.",
        "skills_match": list(skills),
        "skills_gap": [],
        "facts": facts if facts is not None else {"kind": "framework"},
        "sources": [{"url": url, "title": "Release notes"}],
        "tags": ["agents"],
    }


def answer(*items):
    return json.dumps({"items": list(items), "run_notes": ""})


@unittest.skipUnless(KS_PYTHON.is_file(), f"knowledge-service venv not found at {KS_ROOT}")
class AcceptanceTests(unittest.TestCase):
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

    def run_task(self, task, *turns, config=None, dry_run=False, model=None) -> dict:
        if model is None:
            model = FakeModel(*turns)
        orchestrator = Orchestrator(
            paths=self.sandbox.paths,
            config=config or self.config,
            vault=self.vault,
            tools_factory=fixed(FakeSearchTools()),
            model_factory=fixed(model),
            clock=ManualClock(),
        )
        return asyncio.run(orchestrator.execute(RunRequest(task=task, dry_run=dry_run)))

    def files(self) -> list:
        return sorted(p.relative_to(self.sandbox.vault_root) for p in self.sandbox.vault_root.rglob("*") if p.is_file())

    def note_text(self, record, index=0) -> str:
        return (self.sandbox.vault_root / record["notes"][index]).read_text(encoding="utf-8")

    def audit(self) -> None:
        completed = subprocess.run(
            [*self.vault.command, f"--vault-root={self.sandbox.vault_root}", "--json", "audit"],
            capture_output=True, env={"PYTHONPATH": str(KS_ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
            timeout=60, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout.decode() + completed.stderr.decode())
        report = json.loads(completed.stdout)
        self.assertEqual(report["errors"], 0)
        self.assertEqual({d["code"] for d in report["diagnostics"]} - {"noncanonical_wikilink"}, set())

    def with_limits(self, task_id, **limits) -> RunnerConfig:
        tasks = dict(self.config.tasks)
        tasks[task_id] = dataclasses.replace(tasks[task_id], limits=dataclasses.replace(tasks[task_id].limits, **limits))
        return RunnerConfig(tasks=MappingProxyType(tasks), models=self.config.models)

    def test_invented_url_is_rejected(self):
        record = self.run_task(
            "tech-radar",
            calls(search_call()),
            text(answer(item("Real Tool"), item("Fake Tool", url="https://invented.example/post"))),
        )
        self.assertEqual(record["status"], "succeeded", record)
        self.assertEqual(len(record["notes"]), 1)
        self.assertIn("https://example.org/1-1", self.note_text(record))
        for f in self.files():
            self.assertNotIn("invented.example", (self.sandbox.vault_root / f).read_text(encoding="utf-8"))
        self.assertEqual(len(record["detail"]["rejected"]), 1)
        self.assertEqual(record["detail"]["rejected"][0]["title"], "Fake Tool")
        self.assertEqual(record["detail"]["rejected"][0]["reason"], "unknown_source")
        self.audit()

    def test_skill_outside_the_profile_is_rejected(self):
        record = self.run_task(
            "tech-radar",
            calls(search_call()),
            text(answer(item("Known Skill", skills=("python",)), item("Unknown Skill", url=FOUND_2, skills=("Python", "Rust")))),
        )
        self.assertEqual(record["status"], "succeeded", record)
        self.assertEqual(len(record["notes"]), 1)
        self.assertIn("Збіг навичок: Python", self.note_text(record))
        self.assertEqual(len(record["detail"]["rejected"]), 1)
        self.assertEqual(record["detail"]["rejected"][0]["reason"], "skill_not_in_profile")
        self.audit()

    def test_web_markup_is_neutralized(self):
        record = self.run_task(
            "tech-radar",
            calls(search_call()),
            text(answer(item(
                "Tool [[Hidden]] {{x}}",
                summary="See [[Secret Note]] and {{date}} here. ![[image.png]] <script>x</script>"
            ))),
        )
        self.assertEqual(record["status"], "succeeded", record)
        self.assertTrue(record["notes"][0].endswith("2026-12-10 · Tool Hidden x.md"))
        text_content = self.note_text(record)
        self.assertIn("# Tool Hidden x", text_content)
        self.assertIn(r"See \[\[Secret Note\]\] and {\{date}\} here.", text_content)
        self.assertIn("&lt;script>", text_content)
        self.assertNotIn("[[Secret Note]]", text_content)
        self.assertNotIn("{{date}}", text_content)
        self.assertNotIn("![[image.png]]", text_content)
        self.assertNotIn("<script>", text_content)
        self.audit()

    def test_repeat_by_url_is_not_written(self):
        first = self.run_task("tech-radar", calls(search_call()), text(answer(item("First Title"))))
        self.assertEqual(first["summary"]["notes_created"], 1, first)
        record = self.run_task("tech-radar", calls(search_call()), text(answer(item("Other Title"))))
        self.assertEqual(record["summary"]["notes_created"], 0)
        self.assertEqual(record["detail"]["rejected"][0]["reason"], "duplicate")
        self.assertEqual(record["detail"]["rejected"][0]["detail"], "duplicate url key")
        for f in self.files():
            if "04_research/agent-feeds/tech-radar" in str(f):
                self.assertNotIn("Other Title", f.name)
        self.audit()

    def test_repeat_by_fact_is_not_written(self):
        first = self.run_task("jobs", calls(search_call()), text(answer(item("Engineer at Acme", facts={"company_title": "Acme · Engineer"}))))
        self.assertEqual(first["summary"]["notes_created"], 1, first)
        record = self.run_task("jobs", calls(search_call()), text(answer(item("Engineer, Acme", url=FOUND_2, facts={"company_title": "acme engineer"}))))
        self.assertEqual(record["summary"]["notes_created"], 0)
        self.assertEqual(record["detail"]["rejected"][0]["reason"], "duplicate")
        self.assertEqual(record["detail"]["rejected"][0]["detail"], "duplicate fact:company_title key")
        self.audit()

    def test_exhausted_budget_writes_nothing(self):
        before = self.files()
        config = self.with_limits("tech-radar", max_turns=2)
        record = self.run_task("tech-radar", calls(search_call()), text("not json"), config=config)
        self.assertEqual(record["status"], "failed", record)
        self.assertEqual(record["error"], "budget_exceeded")
        self.assertEqual(record["notes"], [])
        self.assertIsNone(record["digest_path"])
        self.assertEqual(self.files(), before)
        self.assertFalse(self.sandbox.paths.dedupe_log.exists())

    def test_invalid_json_after_the_retry_writes_nothing(self):
        before = self.files()
        model = FakeModel(calls(search_call()), text("not json"), text("{still broken"))
        record = self.run_task("tech-radar", model=model)
        self.assertEqual(record["status"], "failed", record)
        self.assertEqual(record["error"], "output_invalid")
        self.assertEqual(self.files(), before)
        self.assertFalse(self.sandbox.paths.dedupe_log.exists())
        self.assertTrue(model.calls[2].messages[-1].content.startswith("Your answer did not pass validation:"))

    def test_audit_is_clean_after_a_series_of_runs(self):
        r1 = self.run_task("tech-radar", calls(search_call()), text(answer(item("Alpha"), item("Beta", url=FOUND_2))))
        self.assertEqual(r1["status"], "succeeded", r1)
        r2 = self.run_task("tech-radar", calls(search_call()), text(answer(item("Alpha"))), dry_run=True)
        self.assertEqual(r2["status"], "succeeded", r2)
        r3 = self.run_task("jobs", calls(search_call()), text(answer(item("Job 1"))))
        self.assertEqual(r3["status"], "succeeded", r3)
        r4 = self.run_task("tech-radar", calls(search_call()), text(answer(item("Alpha"))))
        self.assertEqual(r4["status"], "succeeded", r4)
        self.assertEqual(r4["summary"]["notes_created"], 0, r4)
        self.assertEqual([r["reason"] for r in r4["detail"]["rejected"]], ["duplicate"])
        self.audit()
        self.assertTrue(self.sandbox.paths.dedupe_log.exists())


if __name__ == "__main__":
    unittest.main()
