"""Scheduled runs wait for the search service and the model server instead of using up the slot."""

import contextlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
import threading
import unittest
from unittest.mock import patch

import httpx2
import yaml

from agent_runner import cli
from agent_runner.config import load_config, load_models
from agent_runner.errors import ConfigError
from agent_runner.orchestrator import Orchestrator
from agent_runner.readiness import answers, missing_services
from agent_runner.settings import load_settings
from tests.fakes import FakeModel, FakeSearchTools, FakeVault, ManualClock, answer_json, calls, fixed, search_call, text
from tests.helpers import make_sandbox
from tests.test_capture import MESSAGE, add_voice_task, answer, vault_with_project
from tests.test_server import ServerTestCase

SEARCH = "http://127.0.0.1:9/healthz"
MODEL = "http://127.0.0.1:9/health"


def set_ready_url(paths, url: str = MODEL, profile: str = "local-qwen") -> None:
    data = yaml.safe_load(paths.models_file.read_text(encoding="utf-8"))
    data[profile]["ready_url"] = url
    paths.models_file.write_text(yaml.safe_dump(data), encoding="utf-8")


class ProbeTests(unittest.TestCase):
    def ask(self, handler) -> bool:
        return answers(MODEL, transport=httpx2.MockTransport(handler))

    def test_only_a_2xx_answer_counts(self):
        for status, expected in {200: True, 204: True, 302: False, 401: False, 404: False, 500: False, 503: False}.items():
            with self.subTest(status):
                headers = {"Location": "http://127.0.0.1:9/ok"} if status == 302 else {}
                self.assertIs(self.ask(lambda request: httpx2.Response(status, headers=headers)), expected)

    def test_a_redirect_is_not_followed(self):
        seen = []

        def handler(request):
            seen.append(str(request.url))
            return httpx2.Response(302, headers={"Location": "/ok"}) if len(seen) == 1 else httpx2.Response(200)
        self.assertFalse(self.ask(handler))
        self.assertEqual(seen, [MODEL])

    def test_transport_failures_mean_not_ready(self):
        for error in (httpx2.ConnectError("refused"), httpx2.ConnectTimeout("slow"), httpx2.ReadTimeout("slow"),
                      httpx2.RemoteProtocolError("bad")):
            def handler(request, error=error):
                raise error
            with self.subTest(type(error).__name__):
                self.assertFalse(self.ask(handler))

    def test_a_closed_port_and_a_broken_address(self):
        self.assertFalse(answers(MODEL))
        self.assertFalse(answers("http://[broken/"))

    def test_a_proxy_from_the_environment_cannot_answer_for_the_service(self):
        class Proxy(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass
        proxy = HTTPServer(("127.0.0.1", 0), Proxy)
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        address = f"http://127.0.0.1:{proxy.server_address[1]}"
        self.assertTrue(answers(address))
        with patch.dict(os.environ, {"HTTP_PROXY": address, "http_proxy": address, "ALL_PROXY": address,
                                     "NO_PROXY": "", "no_proxy": ""}):
            self.assertFalse(answers(MODEL))

    def test_every_address_is_asked_once(self):
        asked = []

        def probe(url):
            asked.append(url)
            return url == MODEL
        both = {"search": SEARCH, "model": MODEL}
        self.assertEqual(missing_services([both, {"model": MODEL}, both, {}], probe), [["search"], [], ["search"], []])
        self.assertEqual(sorted(asked), sorted([SEARCH, MODEL]))


class SettingTests(unittest.TestCase):
    def setUp(self):
        self.paths = make_sandbox(self).paths

    def runner(self, line: str = "") -> None:
        self.paths.runner_file.write_text(
            f"knowledge_service:\n  command: [/opt/ks]\nsearch_server:\n  command: /opt/s\n{line}", encoding="utf-8")

    def test_both_addresses_are_optional(self):
        self.runner()
        self.assertIsNone(load_settings(self.paths).search.ready_url)
        self.assertIsNone(load_models(self.paths.models_file)["local-qwen"].ready_url)

    def test_both_addresses_are_read(self):
        self.runner(f"  ready_url: {SEARCH}\n")
        set_ready_url(self.paths)
        self.assertEqual(load_settings(self.paths).search.ready_url, SEARCH)
        self.assertEqual(load_models(self.paths.models_file)["local-qwen"].ready_url, MODEL)

    def test_the_command_line_wires_the_address_of_the_search_service(self):
        self.runner(f"  ready_url: {SEARCH}\n")
        set_ready_url(self.paths)
        config = load_config(self.paths)
        orchestrator = cli.make_orchestrator(self.paths, config, self.paths.config_dir)
        self.assertEqual(orchestrator.services(config.tasks["tech-radar"]), {"search": SEARCH, "model": MODEL})

    def test_bad_addresses_are_refused_without_echo(self):
        login = "user:" + "hunter2"  # joined here, so that secret scanners do not take the line for a real login
        for url in ("127.0.0.1:8888", "file:///etc/passwd", f"http://{login}@127.0.0.1/", "http://127.0.0.1/?key=hunter2"):
            with self.subTest(url):
                self.runner(f"  ready_url: {url}\n")
                with self.assertRaises(ConfigError) as ctx:
                    load_settings(self.paths)
                self.assertNotIn("hunter2", ctx.exception.message)
                set_ready_url(self.paths, url)
                with self.assertRaises(ConfigError) as ctx:
                    load_models(self.paths.models_file)
                self.assertNotIn("hunter2", ctx.exception.message)


class WaitingServerTestCase(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.down = set()
        self.asked = []
        set_ready_url(self.sandbox.paths)

    def probe(self, url):
        self.asked.append(url)
        return url not in self.down

    def factory(self, config):
        orchestrator = super().factory(config)
        orchestrator.search_ready_url = SEARCH
        orchestrator.probe = self.probe
        return orchestrator

    def tick(self) -> dict:
        with contextlib.redirect_stderr(io.StringIO()) as log:
            status, body = self.request("POST", "/tick")
        self.assertEqual(status, 202)
        self.log = log.getvalue()
        return body


class TickTests(WaitingServerTestCase):
    def test_a_slot_survives_many_ticks_without_the_services(self):
        self.down = {SEARCH, MODEL}
        for _ in range(4):  # more than MAX_SLOT_ATTEMPTS
            body = self.tick()
            self.assertEqual(body["started"], [])
            self.assertIn({"task": "tech-radar", "reason": "not_ready", "waiting_for": ["search", "model"]}, body["skipped"])
        self.assertIn("tech-radar waits for search, model", self.log)
        self.assertEqual(self.service.journal.records("tech-radar"), [])
        tasks = {task["id"]: task for task in self.request("GET", "/tasks")[1]["tasks"]}
        self.assertIsNotNone(tasks["tech-radar"]["missed_slot"])
        self.down = {MODEL}
        self.assertIn({"task": "tech-radar", "reason": "not_ready", "waiting_for": ["model"]}, self.tick()["skipped"])
        self.down = set()
        [started] = self.tick()["started"]
        self.assertEqual(started["reason"], "catch_up")
        self.assertEqual(self._wait_run(started["run_id"])["status"], "succeeded")

    def test_nothing_is_asked_when_no_task_is_due(self):
        [started] = self.tick()["started"]
        self._wait_run(started["run_id"])
        self.asked.clear()
        self.assertIn({"task": "tech-radar", "reason": "already_done"}, self.tick()["skipped"])
        self.assertEqual(self.asked, [])

    def test_a_manual_run_is_never_held_back(self):
        self.down = {SEARCH, MODEL}
        status, body = self.request("POST", "/runs", {"task": "tech-radar"})
        self.assertEqual(status, 202)
        self._wait_run(body["run_id"])
        self.assertEqual(self.asked, [])

    def test_a_slow_probe_blocks_nobody_and_two_ticks_start_one_run(self):
        entered, release = threading.Barrier(3, timeout=10), threading.Event()

        def probe(url):
            if url == SEARCH:
                entered.wait()
                release.wait(10)
            return True
        self.probe = probe
        bodies = []
        ticks = [threading.Thread(target=lambda: bodies.append(self.service.tick())) for _ in range(2)]
        for thread in ticks:
            thread.start()
        entered.wait()
        self.assertEqual(self.request("GET", "/runs/r-20261210-0900-none")[0], 404)  # needs the lock
        release.set()
        for thread in ticks:
            thread.join(10)
        started = [run for body in bodies for run in body["started"]]
        self.assertEqual(len(bodies), 2)
        self.assertEqual(len(started), 1)
        self._wait_run(started[0]["run_id"])


    def test_a_run_that_finished_during_the_probe_is_not_repeated(self):
        inner = []

        def probe(url):
            if url == SEARCH and not inner:
                inner.append(None)
                [started] = self.service.tick()["started"]
                self._wait_run(started["run_id"])
            return True
        self.probe = probe
        body = self.tick()
        self.assertEqual(body["started"], [])
        self.assertIn({"task": "tech-radar", "reason": "already_done"}, body["skipped"])
        self.assertEqual(len(self.service.journal.records("tech-radar")), 1)


class IdeaTests(WaitingServerTestCase):
    def setUp(self):
        super().setUp()
        add_voice_task(self.sandbox)
        self.vault = vault_with_project()

    def post(self, **changes):
        body = {"task": "voice", "id": "m-1", "text": MESSAGE, "source": "voice",
                "received_at": "2026-12-10T08:30:00+02:00", "dry_run": False, **changes}
        return self.request("POST", "/ideas", body)

    def test_an_idea_is_not_taken_until_the_model_answers(self):
        self.down = {SEARCH, MODEL}
        status, body = self.post()
        self.assertEqual((status, body["error"], body["waiting_for"]), (409, "not_ready", ["model"]))
        self.assertEqual(self.service.journal.records("voice"), [])
        self.down = {SEARCH}  # an idea needs no search
        self.models = [FakeModel(answer())]
        status, body = self.post()
        self.assertEqual(status, 202)
        self._wait_run(body["run_id"])
        self.down = {MODEL}  # a message that was taken keeps its answer
        self.assertEqual(self.post(), (200, {"run_id": body["run_id"], "status": "succeeded", "dry_run": False}))


    def test_the_same_idea_sent_during_the_probe_is_taken_once(self):
        first = []

        def probe(url):
            if not first:
                first.append(None)
                self.models = [FakeModel(answer())]
                first[0] = self.post()
            return True
        self.probe = probe
        status, body = self.post()
        self.assertEqual(first[0][0], 202)
        self.assertEqual((status, body["run_id"]), (200, first[0][1]["run_id"]))
        self._wait_run(body["run_id"])
        self.assertEqual(len(self.service.journal.records("voice")), 1)


class CliTickTests(unittest.TestCase):
    def test_tick_waits_and_then_runs(self):
        paths = make_sandbox(self).paths
        set_ready_url(paths)
        ready = []

        def factory(paths, config, vault_root):
            model = FakeModel(calls(search_call()), text(answer_json("https://example.org/1-1")))
            return Orchestrator(paths=paths, config=config, vault=FakeVault(), tools_factory=fixed(FakeSearchTools()),
                                model_factory=fixed(model), clock=ManualClock(), search_ready_url=SEARCH,
                                probe=lambda url: url in ready)

        def tick():
            out = io.StringIO()
            with patch.object(cli, "make_orchestrator", factory), contextlib.redirect_stdout(out):
                code = cli.main(["--config-dir", str(paths.config_dir), "--state-dir", str(paths.state_dir), "tick"])
            return code, json.loads(out.getvalue())
        for _ in range(3):
            code, body = tick()
            self.assertEqual((code, body["started"]), (0, []))
            self.assertIn({"task": "tech-radar", "reason": "not_ready", "waiting_for": ["search", "model"]}, body["skipped"])
        ready += [SEARCH, MODEL]
        code, body = tick()
        self.assertEqual((code, [run["status"] for run in body["started"]]), (0, ["succeeded"]))


if __name__ == "__main__":
    unittest.main()
