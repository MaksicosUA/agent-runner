"""Synthetic sandbox for tests: a Vault, a config directory and a state directory in a temporary folder.

The fixtures are copied, never used in place, so a test can write freely. The real Vault and the real
~/.config and ~/.local/state directories are never touched.
"""

from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agent_runner.paths import RunnerPaths


PROJECT_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
EXAMPLES = PROJECT_ROOT / "examples"

# Folders the runner writes to; git does not keep empty folders, so the sandbox creates them.
VAULT_FOLDERS = (
    "04_research/agent-feeds/tech-radar",
    "00_inbox/agent-feeds/jobs",
    "08_daily/agent-feeds",
    "09_archive/agent-feeds/tech-radar",
    "09_archive/agent-feeds/jobs",
)
PROFILE_PATH = "05_knowledge/profile/Профіль навичок.md"


@dataclass(frozen=True)
class Sandbox:
    base: Path
    obsidian_root: Path
    vault_root: Path
    paths: RunnerPaths


def make_sandbox(test: unittest.TestCase) -> Sandbox:
    """Build a fresh sandbox that is removed when the test finishes.

    Layout: <tmp>/Obsidian/KnowLedgeVault (Vault), <tmp>/config (tasks, prompts, models.yaml from
    examples and fixtures), <tmp>/state (empty).
    """
    temporary = TemporaryDirectory(prefix="agent-runner-test-")
    test.addCleanup(temporary.cleanup)
    base = Path(temporary.name)

    obsidian_root = base / "Obsidian"
    vault_root = obsidian_root / "KnowLedgeVault"
    _copy_contents(FIXTURES / "vault", vault_root)
    for folder in VAULT_FOLDERS:
        (vault_root / folder).mkdir(parents=True, exist_ok=True)

    config_dir = base / "config"
    _copy_contents(EXAMPLES / "tasks", config_dir / "tasks")
    _copy_contents(EXAMPLES / "prompts", config_dir / "prompts")
    (config_dir / "models.yaml").write_bytes((FIXTURES / "models.yaml").read_bytes())

    state_dir = base / "state"
    state_dir.mkdir()
    return Sandbox(base, obsidian_root, vault_root, RunnerPaths(config_dir=config_dir, state_dir=state_dir))


def _copy_contents(source: Path, target: Path) -> None:
    """Copy bytes only. shutil.copytree also copies extended attributes (ACLs of the project disk), and
    knowledge-service rightly refuses to publish files that inherit them."""
    target.mkdir(parents=True, exist_ok=True)
    for entry in sorted(source.rglob("*")):
        destination = target / entry.relative_to(source)
        if entry.is_dir():
            destination.mkdir(parents=True, exist_ok=True)
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(entry.read_bytes())
