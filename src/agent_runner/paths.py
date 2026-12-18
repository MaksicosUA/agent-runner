"""Where the runner keeps its configuration and state.

Configuration (tasks, prompts, models.yaml, runner.yaml, api-token) and state (run journals, dedupe log, locks) live
outside the program tree and outside the Vault. Precedence: explicit argument, then environment override,
then XDG base directory, then the home default. This module only computes paths; confinement of prompt
paths is a separate check.
"""

from collections.abc import Mapping
from dataclasses import dataclass
import os
from pathlib import Path

from .errors import ConfigError


APP_NAME = "pkams-agent-runner"
ENV_CONFIG_DIR = "PKAMS_AGENT_RUNNER_CONFIG"
ENV_STATE_DIR = "PKAMS_AGENT_RUNNER_STATE"


@dataclass(frozen=True, slots=True)
class RunnerPaths:
    config_dir: Path
    state_dir: Path

    @property
    def tasks_dir(self) -> Path:
        return self.config_dir / "tasks"

    @property
    def prompts_dir(self) -> Path:
        return self.config_dir / "prompts"

    @property
    def models_file(self) -> Path:
        return self.config_dir / "models.yaml"

    @property
    def runner_file(self) -> Path:
        return self.config_dir / "runner.yaml"

    @property
    def token_file(self) -> Path:
        return self.config_dir / "api-token"

    @property
    def runs_dir(self) -> Path:
        return self.state_dir / "runs"

    @property
    def locks_dir(self) -> Path:
        return self.state_dir / "locks"

    @property
    def dedupe_log(self) -> Path:
        return self.state_dir / "dedupe.jsonl"

    @property
    def prompt_history_dir(self) -> Path:
        """Copies of prompt variants that were replaced. Not in the prompts dir: it would list them as variants."""
        return self.state_dir / "prompt-history"

    @classmethod
    def resolve(
        cls,
        *,
        config_dir: Path | None = None,
        state_dir: Path | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> "RunnerPaths":
        env = os.environ if environ is None else environ
        home = Path(env.get("HOME") or Path.home())
        return cls(
            config_dir=_pick(config_dir, env.get(ENV_CONFIG_DIR), env.get("XDG_CONFIG_HOME"), home / ".config", "config"),
            state_dir=_pick(state_dir, env.get(ENV_STATE_DIR), env.get("XDG_STATE_HOME"), home / ".local" / "state", "state"),
        )


def _pick(explicit: Path | None, override: str | None, xdg_base: str | None, home_base: Path, label: str) -> Path:
    for candidate in (explicit, override):
        if candidate:
            path = Path(candidate).expanduser()
            if not path.is_absolute():
                raise ConfigError(f"{label} directory must be an absolute path")
            return path
    # The XDG spec says relative values are invalid and must be ignored.
    if xdg_base and Path(xdg_base).is_absolute():
        return Path(xdg_base) / APP_NAME
    return home_base / APP_NAME
