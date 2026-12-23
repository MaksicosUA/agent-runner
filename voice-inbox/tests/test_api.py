"""The local API over real HTTP."""

import http.client
import json
import threading
import unittest
from unittest import mock

from tests.fakes import START, LostStderr, ServiceCase
from voice_inbox.api import make_server

TOKEN = "t" * 43


class ApiTests(ServiceCase):
    def setUp(self):
        super().setUp()
        server = make_server(self.service, host="127.0.0.1", port=0, token=TOKEN)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]
        self.telegram.message(text="перша ідея")
        self.telegram.voice()
        self.everything()
        self.approve()
        self.send()
        self.telegram.sent.clear()
        self.first, self.second = f"tg-{START + 1}-1", f"tg-{START + 2}-2"

    def ask(self, method, path, body=None, *, raw=None, **headers):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(connection.close)
        data = raw if raw is not None else None if body is None else json.dumps(body).encode()
        send = {"Authorization": f"Bearer {TOKEN}", **({"Content-Type": "application/json"} if data is not None else {}),
                **{name.replace("_", "-"): value for name, value in headers.items()}}
        connection.request(method, path, data, {name: value for name, value in send.items() if value is not None})
        response = connection.getresponse()
        return response.status, json.loads(response.read())

    def step(self, item, step, **body):
        return self.ask("POST", f"/items/{item}/{step}", body)

    def test_the_whole_way_of_an_idea(self):
        status, reply = self.ask("GET", "/pending")
        self.assertEqual(status, 200)
        self.assertEqual(reply["items"][0], {
            "id": self.first, "state": "transcribed", "text": "перша ідея", "source": "text",
            "received_at": "2026-09-21T14:13:21+00:00", "run_id": None})
        self.assertEqual([item["source"] for item in reply["items"]], ["text", "voice"])

        self.assertEqual(self.step(self.first, "sent", run_id="r-1"), (200, {"id": self.first, "state": "sent"}))
        self.assertEqual(self.step(self.first, "sent", run_id="r-1")[0], 200)
        self.assertEqual(self.ask("GET", "/pending")[1]["items"][0]["run_id"], "r-1")
        notes = [{"path": "01_ideas/agent-feeds/voice/2026-12-23 · Кнопка.md", "projects": ["Voxentra"]}]
        for _ in range(2):
            self.assertEqual(self.step(self.first, "done", run_id="r-1", status="succeeded", notes=notes),
                             (200, {"id": self.first, "state": "done"}))
        self.send()
        self.assertEqual(self.telegram.texts, ["Записав: Кнопка · Voxentra"])
        self.assertEqual([item["id"] for item in self.ask("GET", "/pending")[1]["items"]], [self.second])

    def test_a_failed_run_queues_the_text_again(self):
        self.step(self.first, "sent", run_id="r-1")
        self.assertEqual(self.step(self.first, "failed", run_id="r-1", code="model_error"),
                         (200, {"id": self.first, "state": "transcribed"}))
        self.assertEqual([item["id"] for item in self.ask("GET", "/pending")[1]["items"]], [self.second])

    def test_another_run_cannot_take_over(self):
        self.step(self.first, "sent", run_id="r-1")
        good = {"status": "succeeded", "notes": [{"path": "a.md"}]}
        for step, body in (("sent", {}), ("done", good), ("failed", {"code": "x"})):
            self.assertEqual(self.step(self.first, step, run_id="r-2", **body)[0], 409, step)
        self.assertEqual(self.store.get(self.first).run_id, "r-1")
        self.step(self.first, "done", run_id="r-1", **good)
        self.assertEqual(self.step(self.first, "failed", run_id="r-1", code="x")[0], 409)

    def test_health_shows_numbers_only(self):
        status, reply = self.ask("GET", "/health")
        self.assertEqual((status, reply["status"]), (200, "ok"))
        self.assertEqual(reply["queue"], {"received": 0, "transcribed": 2, "sent": 0, "done": 0, "failed": 0})
        self.assertEqual((reply["replies_waiting"], reply["last_poll_seconds_ago"], reply["last_error"]), (0, 0, None))
        self.assertNotIn("ідея", json.dumps(reply, ensure_ascii=False))

    def test_guards(self):
        for expected, headers in (
            (401, {"Authorization": None}), (401, {"Authorization": "Bearer wrong"}),
            (401, {"Authorization": f"Basic {TOKEN}"}), (403, {"Origin": "http://127.0.0.1"}),
            (421, {"Host": "evil.example"}), (421, {"Host": f"localhost:{self.port}"}),
        ):
            for path in ("/health", "/pending", "/other"):
                with self.subTest(headers=headers, path=path):
                    status, reply = self.ask("GET", path, **headers)
                    self.assertEqual(status, expected)
                    self.assertNotIn("items", reply)

    def test_a_refusal_is_answered_without_a_journal(self):
        with mock.patch("sys.stderr", LostStderr()):
            self.assertEqual(self.ask("GET", "/health", Authorization=None)[0], 401)
            self.store.close()
            self.assertEqual(self.ask("GET", "/pending"), (500, {
                "error": "internal_error", "message": "internal error; see the service log"}))

    def test_wrong_requests(self):
        done = f"/items/{self.first}/done"
        good = {"run_id": "r-1", "status": "succeeded", "notes": [{"path": "a.md"}]}
        for expected, method, path, body in (
            (404, "GET", "/", None), (404, "GET", "/items", None), (404, "POST", f"/items/{self.first}/other", {}),
            (405, "POST", "/pending", {}), (405, "GET", done, None), (400, "GET", "/pending?limit=5", None),
            (404, "POST", "/items/tg-9-9/sent", {"run_id": "r-1"}), (404, "POST", "/items/..%2f/sent", {"run_id": "r-1"}),
            (400, "POST", f"/items/{self.first}/sent", {}), (400, "POST", f"/items/{self.first}/sent", {"run_id": "a b"}),
            (400, "POST", f"/items/{self.first}/sent", {"run_id": "r-1", "x": 1}),
            (400, "POST", f"/items/{self.first}/failed", {"run_id": "r-1", "code": "Текст помилки"}),
            (400, "POST", done, []), (400, "POST", done, {**good, "status": "failed"}), (400, "POST", done, {**good, "x": 1}),
            (400, "POST", done, {**good, "notes": []}), (400, "POST", done, {**good, "notes": ["a.md"]}),
            (400, "POST", done, {**good, "notes": [{"path": "a\nb"}]}), (400, "POST", done, {**good, "notes": [{"path": ""}]}),
            (400, "POST", done, {**good, "notes": [{"path": "a", "projects": "x"}]}),
            (400, "POST", done, {**good, "notes": [{"path": "a", "projects": [5]}]}),
            (400, "POST", done, {**good, "notes": [{"path": "a"}] * 21}),
        ):
            with self.subTest(method=method, path=path, body=body):
                self.assertEqual(self.ask(method, path, body)[0], expected)
        for raw, headers in ((b"{", {}), (b"\xff", {}), (b"{}", {"Content_Type": "text/plain"}),
                             (json.dumps(good).encode() + b" " * 16 * 1024, {})):
            self.assertEqual(self.ask("POST", done, raw=raw, **headers)[0], 400)
        self.assertEqual(self.store.get(self.first).state, "transcribed")


if __name__ == "__main__":
    unittest.main()
