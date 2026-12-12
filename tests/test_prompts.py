"""A3-2: prompt paths are confined to <config>/prompts after resolving symlinks."""

import dataclasses
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from agent_runner import prompts
from agent_runner.config import load_config
from agent_runner.errors import ConfigError, ConfinementError, UnknownPrompt
from agent_runner.prompts import MAX_PROMPT_BYTES, list_prompt_variants, read_prompt, resolve_prompt_path

from tests.helpers import make_sandbox


class PromptTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.paths = self.sandbox.paths
        self.config = load_config(self.paths)
        self.task = self.config.tasks["tech-radar"]
        self.prompts_dir = self.paths.prompts_dir

    def with_prompt(self, raw: str):
        return dataclasses.replace(self.task, prompt=raw)

    def write_prompt(self, name: str, data: bytes) -> Path:
        path = self.prompts_dir / name
        path.write_bytes(data)
        return path

    # --- accepted -----------------------------------------------------------------------------------

    def test_example_tasks_read_their_prompts(self):
        for task in self.config.tasks.values():
            with self.subTest(task=task.id):
                path = resolve_prompt_path(task, self.paths)
                self.assertEqual(path, (self.prompts_dir / f"{task.id}.md").resolve())
                expected = (self.prompts_dir / f"{task.id}.md").read_text(encoding="utf-8")
                self.assertEqual(read_prompt(task, self.paths), expected)

    def test_symlink_inside_prompts_is_allowed(self):
        (self.prompts_dir / "alias.md").symlink_to(self.prompts_dir / "jobs.md")
        text = read_prompt(self.with_prompt("../prompts/alias.md"), self.paths)
        self.assertEqual(text, (self.prompts_dir / "jobs.md").read_text(encoding="utf-8"))

    def test_subfolder_inside_prompts_is_allowed(self):
        (self.prompts_dir / "radar").mkdir()
        self.write_prompt("radar/daily.md", "Знайди нове.\n".encode())
        self.assertEqual(read_prompt(self.with_prompt("../prompts/radar/daily.md"), self.paths), "Знайди нове.\n")

    def test_symlinked_prompts_directory_is_followed(self):
        real = self.sandbox.base / "real-prompts"
        self.prompts_dir.rename(real)
        self.prompts_dir.symlink_to(real, target_is_directory=True)
        self.assertEqual(resolve_prompt_path(self.task, self.paths), (real / "tech-radar.md").resolve())

    # --- escapes ------------------------------------------------------------------------------------

    def test_escapes_are_confinement_errors(self):
        (self.paths.config_dir / "secret.md").write_text("api token here", encoding="utf-8")
        (self.sandbox.base / "outside.md").write_text("outside", encoding="utf-8")
        cases = {
            "config dir sibling": "../secret.md",
            "dot-dot out of prompts": "../prompts/../secret.md",
            "out of config dir": "../../outside.md",
            "missing file outside": "../../missing.md",
            "absolute": str(self.sandbox.base / "outside.md"),
            "home": "~/outside.md",
            "backslash": "..\\prompts\\tech-radar.md",
            "nul": "../prompts/tech-radar.md\x00.md",
            "empty": "",
        }
        for label, raw in cases.items():
            with self.subTest(label), self.assertRaises(ConfinementError):
                read_prompt(self.with_prompt(raw), self.paths)

    def test_symlink_out_of_prompts_is_rejected(self):
        (self.paths.config_dir / "api-token").write_text("token", encoding="utf-8")
        for name, target in {
            "token.md": self.paths.config_dir / "api-token",
            "models.md": self.paths.models_file,
            "outside.md": self.sandbox.vault_root / "05_knowledge" / "profile" / "Профіль навичок.md",
        }.items():
            with self.subTest(name):
                (self.prompts_dir / name).symlink_to(target)
                with self.assertRaises(ConfinementError):
                    read_prompt(self.with_prompt(f"../prompts/{name}"), self.paths)

    def test_symlinked_subfolder_out_of_prompts_is_rejected(self):
        outside = self.sandbox.base / "elsewhere"
        outside.mkdir()
        (outside / "p.md").write_text("outside", encoding="utf-8")
        (self.prompts_dir / "linked").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ConfinementError):
            read_prompt(self.with_prompt("../prompts/linked/p.md"), self.paths)

    def test_messages_name_the_task_not_the_real_path(self):
        with self.assertRaises(ConfinementError) as ctx:
            read_prompt(self.with_prompt("../../outside.md"), self.paths)
        message = str(ctx.exception)
        self.assertIn("tech-radar", message)
        self.assertNotIn(str(self.sandbox.base), message)

    # --- variants -----------------------------------------------------------------------------------

    def test_variant_files_are_read_and_listed(self):
        self.write_prompt("tech-radar.v3.3.md", "Варіант v3.3.\n".encode())
        self.write_prompt("tech-radar.short.md", "Коротко.\n".encode())
        self.write_prompt("other.v1.md", "Інша задача.\n".encode())
        self.write_prompt("tech-radar.Bad.md", "Bad.\n".encode())
        self.write_prompt("tech-radar..x.md", "Bad.\n".encode())
        (self.prompts_dir / "tech-radar.dir.md").mkdir()
        (self.sandbox.base / "outside.md").write_text("outside", encoding="utf-8")
        (self.prompts_dir / "tech-radar.link.md").symlink_to(self.sandbox.base / "outside.md")
        self.assertEqual(list_prompt_variants(self.task, self.paths), ("short", "v3.3"))
        self.assertEqual(read_prompt(self.task, self.paths, "v3.3"), "Варіант v3.3.\n")
        self.assertEqual(read_prompt(self.task, self.paths, "short"), "Коротко.\n")
        self.assertEqual(read_prompt(self.task, self.paths),
                         (self.prompts_dir / "tech-radar.md").read_text(encoding="utf-8"))

    def test_invalid_variant_names_are_unknown_prompt(self):
        self.write_prompt("tech-radar.v3.3.md", "ok\n".encode())
        for name in ("../x", "a/b", "A", ".x", "x.", "a..b", "v" * 33, ""):
            with self.subTest(name), self.assertRaises(UnknownPrompt):
                read_prompt(self.task, self.paths, name)

    def test_valid_variant_name_without_a_file_is_unknown_prompt(self):
        with self.assertRaises(UnknownPrompt):
            read_prompt(self.task, self.paths, "nope")

    def test_variant_symlink_out_of_prompts_is_rejected(self):
        (self.sandbox.base / "outside.md").write_text("outside", encoding="utf-8")
        (self.prompts_dir / "tech-radar.leak.md").symlink_to(self.sandbox.base / "outside.md")
        with self.assertRaises(ConfinementError):
            read_prompt(self.task, self.paths, "leak")

    def test_broken_variant_files_fail_like_the_main_prompt(self):
        self.write_prompt("tech-radar.big.md", b"a" * (MAX_PROMPT_BYTES + 1))
        self.write_prompt("tech-radar.blank.md", b" \n\t\n")
        self.write_prompt("tech-radar.latin1.md", b"\xff\xfe variant")
        for name in ("big", "blank", "latin1"):
            with self.subTest(name):
                with self.assertRaises(ConfigError) as ctx:
                    read_prompt(self.task, self.paths, name)
                self.assertNotIsInstance(ctx.exception, ConfinementError)
        self.assertEqual(list_prompt_variants(self.task, self.paths), ("big", "blank", "latin1"))

    # --- other config errors ------------------------------------------------------------------------

    def test_bad_prompt_files_are_config_errors(self):
        (self.prompts_dir / "dir.md").mkdir()
        (self.prompts_dir / "loop.md").symlink_to(self.prompts_dir / "loop.md")
        self.write_prompt("big.md", b"a" * (MAX_PROMPT_BYTES + 1))
        self.write_prompt("latin1.md", b"\xff\xfe prompt")
        self.write_prompt("nul.md", b"text\x00more")
        self.write_prompt("blank.md", b" \n\t\n")
        cases = {
            "missing": "../prompts/missing.md",
            "directory": "../prompts/dir.md",
            "symlink loop": "../prompts/loop.md",
            "too large": "../prompts/big.md",
            "not utf-8": "../prompts/latin1.md",
            "nul byte": "../prompts/nul.md",
            "blank": "../prompts/blank.md",
            "not markdown": "../prompts/tech-radar.txt",
        }
        for label, raw in cases.items():
            with self.subTest(label):
                with self.assertRaises(ConfigError) as ctx:
                    read_prompt(self.with_prompt(raw), self.paths)
                self.assertNotIsInstance(ctx.exception, ConfinementError)

    def test_exact_limit_is_accepted(self):
        self.write_prompt("limit.md", b"a" * MAX_PROMPT_BYTES)
        self.assertEqual(len(read_prompt(self.with_prompt("../prompts/limit.md"), self.paths)), MAX_PROMPT_BYTES)

    def test_missing_prompts_directory(self):
        for child in self.prompts_dir.iterdir():
            child.unlink()
        self.prompts_dir.rmdir()
        with self.assertRaises(ConfigError):
            read_prompt(self.task, self.paths)

    # --- races --------------------------------------------------------------------------------------

    def test_file_swapped_for_symlink_before_open_is_rejected(self):
        target = self.prompts_dir / "tech-radar.md"
        secret = self.paths.config_dir / "api-token"
        secret.write_text("token", encoding="utf-8")
        real_open = os.open

        def swap_then_open(path, flags, *args, **kwargs):
            target.unlink()
            target.symlink_to(secret)
            return real_open(path, flags, *args, **kwargs)

        with patch.object(prompts.os, "open", side_effect=swap_then_open):
            with self.assertRaises(ConfigError) as ctx:
                read_prompt(self.task, self.paths)
        self.assertNotIn("token", str(ctx.exception).replace("tech-radar", ""))

    def test_file_replaced_before_open_is_rejected(self):
        target = self.prompts_dir / "tech-radar.md"
        real_open = os.open

        def replace_then_open(path, flags, *args, **kwargs):
            replacement = self.prompts_dir / "replacement.tmp"
            replacement.write_text("other", encoding="utf-8")
            replacement.replace(target)
            return real_open(path, flags, *args, **kwargs)

        with patch.object(prompts.os, "open", side_effect=replace_then_open):
            with self.assertRaises(ConfigError):
                read_prompt(self.task, self.paths)

    def test_parent_directory_swapped_before_open_is_rejected(self):
        (self.prompts_dir / "radar").mkdir()
        self.write_prompt("radar/daily.md", b"inside")
        outside = self.sandbox.base / "outside-radar"
        outside.mkdir()
        (outside / "daily.md").write_text("outside", encoding="utf-8")
        real_open = os.open

        def swap_parent_then_open(path, flags, *args, **kwargs):
            (self.prompts_dir / "radar").rename(self.sandbox.base / "old-radar")
            (self.prompts_dir / "radar").symlink_to(outside, target_is_directory=True)
            return real_open(path, flags, *args, **kwargs)

        real_stat = os.stat

        def stat_like_the_opened_file(path, *args, **kwargs):
            # Only read_prompt's own lstat is faked: it makes the inode check pass, so only the /proc
            # path check can catch the escape. pathlib's stat calls go through unchanged.
            if kwargs.get("follow_symlinks") is False:
                return real_stat(outside / "daily.md", *args, **kwargs)
            return real_stat(path, *args, **kwargs)

        with patch.object(prompts.os, "open", side_effect=swap_parent_then_open), \
                patch.object(prompts.os, "stat", side_effect=stat_like_the_opened_file):
            with self.assertRaises(ConfinementError):
                read_prompt(self.with_prompt("../prompts/radar/daily.md"), self.paths)


if __name__ == "__main__":
    unittest.main()
