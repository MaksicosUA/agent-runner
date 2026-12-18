"""Prompt files: reading a task's prompts with their metadata, and writing variants with history."""

import dataclasses
from datetime import datetime, timezone
import hashlib
import os
import stat
import unittest
from unittest import mock

from agent_runner.config import load_config
from agent_runner.errors import (ConfinementError, InvalidRequest, PromptConflict, PromptInvalid, RunnerError,
                                 UnknownPrompt)
from agent_runner.prompts import (MAX_PROMPT_BYTES, is_variant_name, list_prompt_variants, prompt_file,
                                  prompt_files, write_variant)

from tests.helpers import make_sandbox


NOW = datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc)


class PromptFileTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.paths = self.sandbox.paths
        self.task = load_config(self.paths).tasks["tech-radar"]
        self.prompts = self.paths.prompts_dir
        self.main = self.prompts / "tech-radar.md"
        self.main_bytes = self.main.read_bytes()

    def write(self, name: str, text: str):
        path = self.prompts / name
        path.write_text(text, encoding="utf-8")
        return path

    def write_bytes(self, name: str, data: bytes):
        path = self.prompts / name
        path.write_bytes(data)
        return path

    def listing(self) -> list[str]:
        return sorted(entry.name for entry in self.prompts.iterdir())

    def history(self) -> list[str]:
        folder = self.paths.prompt_history_dir / "tech-radar"
        return sorted(entry.name for entry in folder.iterdir()) if folder.is_dir() else []

    def test_prompt_files_lists_the_main_prompt(self):
        files = prompt_files(self.task, self.paths)
        self.assertEqual(1, len(files))
        main = files[0]
        self.assertIsNone(main.variant)
        self.assertEqual("tech-radar.md", main.file)
        self.assertIsNone(main.text)
        self.assertEqual(hashlib.sha256(self.main_bytes).hexdigest(), main.sha256)
        self.assertEqual(len(self.main_bytes), main.size)
        self.assertIsNotNone(main.modified_at.tzinfo)
        self.assertEqual(timezone.utc, main.modified_at.tzinfo)

    def test_prompt_files_lists_variants_in_name_order(self):
        self.write("tech-radar.v3.3.md", "long\n")
        self.write("tech-radar.short.md", "short\n")
        files = prompt_files(self.task, self.paths)
        self.assertEqual([None, "short", "v3.3"], [entry.variant for entry in files])
        self.assertTrue(all(entry.text is None for entry in files))

    def test_the_main_prompt_is_not_a_variant(self):
        self.write("tech-radar.main.md", "main\n")
        self.assertEqual([None], [entry.variant for entry in prompt_files(self.task, self.paths)])
        self.assertFalse(is_variant_name("main"))
        self.assertTrue(is_variant_name("v3.3"))

    def test_prompt_file_reads_a_variant(self):
        self.write("tech-radar.v3.3.md", "long\n")
        self.assertEqual("long\n", prompt_file(self.task, self.paths, "v3.3").text)
        with self.assertRaises(UnknownPrompt):
            prompt_file(self.task, self.paths, "nope")

    def test_write_variant_creates_a_file(self):
        stored, created = write_variant(self.task, self.paths, "v9", "Text\n", base_sha256=None, now=NOW)
        self.assertTrue(created)
        self.assertEqual("v9", stored.variant)
        self.assertEqual("tech-radar.v9.md", stored.file)
        self.assertEqual("Text\n", stored.text)
        self.assertEqual("Text\n", (self.prompts / "tech-radar.v9.md").read_text(encoding="utf-8"))
        self.assertEqual(0o600, stat.S_IMODE(os.stat(self.prompts / "tech-radar.v9.md").st_mode))
        self.assertFalse(self.paths.prompt_history_dir.exists())
        self.assertIn("v9", list_prompt_variants(self.task, self.paths))

    def test_replacing_keeps_the_previous_version(self):
        write_variant(self.task, self.paths, "v9", "old\n", base_sha256=None, now=NOW)
        base = prompt_file(self.task, self.paths, "v9", with_text=False).sha256
        stored, created = write_variant(self.task, self.paths, "v9", "new\n", base_sha256=base, now=NOW)
        self.assertFalse(created)
        self.assertEqual("new\n", (self.prompts / "tech-radar.v9.md").read_text(encoding="utf-8"))
        history = self.paths.prompt_history_dir / "tech-radar" / "tech-radar.v9.20261217T200000Z.md"
        self.assertEqual("old\n", history.read_text(encoding="utf-8"))
        self.assertEqual(0o600, stat.S_IMODE(os.stat(history).st_mode))
        for folder in (self.paths.prompt_history_dir, self.paths.prompt_history_dir / "tech-radar"):
            self.assertEqual(0o700, stat.S_IMODE(os.stat(folder).st_mode))

    def test_history_names_do_not_collide(self):
        write_variant(self.task, self.paths, "v9", "one\n", base_sha256=None, now=NOW)
        first = prompt_file(self.task, self.paths, "v9", with_text=False).sha256
        write_variant(self.task, self.paths, "v9", "two\n", base_sha256=first, now=NOW)
        second = prompt_file(self.task, self.paths, "v9", with_text=False).sha256
        write_variant(self.task, self.paths, "v9", "three\n", base_sha256=second, now=NOW)
        self.assertEqual(["tech-radar.v9.20261217T200000Z-2.md", "tech-radar.v9.20261217T200000Z.md"],
                         self.history())

    def test_replacing_without_a_base_is_a_conflict(self):
        write_variant(self.task, self.paths, "v9", "old\n", base_sha256=None, now=NOW)
        with self.assertRaises(PromptConflict) as caught:
            write_variant(self.task, self.paths, "v9", "new\n", base_sha256=None, now=NOW)
        self.assertEqual(hashlib.sha256(b"old\n").hexdigest(), caught.exception.current_sha256)
        self.assertEqual("old\n", (self.prompts / "tech-radar.v9.md").read_text(encoding="utf-8"))
        self.assertFalse(self.paths.prompt_history_dir.exists())

    def test_replacing_with_a_stale_base_is_a_conflict(self):
        write_variant(self.task, self.paths, "v9", "old\n", base_sha256=None, now=NOW)
        stale = hashlib.sha256(b"something else\n").hexdigest()
        with self.assertRaises(PromptConflict) as caught:
            write_variant(self.task, self.paths, "v9", "new\n", base_sha256=stale, now=NOW)
        self.assertEqual(hashlib.sha256(b"old\n").hexdigest(), caught.exception.current_sha256)
        self.assertEqual("old\n", (self.prompts / "tech-radar.v9.md").read_text(encoding="utf-8"))
        self.assertFalse(self.paths.prompt_history_dir.exists())

    def test_creating_with_a_base_is_a_conflict(self):
        base = hashlib.sha256(b"old\n").hexdigest()
        with self.assertRaises(PromptConflict) as caught:
            write_variant(self.task, self.paths, "v9", "new\n", base_sha256=base, now=NOW)
        self.assertIsNone(caught.exception.current_sha256)
        self.assertFalse((self.prompts / "tech-radar.v9.md").exists())

    def test_the_same_text_is_not_written(self):
        write_variant(self.task, self.paths, "v9", "same\n", base_sha256=None, now=NOW)
        base = prompt_file(self.task, self.paths, "v9", with_text=False).sha256
        before = os.stat(self.prompts / "tech-radar.v9.md").st_mtime_ns
        stored, created = write_variant(self.task, self.paths, "v9", "same\n", base_sha256=base, now=NOW)
        self.assertFalse(created)
        self.assertEqual("same\n", stored.text)
        self.assertFalse(self.paths.prompt_history_dir.exists())
        self.assertEqual(before, os.stat(self.prompts / "tech-radar.v9.md").st_mtime_ns)

    def test_invalid_variant_names(self):
        before = self.listing()
        for name in ("main", "V3", "../x", "a/b", "", "a" * 33):
            with self.subTest(name=name):
                with self.assertRaises(InvalidRequest):
                    write_variant(self.task, self.paths, name, "text\n", base_sha256=None, now=NOW)
        self.assertEqual(before, self.listing())

    def test_invalid_texts(self):
        before = self.listing()
        for text in (123, "", "  \n", "a\x00b", "x" * (MAX_PROMPT_BYTES + 1)):
            with self.subTest(text=type(text).__name__):
                with self.assertRaises(PromptInvalid):
                    write_variant(self.task, self.paths, "v9", text, base_sha256=None, now=NOW)
        self.assertEqual(before, self.listing())

    def test_a_lone_surrogate_is_refused(self):
        with self.assertRaises(PromptInvalid):
            write_variant(self.task, self.paths, "v9", "a\ud800b", base_sha256=None, now=NOW)

    def test_a_text_of_the_allowed_size_is_stored(self):
        text = "x" * MAX_PROMPT_BYTES
        stored, created = write_variant(self.task, self.paths, "v9", text, base_sha256=None, now=NOW)
        self.assertTrue(created)
        self.assertEqual(MAX_PROMPT_BYTES, stored.size)
        self.assertEqual(text, (self.prompts / "tech-radar.v9.md").read_text(encoding="utf-8"))

    def test_cyrillic_text_is_stored_unchanged(self):
        text = "Привіт, світле\n"
        stored, _ = write_variant(self.task, self.paths, "v9", text, base_sha256=None, now=NOW)
        self.assertEqual(text, stored.text)
        self.assertEqual(text.encode("utf-8"), (self.prompts / "tech-radar.v9.md").read_bytes())

    def test_invalid_base_sha256(self):
        before = self.listing()
        for base in ("abc", hashlib.sha256(b"x").hexdigest().upper(), 7):
            with self.subTest(base=base):
                with self.assertRaises(InvalidRequest):
                    write_variant(self.task, self.paths, "v9", "text\n", base_sha256=base, now=NOW)
        self.assertEqual(before, self.listing())

    def test_a_symlinked_variant_is_refused(self):
        other = self.write("tech-radar.other.md", "other\n")
        (self.prompts / "tech-radar.v9.md").symlink_to(other)
        with self.assertRaises(ConfinementError):
            write_variant(self.task, self.paths, "v9", "new\n", base_sha256=None, now=NOW)
        self.assertEqual("other\n", other.read_text(encoding="utf-8"))

    def test_a_variant_outside_the_prompts_directory_is_refused(self):
        outside = self.paths.config_dir / "outside"
        outside.mkdir()
        task = dataclasses.replace(self.task, prompt="../outside/tech-radar.md")
        with self.assertRaises(ConfinementError):
            write_variant(task, self.paths, "v9", "text\n", base_sha256=None, now=NOW)
        self.assertEqual([], sorted(entry.name for entry in outside.iterdir()))

    def test_the_main_prompt_is_never_written(self):
        write_variant(self.task, self.paths, "v9", "nine\n", base_sha256=None, now=NOW)
        base = prompt_file(self.task, self.paths, "v9", with_text=False).sha256
        write_variant(self.task, self.paths, "v9", "again\n", base_sha256=base, now=NOW)
        write_variant(self.task, self.paths, "short", "short\n", base_sha256=None, now=NOW)
        self.assertEqual(self.main_bytes, self.main.read_bytes())
        self.assertEqual(["short", "v9"], list(list_prompt_variants(self.task, self.paths)))

    def test_a_failed_write_leaves_no_temporary_file(self):
        write_variant(self.task, self.paths, "v9", "old\n", base_sha256=None, now=NOW)
        base = prompt_file(self.task, self.paths, "v9", with_text=False).sha256
        with mock.patch("os.replace", side_effect=OSError("no")):
            with self.assertRaises(RunnerError) as caught:
                write_variant(self.task, self.paths, "v9", "new\n", base_sha256=base, now=NOW)
        self.assertEqual("prompt_write_failed", caught.exception.code)
        self.assertEqual("old\n", (self.prompts / "tech-radar.v9.md").read_text(encoding="utf-8"))
        self.assertEqual([], sorted(entry.name for entry in self.prompts.glob(".tmp-*")))

    def test_a_broken_variant_can_be_replaced(self):
        broken = self.write_bytes("tech-radar.v9.md", b"\xff\xfe\x00broken")
        raw = hashlib.sha256(b"\xff\xfe\x00broken").hexdigest()
        with self.assertRaises(PromptConflict) as caught:
            write_variant(self.task, self.paths, "v9", "new\n", base_sha256=None, now=NOW)
        self.assertEqual(raw, caught.exception.current_sha256)
        stored, created = write_variant(self.task, self.paths, "v9", "new\n", base_sha256=raw, now=NOW)
        self.assertFalse(created)
        self.assertEqual("new\n", stored.text)
        self.assertEqual("new\n", broken.read_text(encoding="utf-8"))
        history = self.paths.prompt_history_dir / "tech-radar" / "tech-radar.v9.20261217T200000Z.md"
        self.assertEqual(b"\xff\xfe\x00broken", history.read_bytes())
