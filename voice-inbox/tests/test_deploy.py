"""The unit file and the README describe one installation."""

import configparser
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class DeployTests(unittest.TestCase):
    def setUp(self):
        unit = configparser.ConfigParser(interpolation=None)
        unit.optionxform = str
        unit.read_string((ROOT / "deploy" / "voice-inbox.service").read_text(encoding="utf-8"))
        self.service = unit["Service"]
        self.readme = (ROOT / "README.md").read_text(encoding="utf-8")

    def test_the_unit_starts_what_the_readme_installs(self):
        folder, separator, command = self.service["ExecStart"].partition("/venv/bin/")
        self.assertEqual((separator, command), ("/venv/bin/", "voice-inbox serve"))
        self.assertIn(f"\nV={folder.replace('%h', '~')}\n", self.readme)
        for line in ("python3.12 -m venv $V/venv\n", "$V/venv/bin/pip install -c constraints.txt .\n"):
            self.assertIn(line, self.readme)

    def test_the_readme_puts_the_model_where_the_example_looks_for_it(self):
        example = (ROOT / "config.example.toml").read_text(encoding="utf-8")
        self.assertIn('\nmodel = "~/.local/share/voice-inbox/models/parakeet-ultra-Q8_0.gguf"\n', example)
        self.assertIn(" -o $V/models/parakeet-ultra-Q8_0.gguf ", self.readme)

    def test_a_stop_reaches_the_service_alone(self):
        """With any other mode systemd ends the speech child first and the recording loses an attempt."""
        self.assertEqual(self.service["KillMode"], "mixed")


if __name__ == "__main__":
    unittest.main()
