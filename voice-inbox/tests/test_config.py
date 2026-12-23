"""Settings and private files."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from voice_inbox.config import (
    API_TOKEN, BOT_TOKEN, CHAT_ID, ConfigError, default_paths, load_settings, parse_listen, parse_settings,
    read_private, write_private,
)

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "123456789:" + "A" * 35


class SettingsTests(unittest.TestCase):
    def test_the_example_is_valid(self):
        settings = load_settings(ROOT / "config.example.toml")
        self.assertTrue(settings.model.is_absolute())
        self.assertEqual(settings.vocabulary, ("сік релей", "воксентра"))
        self.assertEqual((settings.threads, settings.keep_days, settings.max_voice_seconds), (2, 7, 600))

    def test_wrong_values_are_refused(self):
        good = {"model": "/models/a.gguf"}
        parse_settings(good)
        for wrong in (
            {}, {"model": "relative.gguf"}, {"model": 5}, {**good, "modell": 1}, {**good, "threads": 0},
            {**good, "threads": True}, {**good, "keep_days": 1.5}, {**good, "max_voice_seconds": 3601},
            {**good, "preview_chars": 4000}, {**good, "vocabulary": "one"}, {**good, "vocabulary": [""]},
            {**good, "vocabulary": ["a\nb"]}, {**good, "vocabulary": ["x"] * 201}, {**good, "model_sha256": "ABC"},
            {**good, "listen": "0.0.0.0:8770"},
        ):
            with self.subTest(wrong=wrong), self.assertRaises(ConfigError):
                parse_settings(wrong)

    def test_only_loopback(self):
        self.assertEqual(parse_listen("127.0.0.1:8770"), ("127.0.0.1", 8770))
        for wrong in ("0.0.0.0:1", "172.17.0.1:8770", "localhost:8770", "127.0.0.1", "127.0.0.1:0", "127.0.0.1:70000",
                      "127.0.0.1:+80", "[::1]:80", "", None):
            with self.subTest(wrong=wrong), self.assertRaises(ConfigError):
                parse_listen(wrong)

    def test_missing_and_broken_files(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "config.toml"
            with self.assertRaises(ConfigError):
                load_settings(path)
            path.write_text("model = ")
            with self.assertRaises(ConfigError):
                load_settings(path)

    def test_default_folders(self):
        paths = default_paths()
        self.assertEqual(paths.config_file, Path.home() / ".config/voice-inbox/config.toml")
        self.assertEqual(paths.database, Path.home() / ".local/share/voice-inbox/queue.sqlite3")


class PrivateFileTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "config" / "bot-token"

    def read(self, pattern=BOT_TOKEN):
        return read_private(self.path, pattern, "do something")

    def test_round_trip_with_mode_600(self):
        write_private(self.path, TOKEN)
        self.assertEqual(self.read(), TOKEN)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual([path.name for path in self.path.parent.iterdir()], ["bot-token"])

    def test_an_existing_file_is_replaced_only_on_demand(self):
        write_private(self.path, TOKEN)
        with self.assertRaises(ConfigError):
            write_private(self.path, "other")
        self.assertEqual(self.read(), TOKEN)
        write_private(self.path, TOKEN + "B", replace=True)
        self.assertEqual(self.read(), TOKEN + "B")

    def test_wide_rights_links_and_wrong_values_are_refused_without_showing_the_value(self):
        with self.assertRaises(ConfigError):
            self.read()
        write_private(self.path, TOKEN)
        os.chmod(self.path, 0o640)
        with self.assertRaises(ConfigError) as raised:
            self.read()
        self.assertNotIn(TOKEN, str(raised.exception))
        os.chmod(self.path, 0o600)
        with self.assertRaises(ConfigError) as raised:
            self.read(CHAT_ID)
        self.assertNotIn(TOKEN, str(raised.exception))
        real = self.path.with_name("real")
        self.path.rename(real)
        self.path.symlink_to(real)
        with self.assertRaises(ConfigError):
            self.read()

    def test_patterns(self):
        self.assertTrue(CHAT_ID.fullmatch("1001"))
        for wrong in ("-1001", "0", "01", "1 2", ""):
            self.assertIsNone(CHAT_ID.fullmatch(wrong))
        for wrong in ("123:short", TOKEN + "/../x", TOKEN + " x", "a" + TOKEN):
            self.assertIsNone(BOT_TOKEN.fullmatch(wrong))
        self.assertIsNone(API_TOKEN.fullmatch("short"))


if __name__ == "__main__":
    unittest.main()
