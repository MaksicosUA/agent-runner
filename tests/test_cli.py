"""A3-10: the validate, run, tick and status commands."""

import contextlib
import hashlib
import io
import json
import sys
import unittest
from unittest.mock import patch

from agent_runner import cli
from agent_runner.journal import runner_lock
from agent_runner.orchestrator import Orchestrator
from tests.fakes import FakeModel, FakeSearchTools, FakeVault, ManualClock, answer_json, calls, fixed, search_call, text
from tests.helpers import make_sandbox


class CliTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.paths = self.sandbox.paths
        self.vault = FakeVault()

    def main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        base = ["--config-dir", str(self.paths.config_dir), "--state-dir", str(self.paths.state_dir)]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main([*base, *argv])
        return code, out.getvalue(), err.getvalue()

    def fake_orchestrator(self, paths, config, vault_root):
        return Orchestrator(paths=paths, config=config, vault=self.vault, tools_factory=fixed(FakeSearchTools()),
                            model_factory=self.model_factory, clock=ManualClock())

    def model_factory(self, profile):
        """A fresh scripted model for every run."""
        return fixed(FakeModel(calls(search_call()), text(answer_json("https://example.org/1-1"))))(profile)

    def write_settings(self, *, env_mode: int = 0o600) -> None:
        env = self.paths.config_dir / "seekrelay.env"
        env.write_text("SEARXNG_URL=http://127.0.0.1:8888\n", encoding="utf-8")
        env.chmod(env_mode)
        self.paths.runner_file.write_text(
            f"knowledge_service:\n  command: [{sys.executable}]\n"
            f"search_server:\n  command: {sys.executable}\n  env_file: seekrelay.env\n",
            encoding="utf-8",
        )

    # --- validate -----------------------------------------------------------------------------------

    def test_validate_ok_and_warns_about_missing_keys(self):
        self.write_settings()
        code, out, err = self.main("validate")
        self.assertEqual(code, 0, err)
        self.assertIn("ok: 2 tasks, 2 model profiles", out)
        self.assertIn("PKAMS_AGENT_RUNNER_TEST_UNSET_KEY", err)  # the claude profile's key is not set

    def test_validate_fails_on_missing_runner_yaml_or_open_env_file(self):
        code, _, err = self.main("validate")
        self.assertEqual(code, 2)
        self.assertIn("runner.yaml", err)
        self.write_settings(env_mode=0o644)
        code, _, err = self.main("validate")
        self.assertEqual(code, 2)
        self.assertIn("mode 600", err)

    def test_validate_fails_on_a_prompt_outside_prompts(self):
        self.write_settings()
        task = self.paths.tasks_dir / "tech-radar.yaml"
        task.write_text(task.read_text(encoding="utf-8").replace("../prompts/tech-radar.md", "../models.md"), encoding="utf-8")
        code, _, err = self.main("validate")
        self.assertEqual(code, 2)
        self.assertIn("path_outside_config", err)

    def test_validate_reads_prompt_variants(self):
        self.write_settings()
        variant = self.paths.prompts_dir / "tech-radar.v3.3.md"
        variant.write_text("Гарний варіант.\n", encoding="utf-8")
        code, out, err = self.main("validate")
        self.assertEqual(code, 0, err)
        self.assertIn("ok: 2 tasks, 2 model profiles", out)
        variant.write_bytes(b"\xff\xfe prompt")
        code, _, err = self.main("validate")
        self.assertEqual(code, 2)
        self.assertIn("config_invalid", err)

    # --- run ----------------------------------------------------------------------------------------

    def test_run_prints_the_public_record(self):
        with patch.object(cli, "make_orchestrator", self.fake_orchestrator):
            code, out, err = self.main("run", "tech-radar")
        self.assertEqual(code, 0, err)
        record = json.loads(out)
        self.assertEqual(record["status"], "succeeded")
        self.assertNotIn("detail", record)
        self.assertEqual(len(self.vault.created), 2)

    def test_run_dry_run_with_detail(self):
        with patch.object(cli, "make_orchestrator", self.fake_orchestrator):
            code, out, _ = self.main("run", "tech-radar", "--dry-run", "--detail")
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out)["detail"]["drafts"]), 2)
        self.assertEqual(self.vault.created, [])

    def test_failed_run_exits_1_with_the_code(self):
        def broken(paths, config, vault_root):
            orchestrator = self.fake_orchestrator(paths, config, vault_root)
            orchestrator.model_factory = fixed(FakeModel(text("nope"), text("nope")))
            return orchestrator
        with patch.object(cli, "make_orchestrator", broken):
            code, out, err = self.main("run", "tech-radar")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"], "output_invalid")
        self.assertIn("output_invalid", err)

    def test_run_of_a_disabled_task_needs_dry_run(self):
        with patch.object(cli, "make_orchestrator", self.fake_orchestrator):
            code, _, err = self.main("run", "jobs")
        self.assertEqual(code, 2)
        self.assertIn("task_disabled", err)

    def test_run_is_refused_while_another_run_holds_the_lock(self):
        with patch.object(cli, "make_orchestrator", self.fake_orchestrator), runner_lock(self.paths):
            code, _, err = self.main("run", "tech-radar")
        self.assertEqual(code, 1)
        self.assertIn("runner_busy", err)

    def test_run_needs_a_vault_root(self):
        self.write_settings()
        code, _, err = self.main("run", "tech-radar", "--dry-run")
        self.assertEqual(code, 2)
        self.assertIn("no Vault root", err)

    def test_run_with_a_prompt_variant(self):
        variant = "Короткий варіант.\n"
        (self.paths.prompts_dir / "tech-radar.v3.3.md").write_text(variant, encoding="utf-8")
        with patch.object(cli, "make_orchestrator", self.fake_orchestrator):
            code, out, err = self.main("run", "tech-radar", "--dry-run", "--prompt", "v3.3")
        self.assertEqual(code, 0, err)
        record = json.loads(out)
        self.assertEqual(record["prompt"], {"variant": "v3.3", "sha256": hashlib.sha256(variant.encode()).hexdigest()})
        self.assertEqual(self.vault.created, [])

    def test_prompt_needs_dry_run(self):
        code, _, err = self.main("run", "tech-radar", "--prompt", "v3.3")
        self.assertEqual(code, 2)
        self.assertIn("--prompt needs --dry-run", err)

    # --- tick and status ----------------------------------------------------------------------------

    def test_tick_runs_due_tasks_once(self):
        with patch.object(cli, "make_orchestrator", self.fake_orchestrator):
            code, out, err = self.main("tick")
            self.assertEqual(code, 0, err)
            first = json.loads(out)
            code, out, _ = self.main("tick")
        self.assertEqual([(run["task"], run["reason"], run["status"]) for run in first["started"]],
                         [("tech-radar", "catch_up", "succeeded")])  # ManualClock: 11:00 Kyiv, slot 09:00
        self.assertEqual(first["skipped"], [{"task": "jobs", "reason": "disabled"}])
        self.assertEqual(json.loads(out)["started"], [])
        self.assertIn({"task": "tech-radar", "reason": "already_done"}, json.loads(out)["skipped"])

    def test_tick_while_busy_skips_everything(self):
        with patch.object(cli, "make_orchestrator", self.fake_orchestrator), runner_lock(self.paths):
            code, out, _ = self.main("tick")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"started": [], "skipped": [
            {"task": "jobs", "reason": "already_running"}, {"task": "tech-radar", "reason": "already_running"},
        ]})

    def test_status_lists_tasks_with_last_run(self):
        with patch.object(cli, "make_orchestrator", self.fake_orchestrator):
            self.main("run", "tech-radar")
        code, out, _ = self.main("status")
        self.assertEqual(code, 0)
        tasks = {task["id"]: task for task in json.loads(out)["tasks"]}
        self.assertEqual(set(tasks), {"jobs", "tech-radar"})
        self.assertEqual(tasks["tech-radar"]["last_run"]["status"], "succeeded")
        self.assertIsNone(tasks["jobs"]["last_run"])
        code, out, _ = self.main("status", "jobs")
        self.assertEqual([task["id"] for task in json.loads(out)["tasks"]], ["jobs"])
        code, _, err = self.main("status", "missing")
        self.assertEqual(code, 2)
        self.assertIn("unknown_task", err)


if __name__ == "__main__":
    unittest.main()
