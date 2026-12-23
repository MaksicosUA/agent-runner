"""The commands: setting up the bot, pairing by code, looking at the queue, and one real service process."""

import contextlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest import mock

from tests.fakes import OWNER, START, STRANGER, FakeTelegram, wait_until
from tests.test_speech import write_ogg
from voice_inbox import cli, messages
from voice_inbox.config import ConfigError, default_paths, read_api_token, read_bot_token, read_chat_id, write_private
from voice_inbox.store import NewItem, Reply, Store
from voice_inbox.telegram import TelegramError

HERE = Path(__file__).resolve().parent
TOKEN = "123456789:" + "S" * 35


FORMAT_1 = """
CREATE TABLE items (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    message_id INTEGER NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('voice', 'text')),
    state TEXT NOT NULL CHECK (state IN ('received', 'transcribed', 'sent', 'done', 'failed')),
    received_at INTEGER NOT NULL,
    file_id TEXT,
    text TEXT,
    run_id TEXT,
    speech_attempts INTEGER NOT NULL DEFAULT 0,
    run_attempts INTEGER NOT NULL DEFAULT 0,
    not_before REAL NOT NULL DEFAULT 0,
    error TEXT,
    done_at REAL
);
CREATE TABLE outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('message', 'reaction')),
    message_id INTEGER,
    text TEXT NOT NULL
);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
PRAGMA user_version = 1;
"""


class CliCase(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.paths = default_paths(str(self.folder / "config"), str(self.folder / "data"))
        self.telegram = FakeTelegram()
        self.telegram.get_me = lambda: "my_ideas_bot"
        patch = mock.patch.object(cli, "Telegram", return_value=self.telegram)
        self.made = patch.start()
        self.addCleanup(patch.stop)

    def run_cli(self, *arguments):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--config-dir", str(self.paths.config_dir), "--data-dir", str(self.paths.data_dir), *arguments])
        shown = out.getvalue() + err.getvalue()
        self.assertNotIn(TOKEN, shown)
        self.assertNotIn(str(OWNER), shown)
        return code, shown


class SetupTests(CliCase):
    def set_token(self, typed, *arguments):
        with mock.patch("getpass.getpass", return_value=typed):
            return self.run_cli("set-token", *arguments)

    def test_the_token_is_checked_then_saved(self):
        code, shown = self.set_token(f" {TOKEN}\n")
        self.assertEqual((code, read_bot_token(self.paths)), (0, TOKEN))
        self.assertIn("@my_ideas_bot", shown)
        self.assertEqual(self.set_token(TOKEN)[0], 2)
        self.assertEqual(self.set_token(TOKEN, "--force")[0], 0)

    def test_a_wrong_token_is_not_saved(self):
        self.assertEqual(self.set_token("hello")[0], 2)
        self.telegram.get_me = mock.Mock(side_effect=TelegramError("unauthorized"))
        self.assertEqual(self.set_token(TOKEN)[0], 2)
        self.assertFalse(self.paths.bot_token.exists())

    def test_the_api_token_is_not_shown(self):
        code, shown = self.run_cli("api-token")
        token = read_api_token(self.paths)
        self.assertEqual(code, 0)
        self.assertNotIn(token, shown)
        self.assertEqual(self.run_cli("api-token")[0], 2)
        self.assertEqual(read_api_token(self.paths), token)

    def pair(self, *arguments, code=12345678):
        write_private(self.paths.bot_token, TOKEN, replace=True)
        with mock.patch("secrets.randbelow", return_value=code):
            return self.run_cli("pair", *arguments)

    def test_only_the_chat_with_the_code_is_paired(self):
        self.telegram.message(text="/start")
        self.telegram.message(text="87654321", sender=STRANGER)
        self.telegram.message(text="12345678", sender=STRANGER, chat=-5, chat_type="group")
        self.telegram.message(text=" 12345678 ")
        code, shown = self.pair()
        self.assertEqual((code, read_chat_id(self.paths)), (0, OWNER))
        self.assertIn("12345678", shown)
        self.assertEqual(self.telegram.updates, [], "the code must not become an idea")
        self.assertEqual([chat for chat, _, _ in self.telegram.sent], [OWNER])
        self.assertEqual(self.pair()[0], 2, "a second pairing needs --force")

    def test_messages_after_the_code_are_kept(self):
        self.telegram.message(text="00000042")
        self.telegram.message(text="вже ідея")
        self.assertEqual(self.pair(code=42)[0], 0)
        self.assertEqual([update["message"]["text"] for update in self.telegram.updates], ["вже ідея"])

    def test_guessing_and_waiting_end(self):
        for _ in range(cli.PAIR_MAX_WRONG):
            self.telegram.message(text="11111111", sender=STRANGER)
        self.telegram.message(text="12345678", sender=STRANGER)
        self.assertEqual(self.pair()[0], 2)
        self.assertFalse(self.paths.chat_id.exists())
        clock = iter(range(0, 100_000, 100))
        with self.assertRaises(ConfigError):
            cli.find_owner(FakeTelegram(), "12345678", clock=lambda: next(clock))

    def test_pairing_refuses_to_run_beside_the_service(self):
        with cli._only_one(self.paths):
            code, shown = self.pair()
        self.assertEqual(code, 2)
        self.assertIn("already running", shown)


class QueueTests(CliCase):
    def setUp(self):
        super().setUp()
        self.paths.data_dir.mkdir()
        store = Store(self.paths.database)
        store.accept(1, NewItem("tg-1-1", 1, START, file_id="f"))
        store.accept(2, NewItem("tg-1-2", 2, START, text="таємна думка"))
        store.failed("tg-1-1", "speech_failed", [])
        store.close()

    def test_status_shows_no_text(self):
        code, shown = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertEqual(shown.splitlines(), [
            "received=0 transcribed=1 sent=0 done=0 failed=1 replies=0", "tg-1-1 voice speech_failed",
            "tg-1-2 text waiting for your decision"])

    def test_retry_and_drop(self):
        self.assertEqual(self.run_cli("drop", "tg-9-9")[0], 2)
        self.assertEqual(self.run_cli("retry", "tg-9-9")[0], 2)
        self.assertEqual(self.run_cli("retry", "tg-1-1"), (0, "1 queued again\n"))
        self.assertEqual(self.run_cli("retry"), (0, "0 queued again\n"))

    def test_a_waiting_text_can_be_deleted(self):
        self.assertEqual(self.run_cli("drop", "tg-1-2")[0], 0)
        self.assertEqual(self.run_cli("status")[1].splitlines()[0],
                         "received=0 transcribed=0 sent=0 done=0 failed=1 replies=0")

    def test_an_idea_somebody_works_on_cannot_be_deleted(self):
        store = Store(self.paths.database)
        store._set("tg-1-2", approved=1)
        self.assertIn("tg-1-2 text waiting for the runner", self.run_cli("status")[1])
        store.sent("tg-1-2", "r-1")
        store.accept(3, NewItem("tg-1-3", 3, START, file_id="g"))
        store.close()
        for item_id in ("tg-1-2", "tg-1-3"):
            code, shown = self.run_cli("drop", item_id)
            self.assertEqual(code, 2, item_id)
            self.assertIn("while it is transcribed or a run has it", shown)
        self.assertNotIn("waiting", self.run_cli("status")[1])

    def test_the_queue_of_the_version_without_buttons_is_taken_over(self):
        old = self.folder / "old.sqlite3"
        database = sqlite3.connect(old)
        database.executescript(FORMAT_1)
        for number, (state, run) in enumerate((("transcribed", None), ("transcribed", "r-1"), ("sent", "r-2"),
                                               ("done", "r-3"), ("received", None)), 1):
            database.execute("INSERT INTO items (id, message_id, source, state, received_at, text, run_id) "
                             "VALUES (?, ?, 'text', ?, 1, 'думка', ?)", (f"tg-1-{number}", number, state, run))
        database.execute("INSERT INTO outbox (kind, message_id, text) VALUES ('message', 1, 'стара відповідь')")
        database.commit()
        database.close()
        for _ in range(2):  # the second start finds the new format
            store = Store(old)
            self.assertEqual([item.id for item in store.undecided()], ["tg-1-1"])
            self.assertEqual([item.id for item in store.pending(9, 10)], ["tg-1-2", "tg-1-3"])
            self.assertEqual(store.next_reply(), Reply("стара відповідь", 1, seq=1))
            self.assertEqual([row[0] for row in store._rows("SELECT text FROM outbox ORDER BY seq")],
                             ["стара відповідь", messages.UPGRADED], "one reminder, not one per start")
            self.assertEqual(len(store.ids()), 5)
            store.close()
        store = Store(old)
        store.accept(5, None, [Reply("нова", 2, "mark")])
        store.close()

    def test_an_old_queue_without_open_ideas_brings_no_reminder(self):
        old = self.folder / "old.sqlite3"
        database = sqlite3.connect(old)
        database.executescript(FORMAT_1)
        database.execute("INSERT INTO items (id, message_id, source, state, received_at, text, run_id) "
                         "VALUES ('tg-1-1', 1, 'text', 'sent', 1, 'думка', 'r-1')")
        database.commit()
        database.close()
        store = Store(old)
        self.addCleanup(store.close)
        self.assertEqual(store.replies_waiting(), 0)

    def test_an_unknown_queue_format_is_refused(self):
        store = Store(self.paths.database)
        store._db.execute("PRAGMA user_version = 9")
        store.close()
        with self.assertRaises(RuntimeError):
            Store(self.paths.database)

    def test_the_queue_file_is_private(self):
        self.assertEqual(self.paths.database.stat().st_mode & 0o077, 0)


class CheckTests(CliCase):
    def test_check_names_what_is_missing(self):
        self.assertEqual(self.run_cli("check")[0], 2)
        model = self.folder / "model.gguf"
        self.paths.config_dir.mkdir()
        self.paths.config_file.write_text(f'model = "{model}"\nmodel_sha256 = "{"0" * 64}"\n')
        code, shown = self.run_cli("check")
        self.assertEqual(code, 2)
        for name in ("bot-token", "chat-id", "api-token", "cannot read the speech model"):
            self.assertIn(name, shown)
        model.write_text("not the model")
        self.assertIn("does not match model_sha256", self.run_cli("check")[1])

    def test_a_complete_setup(self):
        model = self.folder / "model.gguf"
        model.write_text("x")
        write_private(self.paths.bot_token, TOKEN)
        write_private(self.paths.chat_id, str(OWNER))
        write_private(self.paths.api_token, "t" * 43)
        self.paths.config_file.write_text(f'model = "{model}"\n')
        self.assertEqual(self.run_cli("check")[0], 0)


RUN_SERVICE = """
import http.client, signal, sys
from voice_inbox import cli, telegram
signal.signal(signal.SIGINT, signal.default_int_handler)  # a test run in the background starts with Ctrl-C ignored
port = int(sys.argv.pop(1))
real = telegram.Telegram
cli.Telegram = lambda token: real(token, connect=lambda timeout: http.client.HTTPConnection("127.0.0.1", port, timeout=timeout))
raise SystemExit(cli.main())
"""


class ProcessTests(unittest.TestCase):
    """The real service, its real child process with a fake engine, and Telegram as a local HTTP server."""

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.paths = default_paths(str(self.folder / "config"), str(self.folder / "data"))
        write_private(self.paths.bot_token, TOKEN)
        write_private(self.paths.chat_id, str(OWNER))
        write_private(self.paths.api_token, "t" * 43)
        self.model = self.folder / "model"
        audio = self.folder / "voice.ogg"
        write_ogg(audio, 1)
        self.telegram = telegram = FakeTelegram()
        telegram.files["file-1"] = audio.read_bytes()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                method = self.path.rsplit("/", 1)[1]
                result = True
                if method == "getUpdates":
                    result = telegram.get_updates(body.get("offset"), timeout=0)
                    if not result:
                        threading.Event().wait(0.05)
                elif method == "getFile":
                    result = {"file_path": f"voice/{body['file_id']}"}
                elif method == "sendMessage":
                    telegram.send_message(body["chat_id"], body["text"], buttons=[
                        (button["text"], button["callback_data"])
                        for button in body.get("reply_markup", {}).get("inline_keyboard", [[]])[0]])
                elif method == "answerCallbackQuery":
                    telegram.answer_button(body["callback_query_id"], body["text"])
                elif method == "editMessageReplyMarkup":
                    telegram.set_buttons(body["chat_id"], body["message_id"], [
                        (button["text"], button["callback_data"]) for button in body["reply_markup"]["inline_keyboard"][0]])
                elif method == "setMessageReaction":
                    telegram.react(body["chat_id"], body["message_id"], body["reaction"][0]["emoji"])
                self.answer(json.dumps({"ok": True, "result": result}).encode())

            def do_GET(self):
                self.answer(telegram.files[self.path.rsplit("/", 1)[1]])

            def answer(self, data):
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        server.handle_error = lambda *_: None  # the killed service hangs up in the middle
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.telegram_port = server.server_address[1]
        with http.client.socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.paths.config_file.write_text(f'model = "{self.model}"\nlisten = "127.0.0.1:{self.port}"\n')

    def start(self, order, *, prefix=()):
        self.model.write_text(order, encoding="utf-8")
        path = os.pathsep.join([str(HERE / "fake_engine"), str(HERE.parent / "src")])
        self.log = (self.folder / "log").open("a+")
        self.addCleanup(self.log.close)
        process = subprocess.Popen(
            [*prefix, sys.executable, "-c", RUN_SERVICE, str(self.telegram_port), "--config-dir", str(self.paths.config_dir),
             "--data-dir", str(self.paths.data_dir), "serve"],
            env={**os.environ, "PYTHONPATH": path}, stderr=self.log, stdout=self.log, start_new_session=True)
        self.addCleanup(self.kill, process)
        return process

    def children(self, process):
        found = subprocess.run(["pgrep", "-P", str(process.pid)], capture_output=True, text=True, check=False)
        return [int(pid) for pid in found.stdout.split()]

    def kill(self, process):
        """A power cut: like systemd, it leaves no child behind."""
        children = self.children(process)
        if process.poll() is None:
            process.kill()
        process.wait()
        for pid in children:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

    def ask(self, method, path, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, None if body is None else json.dumps(body),
                               {"Authorization": "Bearer " + "t" * 43, "Content-Type": "application/json"})
            return json.loads(connection.getresponse().read())
        finally:
            connection.close()

    def attempts(self):
        if not self.paths.database.exists():
            return 0
        store = Store(self.paths.database)
        try:
            return store.get(f"tg-{START + 1}-1").speech_attempts if store.ids() else 0
        finally:
            store.close()

    def test_an_idea_survives_a_kill_in_the_middle_and_is_written_once(self):
        self.telegram.voice()
        process = self.start("hang")
        # The attempt is counted a moment before the child starts, so wait for both.
        self.assertTrue(wait_until(lambda: self.attempts() == 1 and self.children(process), 15))
        self.kill(process)
        process = self.start("echo")
        self.assertTrue(wait_until(lambda: self.telegram.sent, 15))
        self.assertEqual(self.telegram.texts, ["Прийняв. Розпізнав так:\n\n1.0 s, 2 threads, None"])
        self.assertEqual(self.ask("GET", "/pending")["items"], [])
        self.telegram.press(self.telegram.buttons[0][1][0][1])
        self.assertTrue(wait_until(lambda: self.telegram.marks))
        (item,) = self.ask("GET", "/pending")["items"]
        self.ask("POST", f"/items/{item['id']}/sent", {"run_id": "r-1"})
        self.ask("POST", f"/items/{item['id']}/done",
                 {"run_id": "r-1", "status": "succeeded", "notes": [{"path": "2026-12-23 · Назва.md"}]})
        self.assertTrue(wait_until(lambda: len(self.telegram.sent) == 2))
        self.assertEqual(self.telegram.texts[1], "Записав: Назва")

        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(timeout=15), 0)
        self.log.seek(0)
        log = self.log.read()
        for secret in (TOKEN, "S" * 10, str(OWNER), "1.0 s, 2", "Traceback"):
            self.assertNotIn(secret, log)

    def test_a_service_under_nohup_outlives_its_terminal(self):
        process = self.start("echo", prefix=("nohup",))
        self.assertTrue(wait_until(lambda: self.telegram.offsets, 15), "the service is up")
        os.killpg(process.pid, signal.SIGHUP)
        with self.assertRaises(subprocess.TimeoutExpired):
            process.wait(timeout=2)  # an orderly stop takes about half a second
        self.telegram.voice()
        self.assertTrue(wait_until(lambda: self.telegram.sent, 15))

    def test_no_way_to_stop_the_service_counts_as_an_attempt(self):
        """systemd signals the service alone (KillMode=mixed), a terminal signals the whole group."""
        self.telegram.voice()
        for number, whole_group in ((signal.SIGTERM, False), (signal.SIGINT, True), (signal.SIGHUP, True)):
            with self.subTest(signal=number.name):
                process = self.start("hang")
                self.assertTrue(wait_until(lambda: self.attempts() == 1 and self.children(process), 15))
                children = self.children(process)
                if whole_group:
                    os.killpg(process.pid, number)
                else:
                    process.send_signal(number)
                self.assertEqual(process.wait(timeout=15), 0)
                self.assertEqual(self.attempts(), 0, "a stop is not an attempt")
                self.assertTrue(wait_until(lambda: not any(Path(f"/proc/{pid}").exists() for pid in children)),
                                "the child must not outlive the service")


if __name__ == "__main__":
    unittest.main()
