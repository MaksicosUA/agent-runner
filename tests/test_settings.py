"""A3-10: runner.yaml and the SeekRelay env file."""

import os
from pathlib import Path
import unittest

from agent_runner.errors import ConfigError
from agent_runner.settings import load_settings, read_env_file
from tests.helpers import make_sandbox


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.config_dir = self.sandbox.paths.config_dir

    def write(self, text: str) -> None:
        self.sandbox.paths.runner_file.write_text(text, encoding="utf-8")

    def env(self, text: str, mode: int = 0o600) -> Path:
        path = self.config_dir / "seekrelay.env"
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
        return path

    def test_full_settings(self):
        self.write(
            "vault:\n  root: /vaults/Obsidian/KnowLedgeVault\n  obsidian_root: /vaults/Obsidian\n"
            "knowledge_service:\n  command: [/opt/ks/bin/python, -m, knowledge_service]\n  timeout_s: 60\n"
            "search_server:\n  command: /opt/seekrelay/bin/seekrelay-mcp\n  args: [--quiet]\n  env_file: seekrelay.env\n"
        )
        settings = load_settings(self.sandbox.paths)
        self.assertEqual(settings.knowledge_service, ("/opt/ks/bin/python", "-m", "knowledge_service"))
        self.assertEqual(settings.knowledge_service_timeout, 60)
        self.assertEqual(settings.vault_root, Path("/vaults/Obsidian/KnowLedgeVault"))
        self.assertEqual(settings.search.command, Path("/opt/seekrelay/bin/seekrelay-mcp"))
        self.assertEqual(settings.search.args, ("--quiet",))
        self.assertEqual(settings.search.env_file, self.config_dir / "seekrelay.env")

        self.env("# SearXNG\nSEARXNG_URL=http://127.0.0.1:8888\nTAVILY_API_KEY='tvly-secret'\n\n")
        server = settings.search.server()
        self.assertEqual(server.command, "/opt/seekrelay/bin/seekrelay-mcp")
        self.assertEqual(dict(server.env), {"SEARXNG_URL": "http://127.0.0.1:8888", "TAVILY_API_KEY": "tvly-secret"})

    def test_minimal_settings(self):
        self.write("knowledge_service:\n  command: [/opt/ks]\nsearch_server:\n  command: /opt/seekrelay-mcp\n")
        settings = load_settings(self.sandbox.paths)
        self.assertIsNone(settings.vault_root)
        self.assertIsNone(settings.search.env_file)
        self.assertEqual(dict(settings.search.server().env), {})

    def test_rejected_settings(self):
        cases = {
            "relative ks": "knowledge_service:\n  command: [knowledge-service]\nsearch_server:\n  command: /opt/s\n",
            "relative search": "knowledge_service:\n  command: [/opt/ks]\nsearch_server:\n  command: seekrelay-mcp\n",
            "unknown key": "knowledge_service:\n  command: [/opt/ks]\nsearch_server:\n  command: /opt/s\napi_key: x\n",
            "missing search": "knowledge_service:\n  command: [/opt/ks]\n",
            "vault outside root": "vault:\n  root: /a/Vault\n  obsidian_root: /b\n"
                                  "knowledge_service:\n  command: [/opt/ks]\nsearch_server:\n  command: /opt/s\n",
        }
        for name, text in cases.items():
            with self.subTest(name), self.assertRaises(ConfigError):
                self.write(text)
                load_settings(self.sandbox.paths)

    def test_missing_file(self):
        with self.assertRaises(ConfigError) as ctx:
            load_settings(self.sandbox.paths)
        self.assertIn("runner.yaml", ctx.exception.message)


class EnvFileTests(unittest.TestCase):
    def setUp(self):
        self.dir = make_sandbox(self).paths.config_dir

    def env(self, text: str, mode: int = 0o600) -> Path:
        path = self.dir / "seekrelay.env"
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
        return path

    def test_mode_must_be_600(self):
        for mode in (0o640, 0o644, 0o604):
            with self.subTest(oct(mode)), self.assertRaises(ConfigError) as ctx:
                read_env_file(self.env("SEARXNG_URL=x\n", mode))
            self.assertIn("mode 600", ctx.exception.message)

    def test_symlink_is_refused(self):
        target = self.env("SEARXNG_URL=x\n")
        link = self.dir / "link.env"
        os.symlink(target, link)
        with self.assertRaises(ConfigError):
            read_env_file(link)

    def test_only_seekrelay_variables_and_no_values_in_errors(self):
        cases = {
            "ANTHROPIC_API_KEY=sk-ant-secret\n": "ANTHROPIC_API_KEY is not a SeekRelay setting",
            "sk-ant-secret\n": "expected NAME=value",
            "lower=sk-ant-secret\n": "expected NAME=value",
            "SEARXNG_URL=a\nSEARXNG_URL=sk-ant-secret\n": "set twice",
        }
        for text, expected in cases.items():
            with self.subTest(expected), self.assertRaises(ConfigError) as ctx:
                read_env_file(self.env(text))
            self.assertIn(expected, ctx.exception.message)
            self.assertNotIn("secret", ctx.exception.message)

    def test_missing_file(self):
        with self.assertRaises(ConfigError):
            read_env_file(self.dir / "absent.env")


if __name__ == "__main__":
    unittest.main()
