"""A3-12: the HTTP API of `agent-runner serve` (docs/runner-api-contract.md)."""

import hashlib
import http.client
import json
import os
import threading
import unittest

from agent_runner.errors import ConfigError
from agent_runner.journal import runner_lock
from agent_runner.orchestrator import Orchestrator
from agent_runner.server import RunService, create_token, make_server, parse_listen, read_token
from tests.fakes import (
    FakeModel, FakeSearchTools, FakeVault, HangingModel, ManualClock, answer_json, calls, fixed, search_call, text,
)
from tests.helpers import make_sandbox

TOKEN = "t" * 43


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.vault = FakeVault()
        self.models = []          # models for the next runs, in order; default: a good answer
        self.service = RunService(paths=self.sandbox.paths, orchestrator_factory=self.factory, clock=ManualClock())
        self.server = make_server(self.service, host="127.0.0.1", port=0, token=TOKEN.encode(), max_wait=10)
        self.port = self.server.server_address[1]
        self.service.start()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.service.stop()

    def factory(self, config):
        model = self.models.pop(0) if self.models else FakeModel(calls(search_call()), text(answer_json("https://example.org/1-1")))
        return Orchestrator(paths=self.sandbox.paths, config=config, vault=self.vault,
                            tools_factory=fixed(FakeSearchTools()), model_factory=fixed(model), clock=ManualClock())

    def request_with_headers(self, method, path, body=None, *, token=TOKEN, host=None, headers=None, raw=None):
        """Returns (status, parsed JSON body, response headers)."""
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        self.addCleanup(connection.close)
        connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        connection.putheader("Host", host or f"127.0.0.1:{self.port}")
        if token is not None:
            connection.putheader("Authorization", f"Bearer {token}")
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        if data is not None:
            ct = (headers or {}).get("Content-Type", "application/json")
            connection.putheader("Content-Type", ct)
            connection.putheader("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            if name != "Content-Type":
                connection.putheader(name, value)
        connection.endheaders(data)
        response = connection.getresponse()
        payload = response.read()
        return response.status, (json.loads(payload) if payload else None), response.headers

    def request(self, method, path, body=None, *, token=TOKEN, host=None, headers=None, raw=None):
        """Returns (status, parsed JSON body). `body` is JSON-encoded; `raw` sends bytes as they are."""
        status, body, _ = self.request_with_headers(method, path, body, token=token, host=host, headers=headers, raw=raw)
        return status, body

    def _wait_run(self, run_id):
        status, body = self.request("GET", f"/runs/{run_id}?wait=10")
        self.assertEqual(status, 200)
        return body


class SecurityTests(ServerTestCase):
    def test_health_no_token(self):
        status, body = self.request("GET", "/health", token=None)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertIn("version", body)

    def test_tasks_no_token(self):
        status, body = self.request("GET", "/tasks", token=None)
        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "unauthorized")

    def test_tasks_wrong_token(self):
        status, body = self.request("GET", "/tasks", token="x" * 43)
        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "unauthorized")

    def test_tasks_basic_auth(self):
        status, body = self.request("GET", "/tasks", token=None, headers={"Authorization": "Basic dXNlcjpwYXNz"})
        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "unauthorized")

    def test_origin_forbidden(self):
        status, body = self.request("GET", "/health", headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(body["error"], "forbidden_origin")
        status, body = self.request("GET", "/tasks", headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(body["error"], "forbidden_origin")

    def test_host_misdirected(self):
        status, body = self.request("GET", "/health", host="evil.example:80")
        self.assertEqual(status, 421)
        self.assertEqual(body["error"], "misdirected_request")
        status, body = self.request("GET", "/tasks", host="evil.example:80")
        self.assertEqual(status, 421)
        self.assertEqual(body["error"], "misdirected_request")

    def test_no_cors_headers(self):
        status, body, headers = self.request_with_headers("GET", "/health")
        self.assertEqual(status, 200)
        self.assertIsNone(headers.get("Access-Control-Allow-Origin"))
        self.assertIsNone(headers.get("Access-Control-Allow-Methods"))
        self.assertTrue(headers.get("Content-Type", "").startswith("application/json"))

    def test_parse_listen_valid(self):
        self.assertEqual(parse_listen("127.0.0.1:8765"), ("127.0.0.1", 8765))
        self.assertEqual(parse_listen("172.17.0.1:8765"), ("172.17.0.1", 8765))
        self.assertEqual(parse_listen("[::1]:8765"), ("::1", 8765))

    def test_parse_listen_invalid(self):
        for addr in ("0.0.0.0:8765", "[::]:8765", "8.8.8.8:8765", "localhost:8765", "127.0.0.1:0", "127.0.0.1"):
            with self.assertRaises(ConfigError):
                parse_listen(addr)

    def test_read_token_valid(self):
        token_file = self.sandbox.base / "token.txt"
        create_token(token_file)
        result = read_token(token_file)
        self.assertEqual(result, token_file.read_bytes().strip())
        self.assertGreaterEqual(len(result), 43)

    def test_read_token_wrong_mode(self):
        token_file = self.sandbox.base / "token_mode.txt"
        create_token(token_file)
        original_content = token_file.read_text(encoding="ascii").strip()
        os.chmod(token_file, 0o640)
        with self.assertRaises(ConfigError) as ctx:
            read_token(token_file)
        self.assertNotIn(original_content, str(ctx.exception))

    def test_read_token_short(self):
        token_file = self.sandbox.base / "token_short.txt"
        token_file.write_text("abc\n")
        with self.assertRaises(ConfigError):
            read_token(token_file)

    def test_read_token_symlink(self):
        real_file = self.sandbox.base / "token_real.txt"
        create_token(real_file)
        link_file = self.sandbox.base / "token_link.txt"
        link_file.symlink_to(real_file)
        with self.assertRaises(ConfigError):
            read_token(link_file)

    def test_create_token_force(self):
        token_file = self.sandbox.base / "token_force.txt"
        create_token(token_file)
        with self.assertRaises(ConfigError):
            create_token(token_file)
        create_token(token_file, force=True)
        result = read_token(token_file)
        self.assertNotEqual(result, TOKEN.encode())


class RunTests(ServerTestCase):
    def test_get_tasks(self):
        status, body = self.request("GET", "/tasks")
        self.assertEqual(status, 200)
        ids = [t["id"] for t in body["tasks"]]
        self.assertEqual(sorted(ids), ["jobs", "tech-radar"])
        for t in body["tasks"]:
            for key in ("id", "title", "enabled", "schedule", "timezone", "model", "next_slot", "missed_slot", "last_run"):
                self.assertIn(key, t)

    def test_submit_with_a_prompt_variant(self):
        variant = "Короткий варіант.\n"
        (self.sandbox.paths.prompts_dir / "tech-radar.v3.3.md").write_text(variant, encoding="utf-8")
        status, body = self.request("POST", "/runs", {"task": "tech-radar", "prompt": "v3.3"})
        self.assertEqual(status, 202)
        result = self._wait_run(body["run_id"])
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(result["prompt"], {"variant": "v3.3", "sha256": hashlib.sha256(variant.encode()).hexdigest()})

    def test_prompt_variant_errors(self):
        (self.sandbox.paths.prompts_dir / "tech-radar.v3.3.md").write_text("Короткий варіант.\n", encoding="utf-8")
        cases = (
            ({"task": "tech-radar", "prompt": "v3.3", "dry_run": False}, 400, "invalid_request"),
            ({"task": "tech-radar", "prompt": "../x"}, 400, "invalid_request"),
            ({"task": "tech-radar", "prompt": "nope"}, 422, "unknown_prompt"),
            ({"task": "tech-radar", "prompt": 5}, 400, "invalid_request"),
        )
        for body, status, error in cases:
            with self.subTest(body):
                code, payload = self.request("POST", "/runs", body)
                self.assertEqual((code, payload["error"]), (status, error))

    def test_tasks_list_prompt_variants(self):
        (self.sandbox.paths.prompts_dir / "tech-radar.v3.3.md").write_text("Короткий варіант.\n", encoding="utf-8")
        status, body = self.request("GET", "/tasks")
        self.assertEqual(status, 200)
        tasks = {task["id"]: task for task in body["tasks"]}
        self.assertEqual(tasks["tech-radar"]["prompt_variants"], ["v3.3"])
        self.assertEqual(tasks["jobs"]["prompt_variants"], [])

    def test_submit_dry_run(self):
        status, body = self.request("POST", "/runs", {"task": "tech-radar"})
        self.assertEqual(status, 202)
        self.assertEqual(body["status"], "queued")
        self.assertTrue(body["dry_run"])
        run_id = body["run_id"]
        result = self._wait_run(run_id)
        self.assertEqual(result["status"], "succeeded")
        self.assertTrue(result["dry_run"])
        self.assertNotIn("detail", result)
        self.assertEqual(self.vault.created, [])

    def test_submit_not_dry_run(self):
        status, body = self.request("POST", "/runs", {"task": "tech-radar", "dry_run": False})
        self.assertEqual(status, 202)
        run_id = body["run_id"]
        result = self._wait_run(run_id)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(len(self.vault.created), 2)
        self.assertEqual(len(result["notes"]), 1)
        self.assertIsNotNone(result["digest_path"])

    def test_detail_full(self):
        status, body = self.request("POST", "/runs", {"task": "tech-radar"})
        run_id = body["run_id"]
        result = self._wait_run(run_id)
        self.assertEqual(result["status"], "succeeded")
        status, detail = self.request("GET", f"/runs/{run_id}?detail=full")
        self.assertEqual(status, 200)
        self.assertIn("detail", detail)
        self.assertIn("drafts", detail["detail"])
        self.assertEqual(len(detail["detail"]["drafts"]), 2)
        text = json.dumps(detail)
        self.assertNotIn("GOAL-MARKER", text)
        self.assertNotIn(TOKEN, text)

    def test_validation_errors(self):
        # not JSON
        status, _ = self.request("POST", "/runs", raw=b"not json")
        self.assertEqual(status, 400)
        # JSON array
        status, _ = self.request("POST", "/runs", body=[1, 2])
        self.assertEqual(status, 400)
        # unknown field
        status, _ = self.request("POST", "/runs", body={"task": "tech-radar", "x": 1})
        self.assertEqual(status, 400)
        # invalid task name
        status, _ = self.request("POST", "/runs", body={"task": "Tech Radar"})
        self.assertEqual(status, 400)
        # dry_run not bool
        status, _ = self.request("POST", "/runs", body={"task": "tech-radar", "dry_run": "no"})
        self.assertEqual(status, 400)
        # schedule without dry_run false
        status, _ = self.request("POST", "/runs", body={"task": "tech-radar", "reason": "schedule"})
        self.assertEqual(status, 400)
        # if_older_than_h out of range
        status, _ = self.request("POST", "/runs", body={"task": "tech-radar", "if_older_than_h": 0})
        self.assertEqual(status, 400)
        # if_older_than_h not int
        status, _ = self.request("POST", "/runs", body={"task": "tech-radar", "if_older_than_h": True})
        self.assertEqual(status, 400)
        # body too large
        status, body = self.request("POST", "/runs", raw=b'{"task": "tech-radar"' + b" " * 5000 + b"}")
        self.assertEqual((status, body["error"]), (400, "invalid_request"))  # valid JSON, refused for its size only
        # wrong content type
        status, _ = self.request("POST", "/runs", body={"task": "tech-radar"}, headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 400)

    def test_other_errors(self):
        # unknown task
        status, body = self.request("POST", "/runs", {"task": "nonexistent"})
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "unknown_task")
        # unknown model
        status, body = self.request("POST", "/runs", {"task": "tech-radar", "model": "nope"})
        self.assertEqual(status, 422)
        self.assertEqual(body["error"], "unknown_model")
        # disabled task
        status, body = self.request("POST", "/runs", {"task": "jobs", "dry_run": False})
        self.assertEqual(status, 403)
        self.assertEqual(body["error"], "task_disabled")
        # disabled task dry run
        status, body = self.request("POST", "/runs", {"task": "jobs"})
        self.assertEqual(status, 202)
        # unknown run
        status, body = self.request("GET", "/runs/r-20990101-0000-none")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "unknown_run")
        # path traversal
        status, body = self.request("GET", "/runs/../../etc")
        self.assertEqual(status, 404)
        # not found
        status, body = self.request("GET", "/nowhere")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "not_found")
        # method not allowed
        status, body = self.request("DELETE", "/tasks")
        self.assertEqual(status, 405)
        self.assertEqual(body["error"], "method_not_allowed")
        # wait too long
        status, body = self.request("GET", "/runs/r-20261210-1100-tech-radar?wait=11")
        self.assertEqual(status, 400)
        # limit too low
        status, body = self.request("GET", "/runs?limit=0")
        self.assertEqual(status, 400)

    def test_busy(self):
        self.models = [HangingModel()]
        status, body = self.request("POST", "/runs", {"task": "tech-radar"})
        self.assertEqual(status, 202)
        run_id = body["run_id"]
        # runner busy
        status, body = self.request("POST", "/runs", {"task": "jobs"})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "runner_busy")
        self.assertEqual(body["run_id"], run_id)
        # task busy
        status, body = self.request("POST", "/runs", {"task": "tech-radar"})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "task_busy")
        # cancel
        status, body = self.request("POST", f"/runs/{run_id}/cancel")
        self.assertEqual(status, 202)
        result = self._wait_run(run_id)
        self.assertEqual(result["status"], "cancelled")

    def test_cancel_queued_while_locked(self):
        with runner_lock(self.sandbox.paths):
            # runner busy
            status, body = self.request("POST", "/runs", {"task": "tech-radar"})
            self.assertEqual(status, 409)
            self.assertEqual(body["error"], "runner_busy")
            self.assertIsNone(body["run_id"])
            # tick
            status, body = self.request("POST", "/tick")
            self.assertEqual(status, 202)
            tick_run_id = body["started"][0]["run_id"]
            # cancel
            status, body = self.request("POST", f"/runs/{tick_run_id}/cancel")
            self.assertEqual(status, 202)
            result = self._wait_run(tick_run_id)
            self.assertEqual(result["status"], "cancelled")
        self.assertEqual(self.vault.created, [])

    def test_tick(self):
        status, body = self.request("POST", "/tick")
        self.assertEqual(status, 202)
        self.assertEqual(len(body["started"]), 1)
        self.assertEqual(body["started"][0]["task"], "tech-radar")
        self.assertEqual(body["started"][0]["reason"], "catch_up")
        self.assertEqual(len(body["skipped"]), 1)
        self.assertEqual(body["skipped"][0]["task"], "jobs")
        self.assertEqual(body["skipped"][0]["reason"], "disabled")
        # wait for the first run to finish
        run_id = body["started"][0]["run_id"]
        self._wait_run(run_id)
        # second tick
        status, body = self.request("POST", "/tick")
        self.assertEqual(status, 202)
        self.assertEqual(body["started"], [])
        self.assertIn({"task": "tech-radar", "reason": "already_done"}, body["skipped"])
        self.assertIn({"task": "jobs", "reason": "disabled"}, body["skipped"])
        # invalid body
        status, body = self.request("POST", "/tick", body={"a": 1})
        self.assertEqual(status, 400)

    def test_runs_list(self):
        # create three runs
        status, body1 = self.request("POST", "/runs", {"task": "tech-radar"})
        self.assertEqual(status, 202)
        run_id1 = body1["run_id"]
        self._wait_run(run_id1)

        status, body2 = self.request("POST", "/runs", {"task": "jobs", "dry_run": True})
        self.assertEqual(status, 202)
        run_id2 = body2["run_id"]
        self._wait_run(run_id2)

        status, body3 = self.request("POST", "/runs", {"task": "tech-radar"})
        self.assertEqual(status, 202)
        run_id3 = body3["run_id"]
        self._wait_run(run_id3)

        # limit=2
        status, body = self.request("GET", "/runs?limit=2")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["runs"]), 2)
        run_ids = {r["run_id"] for r in body["runs"]}
        self.assertTrue(run_ids.issubset({run_id1, run_id2, run_id3}))
        for r in body["runs"]:
            self.assertNotIn("detail", r)

        # all runs
        status, body = self.request("GET", "/runs")
        self.assertEqual(status, 200)
        run_ids = {r["run_id"] for r in body["runs"]}
        self.assertEqual(run_ids, {run_id1, run_id2, run_id3})

        # task filter
        status, body = self.request("GET", "/runs?task=jobs")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["runs"]), 1)
        self.assertEqual(body["runs"][0]["run_id"], run_id2)

    def test_if_older_than_h_skips_after_a_recent_scheduled_run(self):
        status, body = self.request("POST", "/runs", {"task": "tech-radar", "dry_run": False, "reason": "schedule"})
        self.assertEqual(status, 202)
        scheduled_id = body["run_id"]
        self._wait_run(scheduled_id)
        status, body = self.request("POST", "/runs", {"task": "tech-radar", "if_older_than_h": 24})
        self.assertEqual(status, 200)
        self.assertEqual(body["run_id"], None)
        self.assertEqual(body["status"], "skipped")
        self.assertEqual(body["reason"], "recent_run")
        self.assertEqual(body["last_run_id"], scheduled_id)

    def test_if_older_than_h_runs_after_only_a_manual_run(self):
        self.models = [FakeModel(calls(search_call()), text(answer_json("https://example.org/1-1")))]
        status, body = self.request("POST", "/runs", {"task": "tech-radar", "dry_run": False, "reason": "manual"})
        self.assertEqual(status, 202)
        self._wait_run(body["run_id"])
        status, body = self.request("POST", "/runs", {"task": "tech-radar", "if_older_than_h": 24})
        self.assertEqual(status, 202)

    def test_if_older_than_h_runs_after_a_failed_scheduled_run(self):
        self.models = [FakeModel(text("not json"), text("not json"))]
        status, body = self.request("POST", "/runs", {"task": "tech-radar", "dry_run": False, "reason": "schedule"})
        self.assertEqual(status, 202)
        result = self._wait_run(body["run_id"])
        self.assertEqual(result["status"], "failed")
        status, body = self.request("POST", "/runs", {"task": "tech-radar", "if_older_than_h": 24})
        self.assertEqual(status, 202)
