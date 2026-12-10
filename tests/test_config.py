import os
import unittest
from pathlib import Path
import yaml

from agent_runner.config import load_config, load_task, load_tasks, load_models
from agent_runner.domain import ToolName, RetentionSpec
from agent_runner.errors import ConfigError
from tests.helpers import make_sandbox


def _modify_yaml(sandbox, filename, modify_fn):
    path = sandbox.paths.tasks_dir / filename
    with open(path) as f:
        data = yaml.safe_load(f)
    modify_fn(data)
    with open(path, "w") as f:
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)


class ConfigTests(unittest.TestCase):
    def test_load_config_returns_sorted_mappings(self):
        sandbox = make_sandbox(self)
        cfg = load_config(sandbox.paths)
        self.assertEqual(list(cfg.tasks.keys()), ["jobs", "tech-radar"])
        self.assertEqual(list(cfg.models.keys()), ["claude", "local-qwen"])

    def test_tech_radar_fields(self):
        sandbox = make_sandbox(self)
        cfg = load_config(sandbox.paths)
        t = cfg.tasks["tech-radar"]
        self.assertEqual(t.limits.max_items, 5)
        self.assertEqual(t.limits.min_items, 3)
        self.assertEqual(t.tools, frozenset({ToolName.WEB_SEARCH, ToolName.WEB_EXTRACT}))
        self.assertEqual(t.search.exclude_domains, ("pinterest.com",))
        self.assertTrue(t.output.digest.enabled)
        self.assertIsNone(t.retention.days)
        self.assertEqual(t.prompt, "../prompts/tech-radar.md")
        self.assertEqual(t.timezone, "Europe/Kyiv")

    def test_jobs_fields(self):
        sandbox = make_sandbox(self)
        cfg = load_config(sandbox.paths)
        j = cfg.tasks["jobs"]
        self.assertEqual(j.retention, RetentionSpec(30, "09_archive/agent-feeds/jobs"))
        self.assertEqual(j.dedupe.keys, ("url", "fact:company_title"))
        self.assertFalse(j.enabled)

    def test_missing_timezone_and_limits_defaults(self):
        sandbox = make_sandbox(self)
        _modify_yaml(sandbox, "tech-radar.yaml", lambda d: d.pop("timezone", None))
        _modify_yaml(sandbox, "tech-radar.yaml", lambda d: d["limits"].pop("max_turns", None))
        _modify_yaml(sandbox, "tech-radar.yaml", lambda d: d["limits"].pop("max_runtime_seconds", None))
        cfg = load_config(sandbox.paths)
        t = cfg.tasks["tech-radar"]
        self.assertEqual(t.timezone, "Europe/Kyiv")
        self.assertEqual(t.limits.max_turns, 20)
        self.assertEqual(t.limits.max_runtime_seconds, 900)

    def test_model_profiles(self):
        sandbox = make_sandbox(self)
        cfg = load_config(sandbox.paths)
        local = cfg.models["local-qwen"]
        self.assertEqual(local.provider, "openai-compatible")
        self.assertEqual(local.model, "synthetic-model")
        self.assertEqual(local.base_url, "http://127.0.0.1:9/v1")
        self.assertEqual(local.structured_output, "json_schema")
        self.assertEqual(local.max_output_tokens, 4096)
        self.assertIsNone(local.api_key_env)

        claude = cfg.models["claude"]
        self.assertEqual(claude.provider, "anthropic")
        self.assertEqual(claude.model, "claude-sonnet-5-5")
        self.assertIsNone(claude.base_url)
        self.assertEqual(claude.api_key_env, "PKAMS_AGENT_RUNNER_TEST_UNSET_KEY")

    def test_config_errors(self):
        def id_differs(d):
            d["id"] = "different-id"

        def unknown_timezone(d):
            d["timezone"] = "Mars/Base"

        def min_gt_max(d):
            d["limits"]["min_items"] = 10

        def web_extract_no_extracts(d):
            d["limits"]["max_extracts"] = 0

        def shared_domain(d):
            d["search"]["include_domains"] = ["pinterest.com"]

        def retention_null_with_folder(d):
            d["retention"] = {"days": None, "archive_folder": "09_archive/agent-feeds/tech-radar"}

        def retention_wrong_folder(d):
            d["retention"] = {"days": 30, "archive_folder": "09_archive/agent-feeds/other"}

        def schema_folder(d):
            d["output"]["folder"] = "04_research/tech-radar"

        def extra_key(d):
            d["extra"] = 1

        def bad_schedule(d):
            d["schedule"] = "61 9 * * *"

        cases = [
            ("id differs", id_differs, "must match the file name"),
            ("unknown timezone", unknown_timezone, "unknown timezone"),
            ("min > max", min_gt_max, "min_items"),
            ("web_extract without extracts", web_extract_no_extracts, "max_extracts"),
            ("shared domain", shared_domain, "must not share"),
            ("retention null with folder", retention_null_with_folder, "must be absent"),
            ("retention wrong folder", retention_wrong_folder, "must equal 09_archive/agent-feeds/tech-radar"),
            ("schema folder", schema_folder, "/output/folder"),
            ("extra key", extra_key, "extra"),
            ("bad schedule", bad_schedule, "invalid schedule"),
        ]
        for name, modify, expected in cases:
            with self.subTest(name):
                sandbox = make_sandbox(self)
                _modify_yaml(sandbox, "tech-radar.yaml", modify)
                with self.assertRaises(ConfigError) as ctx:
                    load_config(sandbox.paths)
                msg = ctx.exception.args[0]
                self.assertTrue(msg.startswith("tech-radar.yaml: "), msg)
                self.assertIn(expected, msg, msg)

    def test_duplicate_key(self):
        sandbox = make_sandbox(self)
        path = sandbox.paths.tasks_dir / "tech-radar.yaml"
        path.write_text("title: A\ntitle: B\n")
        with self.assertRaises(ConfigError) as ctx:
            load_task(path)
        self.assertIn("duplicate key", ctx.exception.args[0])

    def test_invalid_yaml_size_and_encoding(self):
        sandbox = make_sandbox(self)
        path = sandbox.paths.tasks_dir / "tech-radar.yaml"

        path.write_text('"id: [unclosed\n')
        with self.assertRaises(ConfigError):
            load_task(path)

        path.write_text("- a\n- b\n")
        with self.assertRaises(ConfigError):
            load_task(path)

        path.write_text("x: " + "a" * (64 * 1024 + 1))
        with self.assertRaises(ConfigError):
            load_task(path)

        path.write_bytes(b"\xff\xfe")
        with self.assertRaises(ConfigError):
            load_task(path)

    def test_secret_not_in_error(self):
        sandbox = make_sandbox(self)
        path = sandbox.paths.tasks_dir / "tech-radar.yaml"
        path.write_text("secret-marker: [\n")
        with self.assertRaises(ConfigError) as ctx:
            load_task(path)
        self.assertNotIn("secret-marker", ctx.exception.args[0])
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(ctx.exception.__suppress_context__)

    def test_unknown_model_profile(self):
        sandbox = make_sandbox(self)
        _modify_yaml(sandbox, "tech-radar.yaml", lambda d: d.update({"model": "missing-profile"}))
        with self.assertRaises(ConfigError) as ctx:
            load_config(sandbox.paths)
        self.assertIn("unknown model profile", ctx.exception.args[0])

    def test_models_yaml_api_key_rejected(self):
        sandbox = make_sandbox(self)
        path = sandbox.paths.models_file
        data = yaml.safe_load(path.read_text())
        data["local-qwen"]["api_key"] = "secret"
        with open(path, "w") as f:
            yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)
        with self.assertRaises(ConfigError):
            load_models(path)

    def test_schema_errors_never_echo_values(self):
        secret = "sk-ant-SYNTHETIC-SECRET-0123456789"
        cases = {
            "key pasted into api_key_env": ("claude", "api_key_env", secret),
            "key in base_url query": ("local-qwen", "base_url", f"http://127.0.0.1:9/v1?key={secret}"),
            "key as model name": ("local-qwen", "model", f"bad {secret}"),
        }
        for label, (profile, field, value) in cases.items():
            with self.subTest(label):
                sandbox = make_sandbox(self)
                path = sandbox.paths.models_file
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
                data[profile][field] = value
                path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
                with self.assertRaises(ConfigError) as ctx:
                    load_models(path)
                message = ctx.exception.args[0]
                self.assertIn(f"/{profile}/{field}", message)
                self.assertNotIn(secret, message)

    def test_task_schema_error_names_the_field_not_the_value(self):
        sandbox = make_sandbox(self)
        _modify_yaml(sandbox, "tech-radar.yaml", lambda d: d.update({"title": "private-marker " * 10}))
        with self.assertRaises(ConfigError) as ctx:
            load_config(sandbox.paths)
        message = ctx.exception.args[0]
        self.assertIn("/title: value violates maxLength 80", message)
        self.assertNotIn("private-marker", message)

    def test_unreadable_file_is_a_config_error(self):
        sandbox = make_sandbox(self)
        path = sandbox.paths.models_file
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        if os.access(path, os.R_OK):
            self.skipTest("running with privileges that ignore file modes")
        with self.assertRaises(ConfigError) as ctx:
            load_models(path)
        self.assertIn("cannot read file (PermissionError)", ctx.exception.args[0])

    def test_load_tasks_ignores_non_yaml(self):
        sandbox = make_sandbox(self)
        (sandbox.paths.tasks_dir / "notes.txt").write_text("x")
        (sandbox.paths.tasks_dir / "draft.yml").write_text("x")
        (sandbox.paths.tasks_dir / ".hidden.yaml").write_text("x")
        cfg = load_config(sandbox.paths)
        self.assertEqual(list(cfg.tasks.keys()), ["jobs", "tech-radar"])

    def test_missing_tasks_dir_and_models_file(self):
        with self.assertRaises(ConfigError):
            load_tasks(Path("/nonexistent/tasks"))
        with self.assertRaises(ConfigError):
            load_models(Path("/nonexistent/models.yaml"))

    def test_runner_config_tasks_immutable(self):
        sandbox = make_sandbox(self)
        cfg = load_config(sandbox.paths)
        with self.assertRaises(TypeError):
            cfg.tasks["new"] = "value"
