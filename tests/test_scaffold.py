"""A3-0: the package skeleton, packaged schemas, path resolution and the synthetic sandbox."""

import contextlib
import dataclasses
import io
from pathlib import Path
import tomllib
import unittest

from jsonschema import Draft202012Validator
import yaml

from agent_runner import __version__
from agent_runner.cli import HANDLERS, build_parser, main
from agent_runner.domain import Limits, RunStatus, SkillsProfile, Skill
from agent_runner.errors import ConfigError
from agent_runner.paths import APP_NAME, ENV_CONFIG_DIR, ENV_STATE_DIR, RunnerPaths
from agent_runner.schemas import (
    CAPTURE_TASK_SCHEMA, IDEA_OUTPUT_SCHEMA,
    AGENT_OUTPUT_SCHEMA,
    MODELS_SCHEMA,
    PROFILE_SCHEMA,
    RUNNER_SCHEMA,
    TASK_SCHEMA,
    load_schema,
)

from tests.helpers import EXAMPLES, FIXTURES, PROFILE_PATH, PROJECT_ROOT, VAULT_FOLDERS, make_sandbox


SPEC_EXAMPLE_OUTPUT = {
    "items": [
        {
            "title": "LangGraph Platform 1.0",
            "summary": "Що це і що нового, щонайменше двадцять символів.",
            "relevance": "Чому це варто знати саме вам, теж досить довго.",
            "skills_match": ["Python", "RAG"],
            "skills_gap": ["Kubernetes"],
            "facts": {"kind": "framework", "license": "MIT"},
            "sources": [{"url": "https://example.org/post", "title": "Release notes", "published_at": "2026-12-05"}],
            "tags": ["agents"],
        }
    ],
    "run_notes": "Що не вдалося знайти або перевірити.",
}


class PackageTests(unittest.TestCase):
    def test_version_matches_pyproject(self):
        project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertEqual(project["version"], __version__)

    def test_mcp_is_a_hard_dependency(self):
        project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertIn("mcp==2.3.0", project["dependencies"])
        self.assertNotIn("optional-dependencies", project)

    def test_value_objects_are_frozen(self):
        limits = Limits(max_items=5, max_searches=10)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            limits.max_items = 6  # type: ignore[misc]
        profile = SkillsProfile(skills=(Skill("Python", "senior"), Skill("RAG", "middle")), goals="", search_constraints="")
        self.assertEqual(profile.skill_names(), frozenset({"Python", "RAG"}))
        self.assertEqual(RunStatus("partial"), RunStatus.PARTIAL)


class CliTests(unittest.TestCase):
    def test_help_lists_every_command(self):
        text = build_parser().format_help()
        for command in ("validate", "run", "idea", "tick", "check-postings", "status", "report", "serve", "token"):
            self.assertIn(command, text)
        self.assertEqual(set(HANDLERS), {"validate", "run", "idea", "tick", "check-postings", "status", "report", "serve", "token"})

    def test_version_flag(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as raised:
            main(["--version"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn(__version__, out.getvalue())

    def test_serve_without_a_token_fails_cleanly(self):
        sandbox = make_sandbox(self)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = main(["--config-dir", str(sandbox.paths.config_dir), "--state-dir", str(sandbox.paths.state_dir), "serve"])
        self.assertEqual(code, 2)
        self.assertIn("token file not found", err.getvalue())

    def test_relative_config_dir_is_a_config_error(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = main(["--config-dir", "relative/config", "validate"])
        self.assertEqual(code, 2)
        self.assertIn("config_invalid", err.getvalue())

    def test_missing_command_is_a_usage_error(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            main([])
        self.assertEqual(raised.exception.code, 2)


class SchemaTests(unittest.TestCase):
    def test_packaged_schemas_are_valid_draft_2020_12(self):
        for name in (TASK_SCHEMA, AGENT_OUTPUT_SCHEMA, MODELS_SCHEMA, RUNNER_SCHEMA, PROFILE_SCHEMA,
                     CAPTURE_TASK_SCHEMA, IDEA_OUTPUT_SCHEMA):
            with self.subTest(name=name):
                Draft202012Validator.check_schema(load_schema(name))

    def test_unknown_schema_name_is_rejected(self):
        for name in ("../pyproject.toml", "missing.json", ""):
            with self.subTest(name=name), self.assertRaises(ValueError):
                load_schema(name)

    def test_load_returns_independent_copies(self):
        first = load_schema(TASK_SCHEMA)
        first["title"] = "changed"
        self.assertNotEqual(load_schema(TASK_SCHEMA)["title"], "changed")

    def test_example_tasks_match_the_task_schema(self):
        validator = Draft202012Validator(load_schema(TASK_SCHEMA))
        tasks = sorted((EXAMPLES / "tasks").glob("*.yaml"))
        self.assertEqual([task.name for task in tasks], ["jobs.yaml", "tech-radar.yaml"])
        for path in tasks:
            with self.subTest(task=path.name):
                document = yaml.safe_load(path.read_text(encoding="utf-8"))
                errors = [error.message for error in validator.iter_errors(document)]
                self.assertEqual(errors, [])

    def test_task_schema_rejects_a_folder_outside_agent_feeds(self):
        document = yaml.safe_load((EXAMPLES / "tasks" / "tech-radar.yaml").read_text(encoding="utf-8"))
        document["output"]["folder"] = "04_research/tech-radar"
        self.assertFalse(Draft202012Validator(load_schema(TASK_SCHEMA)).is_valid(document))

    def test_spec_example_matches_the_agent_output_schema(self):
        validator = Draft202012Validator(load_schema(AGENT_OUTPUT_SCHEMA))
        self.assertEqual([error.message for error in validator.iter_errors(SPEC_EXAMPLE_OUTPUT)], [])
        broken = {**SPEC_EXAMPLE_OUTPUT, "extra": True}
        self.assertFalse(validator.is_valid(broken))


    def test_models_fixture_matches_the_models_schema(self):
        validator = Draft202012Validator(load_schema(MODELS_SCHEMA))
        models = yaml.safe_load((FIXTURES / "models.yaml").read_text(encoding="utf-8"))
        self.assertEqual([error.message for error in validator.iter_errors(models)], [])

    def test_models_schema_rejects_unsafe_profiles(self):
        validator = Draft202012Validator(load_schema(MODELS_SCHEMA))
        local = {"provider": "openai-compatible", "base_url": "http://127.0.0.1:8342/v1", "model": "qwen"}
        cloud = {"provider": "anthropic", "model": "claude-sonnet-5-5", "api_key_env": "ANTHROPIC_API_KEY"}
        cases = {
            "inline key": {"m": {**cloud, "api_key": "sk-secret"}},
            "anthropic with base_url": {"m": {**cloud, "base_url": "https://proxy.example.org"}},
            "anthropic without key env": {"m": {"provider": "anthropic", "model": "claude-sonnet-5-5"}},
            "openai without base_url": {"m": {"provider": "openai-compatible", "model": "qwen"}},
            "base_url with query": {"m": {**local, "base_url": "http://127.0.0.1:8342/v1?key=x"}},
            "unknown provider": {"m": {**local, "provider": "other"}},
            "bad profile name": {"Bad_Name": local},
            "empty file": {},
        }
        for label, document in cases.items():
            with self.subTest(case=label):
                self.assertFalse(validator.is_valid(document))
        self.assertTrue(validator.is_valid({"local": local, "claude": cloud}))


class PathTests(unittest.TestCase):
    def test_explicit_arguments_win(self):
        paths = RunnerPaths.resolve(
            config_dir=Path("/c"), state_dir=Path("/s"),
            environ={ENV_CONFIG_DIR: "/env-c", ENV_STATE_DIR: "/env-s", "HOME": "/home/u"},
        )
        self.assertEqual((paths.config_dir, paths.state_dir), (Path("/c"), Path("/s")))

    def test_environment_override_beats_xdg(self):
        paths = RunnerPaths.resolve(environ={
            ENV_CONFIG_DIR: "/env-c", ENV_STATE_DIR: "/env-s",
            "XDG_CONFIG_HOME": "/xdg-c", "XDG_STATE_HOME": "/xdg-s", "HOME": "/home/u",
        })
        self.assertEqual((paths.config_dir, paths.state_dir), (Path("/env-c"), Path("/env-s")))

    def test_xdg_then_home_defaults(self):
        xdg = RunnerPaths.resolve(environ={"XDG_CONFIG_HOME": "/xdg-c", "XDG_STATE_HOME": "/xdg-s", "HOME": "/home/u"})
        self.assertEqual(xdg.config_dir, Path("/xdg-c") / APP_NAME)
        self.assertEqual(xdg.state_dir, Path("/xdg-s") / APP_NAME)
        home = RunnerPaths.resolve(environ={"HOME": "/home/u"})
        self.assertEqual(home.config_dir, Path("/home/u/.config") / APP_NAME)
        self.assertEqual(home.state_dir, Path("/home/u/.local/state") / APP_NAME)

    def test_relative_xdg_is_ignored(self):
        paths = RunnerPaths.resolve(environ={"XDG_CONFIG_HOME": "relative", "XDG_STATE_HOME": "", "HOME": "/home/u"})
        self.assertEqual(paths.config_dir, Path("/home/u/.config") / APP_NAME)
        self.assertEqual(paths.state_dir, Path("/home/u/.local/state") / APP_NAME)

    def test_relative_override_is_rejected(self):
        with self.assertRaises(ConfigError):
            RunnerPaths.resolve(environ={ENV_STATE_DIR: "state", "HOME": "/home/u"})

    def test_derived_paths(self):
        paths = RunnerPaths(config_dir=Path("/c"), state_dir=Path("/s"))
        self.assertEqual(paths.tasks_dir, Path("/c/tasks"))
        self.assertEqual(paths.prompts_dir, Path("/c/prompts"))
        self.assertEqual(paths.models_file, Path("/c/models.yaml"))
        self.assertEqual(paths.token_file, Path("/c/api-token"))
        self.assertEqual(paths.runs_dir, Path("/s/runs"))
        self.assertEqual(paths.locks_dir, Path("/s/locks"))
        self.assertEqual(paths.dedupe_log, Path("/s/dedupe.jsonl"))


class SandboxTests(unittest.TestCase):
    def test_sandbox_layout(self):
        sandbox = make_sandbox(self)
        self.assertEqual(sandbox.vault_root.parent, sandbox.obsidian_root)
        self.assertTrue((sandbox.vault_root / PROFILE_PATH).is_file())
        for folder in VAULT_FOLDERS:
            self.assertTrue((sandbox.vault_root / folder).is_dir(), folder)
        self.assertTrue((sandbox.paths.tasks_dir / "tech-radar.yaml").is_file())
        self.assertTrue((sandbox.paths.prompts_dir / "tech-radar.md").is_file())
        self.assertTrue(sandbox.paths.models_file.is_file())
        self.assertEqual(list(sandbox.paths.state_dir.iterdir()), [])

    def test_sandbox_is_outside_the_project_tree(self):
        sandbox = make_sandbox(self)
        self.assertFalse(sandbox.base.resolve().is_relative_to(PROJECT_ROOT))

    def test_example_prompt_paths_resolve_into_the_sandbox_prompts(self):
        sandbox = make_sandbox(self)
        for task_file in sandbox.paths.tasks_dir.glob("*.yaml"):
            with self.subTest(task=task_file.name):
                prompt = yaml.safe_load(task_file.read_text(encoding="utf-8"))["prompt"]
                resolved = (task_file.parent / prompt).resolve()
                self.assertTrue(resolved.is_file())
                self.assertEqual(resolved.parent, sandbox.paths.prompts_dir.resolve())

    def test_models_fixture_holds_no_secrets(self):
        sandbox = make_sandbox(self)
        models = yaml.safe_load(sandbox.paths.models_file.read_text(encoding="utf-8"))
        self.assertEqual(set(models), {"local-qwen", "claude"})
        for profile in models.values():
            self.assertNotIn("api_key", profile)


if __name__ == "__main__":
    unittest.main()
