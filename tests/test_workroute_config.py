"""A5-2a: `output.sink` in task files and `workroute.db` in runner.yaml."""

import os
from pathlib import Path
import unittest

import yaml

from agent_runner.config import load_config, load_task
from agent_runner.domain import OutputSpec
from agent_runner.errors import ConfigError
from agent_runner.settings import load_settings
from tests.helpers import make_sandbox

MINIMAL_RUNNER = """\
knowledge_service:
  command: [/opt/ks/bin/python, -m, knowledge_service]
search_server:
  command: /opt/seekrelay/bin/seekrelay-mcp
"""


def _modify_yaml(sandbox, filename, modify_fn):
    path = sandbox.paths.tasks_dir / filename
    with open(path) as f:
        data = yaml.safe_load(f)
    modify_fn(data)
    with open(path, "w") as f:
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)


def _to_workroute(data):
    data["output"]["sink"] = "workroute"
    data["output"]["digest"]["enabled"] = False
    data["retention"] = {"days": None}


def _workroute_with_digest(data):
    _to_workroute(data)
    data["output"]["digest"]["enabled"] = True


def _workroute_with_retention(data):
    _to_workroute(data)
    data["retention"] = {"days": 30, "archive_folder": "09_archive/agent-feeds/jobs"}


def _set_sink(name):
    def modify(data):
        data["output"]["sink"] = name

    return modify


class SinkTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.jobs = self.sandbox.paths.tasks_dir / "jobs.yaml"
        self.radar = self.sandbox.paths.tasks_dir / "tech-radar.yaml"

    def test_examples_default_to_vault(self):
        tasks = load_config(self.sandbox.paths).tasks
        self.assertEqual(tasks["jobs"].output.sink, "vault")
        self.assertEqual(tasks["tech-radar"].output.sink, "vault")

    def test_workroute_task_loads(self):
        _modify_yaml(self.sandbox, "jobs.yaml", _to_workroute)
        task = load_task(self.jobs)
        self.assertEqual(task.output.sink, "workroute")
        self.assertIsNone(task.retention.days)
        self.assertFalse(task.output.digest.enabled)

    def test_workroute_with_digest_refused(self):
        _modify_yaml(self.sandbox, "jobs.yaml", _workroute_with_digest)
        with self.assertRaises(ConfigError) as caught:
            load_task(self.jobs)
        message = str(caught.exception)
        self.assertTrue(message.startswith("jobs.yaml:"), message)
        self.assertIn("output.digest", message)

    def test_workroute_with_retention_refused(self):
        _modify_yaml(self.sandbox, "jobs.yaml", _workroute_with_retention)
        with self.assertRaises(ConfigError) as caught:
            load_task(self.jobs)
        self.assertIn("retention.days", str(caught.exception))

    def test_unknown_sink_refused(self):
        _modify_yaml(self.sandbox, "jobs.yaml", _set_sink("notion"))
        with self.assertRaises(ConfigError):
            load_task(self.jobs)

    def test_explicit_vault_sink_keeps_digest(self):
        _modify_yaml(self.sandbox, "tech-radar.yaml", _set_sink("vault"))
        task = load_task(self.radar)
        self.assertEqual(task.output.sink, "vault")
        self.assertTrue(task.output.digest.enabled)

    def test_output_spec_defaults_to_vault(self):
        spec = OutputSpec(note_type="inbox", status="new", folder="00_inbox/agent-feeds/jobs")
        self.assertEqual(spec.sink, "vault")


class WorkRouteSettingsTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.runner = self.sandbox.paths.runner_file

    def write(self, workroute_block):
        self.runner.write_text(MINIMAL_RUNNER + workroute_block, encoding="utf-8")

    def test_absolute_db(self):
        self.write("workroute:\n  db: /data/work-route.sqlite3\n")
        settings = load_settings(self.sandbox.paths)
        self.assertEqual(settings.workroute_db, Path("/data/work-route.sqlite3"))

    def test_home_is_expanded(self):
        self.write("workroute:\n  db: ~/wr/work-route.sqlite3\n")
        settings = load_settings(self.sandbox.paths)
        self.assertEqual(settings.workroute_db, Path(os.path.expanduser("~/wr/work-route.sqlite3")))

    def test_without_workroute_section(self):
        self.write("")
        self.assertIsNone(load_settings(self.sandbox.paths).workroute_db)

    def test_bad_workroute_refused(self):
        cases = {
            "relative": "workroute:\n  db: wr.sqlite3\n",
            "empty": 'workroute:\n  db: ""\n',
            "empty section": "workroute:\n",
            "missing db": "workroute: {}\n",
            "unknown key": "workroute:\n  db: /x.sqlite3\n  mode: rw\n",
        }
        for name, block in cases.items():
            with self.subTest(name):
                self.write(block)
                with self.assertRaises(ConfigError):
                    load_settings(self.sandbox.paths)

    def test_relative_db_error_hides_the_path(self):
        self.write("workroute:\n  db: wr.sqlite3\n")
        with self.assertRaises(ConfigError) as caught:
            load_settings(self.sandbox.paths)
        self.assertNotIn("wr.sqlite3", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
