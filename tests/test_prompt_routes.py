"""A4-10b: the HTTP routes for prompt files, on top of the file layer. No Vault, no network."""

from datetime import datetime
import hashlib
import json
from unittest import mock

from agent_runner.server import MAX_PROMPT_BODY_BYTES
from tests.test_server import TOKEN, ServerTestCase


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class PromptRouteTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.prompts = self.sandbox.paths.prompts_dir
        self.main = self.prompts / "tech-radar.md"

    # helpers

    def write(self, name: str, text: str) -> None:
        (self.prompts / name).write_text(text, encoding="utf-8")

    def names(self) -> list[str]:
        status, body = self.request("GET", "/tasks/tech-radar/prompts")
        self.assertEqual(status, 200)
        return [entry["name"] for entry in body["prompts"]]

    def task_entry(self, task_id: str) -> dict:
        status, body = self.request("GET", "/tasks")
        self.assertEqual(status, 200)
        for entry in body["tasks"]:
            if task_id in entry.values():
                return entry
        self.fail(f"no {task_id} in the task list")

    # listing and reading

    def test_list_prompts(self):
        status, body = self.request("GET", "/tasks/tech-radar/prompts")
        self.assertEqual(status, 200)
        self.assertEqual(body["task"], "tech-radar")
        self.assertEqual(len(body["prompts"]), 1)
        entry = body["prompts"][0]
        self.assertEqual(entry["name"], "main")
        self.assertIsNone(entry["variant"])
        self.assertEqual(entry["file"], "tech-radar.md")
        data = self.main.read_bytes()
        self.assertEqual(entry["sha256"], sha(data))
        self.assertEqual(entry["size"], len(data))
        modified = datetime.fromisoformat(entry["modified_at"])
        self.assertIsNotNone(modified.tzinfo)
        self.assertNotIn("text", entry)

    def test_list_orders_variants(self):
        self.write("tech-radar.v3.3.md", "long\n")
        self.write("tech-radar.short.md", "short\n")
        self.assertEqual(self.names(), ["main", "short", "v3.3"])

    def test_one_prompt(self):
        self.write("tech-radar.v3.3.md", "v3.3 text\n")
        status, body = self.request("GET", "/tasks/tech-radar/prompts/main")
        self.assertEqual(status, 200)
        self.assertEqual(body["prompt"]["name"], "main")
        self.assertEqual(body["prompt"]["text"], self.main.read_text(encoding="utf-8"))
        status, body = self.request("GET", "/tasks/tech-radar/prompts/v3.3")
        self.assertEqual(status, 200)
        self.assertEqual(body["prompt"]["name"], "v3.3")
        self.assertEqual(body["prompt"]["text"], "v3.3 text\n")
        status, body = self.request("GET", "/tasks/tech-radar/prompts/nope")
        self.assertEqual((status, body["error"]), (404, "unknown_prompt"))
        status, body = self.request("GET", "/tasks/tech-radar/prompts/V3")
        self.assertEqual((status, body["error"]), (400, "invalid_request"))

    def test_unknown_and_bad_task(self):
        for method, path, body in (
            ("GET", "/tasks/nope/prompts", None),
            ("GET", "/tasks/nope/prompts/main", None),
            ("PUT", "/tasks/nope/prompts/v9", {"text": "x\n"}),
        ):
            with self.subTest(method=method, path=path):
                status, payload = self.request(method, path, body)
                self.assertEqual(status, 404)
                self.assertEqual(payload["error"], "unknown_task")
        for path in ("/tasks/Bad_Id/prompts", "/tasks/Bad_Id/prompts/main"):
            status, payload = self.request("GET", path)
            self.assertEqual((status, payload["error"]), (400, "invalid_request"))
        status, payload = self.request("PUT", "/tasks/Bad_Id/prompts/v9", {"text": "x\n"})
        self.assertEqual((status, payload["error"]), (400, "invalid_request"))

    # writing

    def test_put_creates(self):
        status, body = self.request("PUT", "/tasks/tech-radar/prompts/v9", {"text": "Text\n"})
        self.assertEqual(status, 201)
        self.assertTrue(body["created"])
        self.assertTrue(body["changed"])
        self.assertEqual(body["prompt"]["text"], "Text\n")
        self.assertEqual((self.prompts / "tech-radar.v9.md").read_text(encoding="utf-8"), "Text\n")
        self.assertIn("v9", self.names())
        self.assertIn("v9", self.task_entry("tech-radar")["prompt_variants"])

    def test_put_replaces_with_base(self):
        self.write("tech-radar.v9.md", "old\n")
        status, body = self.request("PUT", "/tasks/tech-radar/prompts/v9",
                                    {"text": "new\n", "base_sha256": sha(b"old\n")})
        self.assertEqual(status, 200)
        self.assertFalse(body["created"])
        self.assertTrue(body["changed"])
        self.assertEqual((self.prompts / "tech-radar.v9.md").read_text(encoding="utf-8"), "new\n")
        history = self.sandbox.paths.prompt_history_dir / "tech-radar"
        files = list(history.iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_text(encoding="utf-8"), "old\n")

    def test_put_same_text(self):
        self.write("tech-radar.v9.md", "same\n")
        status, body = self.request("PUT", "/tasks/tech-radar/prompts/v9",
                                    {"text": "same\n", "base_sha256": sha(b"same\n")})
        self.assertEqual(status, 200)
        self.assertFalse(body["created"])
        self.assertFalse(body["changed"])
        history = self.sandbox.paths.prompt_history_dir
        self.assertFalse(history.exists() and any(history.rglob("*")))

    def test_put_conflict(self):
        self.write("tech-radar.v9.md", "on disk\n")
        current = sha(b"on disk\n")
        status, body = self.request("PUT", "/tasks/tech-radar/prompts/v9", {"text": "new\n"})
        self.assertEqual((status, body["error"]), (409, "prompt_conflict"))
        self.assertEqual(body["current_sha256"], current)
        status, body = self.request("PUT", "/tasks/tech-radar/prompts/v9",
                                    {"text": "new\n", "base_sha256": sha(b"other\n")})
        self.assertEqual((status, body["error"]), (409, "prompt_conflict"))
        self.assertEqual(body["current_sha256"], current)
        self.assertEqual((self.prompts / "tech-radar.v9.md").read_text(encoding="utf-8"), "on disk\n")

    def test_put_base_on_missing_variant(self):
        status, body = self.request("PUT", "/tasks/tech-radar/prompts/v9",
                                    {"text": "new\n", "base_sha256": sha(b"gone\n")})
        self.assertEqual((status, body["error"]), (409, "prompt_conflict"))
        self.assertIsNone(body["current_sha256"])
        self.assertFalse((self.prompts / "tech-radar.v9.md").exists())

    def test_put_main_is_read_only(self):
        before = self.main.read_bytes()
        status, body = self.request("PUT", "/tasks/tech-radar/prompts/main", {"text": "new\n"})
        self.assertEqual((status, body["error"]), (403, "prompt_read_only"))
        self.assertEqual(self.main.read_bytes(), before)

    def test_bad_bodies(self):
        cases = (
            ({"text": ""}, 422, "prompt_invalid"),
            ({"text": 123}, 422, "prompt_invalid"),
            ({}, 400, "invalid_request"),
            ({"text": "a", "extra": 1}, 400, "invalid_request"),
            ([], 400, "invalid_request"),
            ({"text": "a", "base_sha256": "abc"}, 400, "invalid_request"),
        )
        before = sorted(entry.name for entry in self.prompts.iterdir())
        for body, status, code in cases:
            with self.subTest(body=body):
                got, payload = self.request("PUT", "/tasks/tech-radar/prompts/v9", body)
                self.assertEqual(got, status)
                self.assertEqual(payload["error"], code)
        got, payload = self.request("PUT", "/tasks/tech-radar/prompts/v9", raw=b"")
        self.assertEqual((got, payload["error"]), (400, "invalid_request"))
        self.assertEqual(sorted(entry.name for entry in self.prompts.iterdir()), before)

    def test_body_size_limits(self):
        text = "ї" * 15000
        status, body = self.request("PUT", "/tasks/tech-radar/prompts/v9", {"text": text})
        self.assertEqual(status, 201)
        self.assertEqual((self.prompts / "tech-radar.v9.md").read_bytes(), text.encode("utf-8"))
        status, payload = self.request("PUT", "/tasks/tech-radar/prompts/v9",
                                       raw=b"x" * (MAX_PROMPT_BODY_BYTES + 1))
        self.assertEqual((status, payload["error"]), (400, "invalid_request"))
        status, payload = self.request("POST", "/runs", raw=b"x" * 5000)
        self.assertEqual((status, payload["error"]), (400, "invalid_request"))

    def test_methods_and_query(self):
        self.assertEqual(self.request("DELETE", "/tasks/tech-radar/prompts/v9")[0], 405)
        self.assertEqual(self.request("POST", "/tasks/tech-radar/prompts")[0], 405)
        status, payload = self.request("GET", "/tasks/tech-radar/prompts?x=1")
        self.assertEqual((status, payload["error"]), (400, "invalid_request"))

    def test_token_is_required(self):
        status, payload = self.request("GET", "/tasks/tech-radar/prompts", token=None)
        self.assertEqual((status, payload["error"]), (401, "unauthorized"))
        status, payload = self.request("PUT", "/tasks/tech-radar/prompts/v9", {"text": "x\n"}, token=None)
        self.assertEqual((status, payload["error"]), (401, "unauthorized"))
        self.assertFalse((self.prompts / "tech-radar.v9.md").exists())

    # the variant reaches a run

    def test_dry_run_uses_the_variant(self):
        status, saved = self.request("PUT", "/tasks/tech-radar/prompts/v9", {"text": "Variant text\n"})
        self.assertEqual(status, 201)
        status, body = self.request("POST", "/runs", {"task": "tech-radar", "prompt": "v9"})
        self.assertEqual(status, 202)
        record = self._wait_run(body["run_id"])
        self.assertEqual(record["prompt"]["variant"], "v9")
        self.assertEqual(record["prompt"]["sha256"], saved["prompt"]["sha256"])

    # the file layer failing

    def test_failed_write(self):
        self.write("tech-radar.v9.md", "old\n")
        with mock.patch("os.replace", side_effect=OSError("no")):
            status, payload = self.request("PUT", "/tasks/tech-radar/prompts/v9",
                                           {"text": "new\n", "base_sha256": sha(b"old\n")})
        self.assertEqual((status, payload["error"]), (500, "prompt_write_failed"))
        self.assertEqual((self.prompts / "tech-radar.v9.md").read_text(encoding="utf-8"), "old\n")

    def test_broken_main_prompt(self):
        self.main.write_bytes(b"\xff\xfe")
        status, payload = self.request("GET", "/tasks/tech-radar/prompts")
        self.assertEqual((status, payload["error"]), (500, "prompt_unavailable"))
        self.assertNotIn(str(self.sandbox.paths.config_dir), json.dumps(payload))
