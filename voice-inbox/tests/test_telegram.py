"""The Bot API client against a real HTTP server on the loopback address."""

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import traceback
import unittest
from unittest import mock

from voice_inbox import telegram
from voice_inbox.telegram import Telegram, TelegramError

TOKEN = "123456789:" + "S" * 35


class TelegramTests(unittest.TestCase):
    def setUp(self):
        case = self
        self.requests = []
        self.reply = (200, {"ok": True, "result": True})
        self.file = (200, b"OggS data", None)

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                case.requests.append((self.path, body))
                status, reply = case.reply(self.path) if callable(case.reply) else case.reply
                self.answer(status, reply if isinstance(reply, bytes) else json.dumps(reply).encode())

            def do_GET(self):
                case.requests.append((self.path, None))
                self.answer(*case.file)

            def answer(self, status, data, length=None):
                self.send_response(status)
                self.send_header("Content-Length", str(len(data) if length is None else length))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]
        self.bot = Telegram(TOKEN, connect=lambda timeout: http.client.HTTPConnection("127.0.0.1", self.port, timeout=5))
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.target = Path(folder.name) / "a.ogg"

    def fails(self, call, *args, **kwargs):
        with self.assertRaises(TelegramError) as raised:
            call(*args, **kwargs)
        shown = "".join(traceback.format_exception(raised.exception)) + repr(self.bot)
        self.assertNotIn(TOKEN, shown)
        self.assertNotIn("S" * 10, shown)
        return raised.exception

    def test_get_updates_asks_for_messages_and_buttons_only(self):
        self.reply = (200, {"ok": True, "result": [{"update_id": 1}, "junk"]})
        self.assertEqual(self.bot.get_updates(None, timeout=0), [{"update_id": 1}])
        self.bot.get_updates(7, timeout=3)
        first, second = (body for _, body in self.requests)
        self.assertNotIn("offset", first)
        self.assertEqual((second["offset"], second["timeout"], second["allowed_updates"]),
                         (7, 3, ["message", "callback_query"]))

    def test_messages_are_plain_text(self):
        self.bot.send_message(1001, "<b>[x](y)</b>", reply_to=5)
        path, body = self.requests[0]
        self.assertEqual(path, f"/bot{TOKEN}/sendMessage")
        self.assertEqual((body["chat_id"], body["text"]), (1001, "<b>[x](y)</b>"))
        self.assertNotIn("parse_mode", body)
        self.assertEqual(body["reply_parameters"], {"message_id": 5, "allow_sending_without_reply": True})
        self.assertNotIn("reply_markup", body)
        self.bot.react(1001, 5, "👀")
        self.assertEqual(self.requests[1][1]["reaction"], [{"type": "emoji", "emoji": "👀"}])

    def test_buttons(self):
        self.bot.send_message(1001, "текст", buttons=[("Так", "ok:tg-1-2"), ("Ні", "no:tg-1-2")])
        self.bot.set_buttons(1001, 7, [("Готово", "-")])
        self.bot.answer_button("q-1", "Віддано")
        sent, marked, answered = self.requests
        self.assertEqual(sent[1]["reply_markup"], {"inline_keyboard": [[
            {"text": "Так", "callback_data": "ok:tg-1-2"}, {"text": "Ні", "callback_data": "no:tg-1-2"}]]})
        self.assertEqual(marked, (f"/bot{TOKEN}/editMessageReplyMarkup", {
            "chat_id": 1001, "message_id": 7, "reply_markup": {"inline_keyboard": [[{"text": "Готово", "callback_data": "-"}]]}}))
        self.assertEqual(answered, (f"/bot{TOKEN}/answerCallbackQuery", {"callback_query_id": "q-1", "text": "Віддано"}))

    def test_every_answer_has_a_kind_and_hides_the_token(self):
        for status, reply, kind, temporary in (
            (401, {"ok": False}, "unauthorized", True), (404, {"ok": False}, "unauthorized", True),
            (409, {"ok": False}, "conflict", True), (400, {"ok": False}, "rejected", False),
            (403, {"ok": False}, "rejected", False), (500, b"oops", "server", True), (502, b"", "server", True),
            (200, b"not json", "server", True), (200, {"ok": False}, "server", True), (302, b"", "server", True),
        ):
            with self.subTest(status=status, reply=reply):
                self.reply = (status, reply)
                error = self.fails(self.bot.send_message, 1, "x")
                self.assertEqual((error.kind, error.temporary), (kind, temporary))

    def test_rate_limit_says_how_long_to_wait(self):
        for parameters, seconds in (({"retry_after": 17}, 17), ({"retry_after": 10**9}, 3600), (None, 5)):
            self.reply = (429, {"ok": False, "parameters": parameters})
            error = self.fails(self.bot.send_message, 1, "x")
            self.assertEqual((error.kind, error.retry_after), ("rate_limited", seconds))

    def test_no_connection(self):
        self.port = 1
        self.assertEqual(self.fails(self.bot.get_me).kind, "network")
        self.assertEqual(self.fails(self.bot.get_updates, None, timeout=0).kind, "network")

    def test_download(self):
        self.reply = (200, {"ok": True, "result": {"file_path": "voice/file_1.oga", "file_size": 9}})
        self.bot.download("abc", self.target)
        self.assertEqual(self.target.read_bytes(), b"OggS data")
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.requests[1][0], f"/file/bot{TOKEN}/voice/file_1.oga")

    def test_a_broken_download_leaves_no_file(self):
        good = {"file_path": "voice/file_1.oga"}
        for info, file, kind in (
            (good, (200, b"half", 100), "network"),
            (good, (404, b"", None), "rejected"),
            (good, (500, b"", None), "server"),
            (good, (200, b"x" * 101, None), "file_too_large"),
            ({**good, "file_size": 101}, (200, b"x", None), "file_too_large"),
            ({"file_path": "../../bot/getMe"}, (200, b"x", None), "server"),
            ({"file_path": "/etc/passwd"}, (200, b"x", None), "server"),
            ({"file_path": "voice/a b\r\nX: y"}, (200, b"x", None), "server"),
            ({}, (200, b"x", None), "server"),
        ):
            with self.subTest(info=info, kind=kind):
                self.reply, self.file = (200, {"ok": True, "result": info}), file
                limit, telegram.MAX_FILE_BYTES = telegram.MAX_FILE_BYTES, 100
                try:
                    self.assertEqual(self.fails(self.bot.download, "abc", self.target).kind, kind)
                finally:
                    telegram.MAX_FILE_BYTES = limit
                self.assertEqual(list(self.target.parent.iterdir()), [])

    def test_a_connection_lost_before_the_file(self):
        self.reply = (200, {"ok": True, "result": {"file_path": "voice/file_1.oga"}})
        for broken in (OSError("lost"), http.client.HTTPException(f"/file/bot{TOKEN}/voice/file_1.oga")):
            connections = iter([http.client.HTTPConnection("127.0.0.1", self.port, timeout=5),
                                mock.Mock(**{"request.side_effect": broken})])
            self.bot._connect = lambda timeout: next(connections)
            self.assertEqual(self.fails(self.bot.download, "abc", self.target).kind, "network")

    def test_a_disk_error_is_not_a_network_error(self):
        self.reply = (200, {"ok": True, "result": {"file_path": "voice/file_1.oga"}})
        with self.assertRaises(FileNotFoundError):
            self.bot.download("abc", self.target.parent / "missing" / "a.ogg")

    def test_the_real_address_uses_tls(self):
        connection = telegram._connect(5)
        self.assertIsInstance(connection, http.client.HTTPSConnection)
        self.assertEqual((connection.host, connection.port), ("api.telegram.org", 443))
        self.assertTrue(connection._context.check_hostname)


if __name__ == "__main__":
    unittest.main()
