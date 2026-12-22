"""A7-2: task files with `kind: capture` are loaded apart from the scheduled search tasks."""

import unittest

import yaml

from agent_runner.config import load_capture, load_config, load_tasks
from agent_runner.domain import IdeaProject
from agent_runner.errors import ConfigError
from tests.helpers import EXAMPLES, make_sandbox


class CaptureConfigTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.path = self.sandbox.paths.tasks_dir / "voice.yaml"
        self.data = yaml.safe_load((EXAMPLES / "ideas/tasks/voice.yaml").read_text(encoding="utf-8"))
        (self.sandbox.paths.prompts_dir / "voice.md").write_bytes((EXAMPLES / "ideas/prompts/voice.md").read_bytes())
        self.write()

    def write(self, **changes):
        self.path.write_text(yaml.safe_dump(self.data | changes, allow_unicode=True), encoding="utf-8")

    def refused(self, text: str, **changes):
        self.write(**changes)
        with self.assertRaises(ConfigError) as raised:
            load_config(self.sandbox.paths)
        self.assertIn(text, raised.exception.message)

    def test_the_example_loads_apart_from_the_search_tasks(self):
        config = load_config(self.sandbox.paths)
        self.assertEqual(list(config.tasks), ["jobs", "tech-radar"])
        self.assertEqual(list(load_tasks(self.sandbox.paths.tasks_dir)), ["jobs", "tech-radar"])
        self.assertEqual(list(config.captures), ["voice"])
        task = config.captures["voice"]
        self.assertEqual(task.projects[0], IdeaProject(
            "02_projects/Garden Helper/Garden Helper.md", "Garden Helper", "watering schedule for house plants",
            ("гарден хелпер", "садовий помічник")))
        self.assertEqual(task.folder, "01_ideas/agent-feeds/voice")
        self.assertEqual((task.limits.max_items, task.limits.max_runtime_seconds), (5, 600))
        self.assertFalse(task.enabled)

    def test_without_capture_files_there_are_none(self):
        self.path.unlink()
        self.assertEqual(dict(load_config(self.sandbox.paths).captures), {})

    def test_a_capture_task_cannot_carry_search_or_schedule(self):
        for field, value in (("schedule", "0 9 * * *"), ("tools", ["web_search"]), ("search", {}), ("retention", {"days": 1})):
            with self.subTest(field=field):
                self.refused("Additional properties are not allowed", **{field: value})

    def test_a_search_task_cannot_be_given_a_capture_only_field(self):
        path = self.sandbox.paths.tasks_dir / "jobs.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        path.write_text(yaml.safe_dump(data | {"projects": []}, allow_unicode=True), encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(self.sandbox.paths)

    def test_an_unknown_kind_is_refused(self):
        self.refused("voice.yaml", kind="captur")

    def test_notes_go_only_to_an_agent_folder_of_ideas(self):
        for folder in ("01_ideas", "01_ideas/voice", "00_inbox/agent-feeds/voice", "01_ideas/agent-feeds/../x",
                       "09_archive/agent-feeds/voice"):
            with self.subTest(folder=folder):
                self.refused("/output/folder", output=self.data["output"] | {"folder": folder})

    def test_project_notes_stay_in_the_projects_folder(self):
        for note in ("05_knowledge/x.md", "02_projects/../05_knowledge/x.md", "02_projects/./x.md",
                     "02_projects/a|b.md", "02_projects/a]].md", "02_projects/x.txt", "/02_projects/x.md"):
            with self.subTest(note=note):
                self.write(projects=[{"note": note}])
                with self.assertRaises(ConfigError):
                    load_capture(self.path)

    def test_one_spelling_belongs_to_one_project(self):
        a, b = "02_projects/A/Alpha.md", "02_projects/B/Beta.md"
        self.refused("share a name or an alias", projects=[{"note": a, "aliases": ["бета  два"]},
                                                           {"note": b, "aliases": ["Бета два"]}])
        self.refused("share a name or an alias", projects=[{"note": a}, {"note": "02_projects/C/alpha.md"}])
        self.write(projects=[{"note": a, "aliases": ["alpha"]}])
        self.assertEqual(load_capture(self.path).projects[0].name, "Alpha")

    def test_unknown_model_id_and_timezone_are_refused(self):
        self.refused("unknown model profile", model="missing")
        self.refused("must match the file name", id="other")
        self.refused("unknown timezone", timezone="Mars/Base")
