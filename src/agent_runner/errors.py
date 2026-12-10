"""Runner exceptions with stable codes.

The codes are part of the contract: they appear in run journals, in CLI JSON output and as `error`
in the HTTP API (docs/runner-api-contract.md). Messages must never carry secrets, profile text or web text.
"""


class RunnerError(Exception):
    """Base class. `code` is machine-readable, `exit_code` is used by the CLI."""

    code = "internal_error"
    exit_code = 1

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code

    @property
    def message(self) -> str:
        return str(self)


class ConfigError(RunnerError):
    """A task file, prompt, models.yaml or path setting is invalid."""

    code = "config_invalid"
    exit_code = 2


class ConfinementError(ConfigError):
    """A configured path resolves outside the directory it must stay in."""

    code = "path_outside_config"


class UnknownTask(RunnerError):
    code = "unknown_task"
    exit_code = 2


class UnknownModel(RunnerError):
    code = "unknown_model"
    exit_code = 2


class ProfileError(RunnerError):
    """The skills profile is missing, malformed or failed the personal-data check."""

    code = "profile_invalid"


class BudgetExceeded(RunnerError):
    """A run limit (searches, extracts, turns, time, tokens) was exhausted. Nothing is written."""

    code = "budget_exceeded"


class OutputInvalid(RunnerError):
    """The agent answer failed validation after the single allowed retry. Nothing is written."""

    code = "output_invalid"

    def __init__(self, message: str, *, problems: tuple[str, ...] = (), code: str | None = None) -> None:
        super().__init__(message, code=code)
        # JSON paths and schema rules only, never values: safe for the run journal.
        self.problems = tuple(problems)


class ToolCallError(RunnerError):
    """A web tool call failed; the code comes from the seekrelay-mcp contract."""

    code = "tool_error"


class SearchServerError(RunnerError):
    """seekrelay-mcp could not be started or stopped answering. Unlike ToolCallError, the run fails."""

    code = "search_server_failed"


class ModelError(RunnerError):
    """The model server failed or returned an unusable response."""

    code = "model_error"


class VaultError(RunnerError):
    """knowledge-service refused or failed an operation."""

    code = "vault_error"


class TaskDisabled(RunnerError):
    """A write run of a disabled task; disabled tasks accept only dry runs."""

    code = "task_disabled"
    exit_code = 2


class TaskBusy(RunnerError):
    code = "task_busy"


class RunnerBusy(RunnerError):
    code = "runner_busy"


class RunCancelled(RunnerError):
    code = "cancelled"
