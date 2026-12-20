"""Runner exceptions with stable codes.

The codes are part of the contract: they appear in run journals, in CLI JSON output and as `error`
in the HTTP API (docs/runner-api-contract.md). Messages must never carry secrets, profile text or web text.
"""

import json
import re
import unicodedata

SERVER_MESSAGE_LEN = 300
_SERVER_TYPE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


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


class UnknownPrompt(RunnerError):
    """The task has no such prompt variant."""

    code = "unknown_prompt"
    exit_code = 2


class InvalidRequest(RunnerError):
    """A request the runner cannot accept as sent, whatever the configuration says."""

    code = "invalid_request"
    exit_code = 2


class PromptInvalid(RunnerError):
    """A prompt text the runner refuses to store: empty, too large, a NUL character, not a string."""

    code = "prompt_invalid"
    exit_code = 2


class PromptConflict(RunnerError):
    """The variant on disk is not the one the caller read: it changed, appeared or went away."""

    code = "prompt_conflict"
    exit_code = 2

    def __init__(self, message: str, *, current_sha256: str | None) -> None:
        super().__init__(message)
        self.current_sha256 = current_sha256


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


class SearchUnavailable(RunnerError):
    """Every web_search call of the run failed; the codes are in detail.tool_errors."""

    code = "search_unavailable"


class ModelError(RunnerError):
    """The model server failed or returned an unusable response."""

    code = "model_error"

    def __init__(self, message: str, *, code: str | None = None,
                 server_type: str | None = None, server_message: str | None = None) -> None:
        super().__init__(message, code=code)
        self.server_type = server_type
        self.server_message = server_message


def server_error_fields(body: object) -> tuple[str | None, str | None]:
    """`error.type` and `error.message` from a model server's error body (bytes, str or parsed JSON).

    The body is untrusted: the type must look like an identifier, the message loses control characters and
    is cut to SERVER_MESSAGE_LEN. Anything else gives (None, None). The result never goes into a message.
    """
    if isinstance(body, bytes):
        text = body.decode("utf-8", errors="replace")
    elif isinstance(body, str):
        text = body
    else:
        text = None

    if text is not None:
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            return None, None
    else:
        parsed = body

    if not isinstance(parsed, dict):
        return None, None
    error = parsed.get("error")
    if not isinstance(error, dict):
        return None, None

    raw_type = error.get("type")
    if isinstance(raw_type, str) and _SERVER_TYPE.fullmatch(raw_type):
        server_type = raw_type
    else:
        server_type = None

    raw_message = error.get("message")
    if isinstance(raw_message, str):
        cleaned = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in raw_message)
        cleaned = " ".join(cleaned.split())
        if len(cleaned) > SERVER_MESSAGE_LEN:
            cleaned = cleaned[:SERVER_MESSAGE_LEN]
        server_message = cleaned if cleaned else None
    else:
        server_message = None

    return server_type, server_message


class VaultError(RunnerError):
    """knowledge-service refused or failed an operation."""

    code = "vault_error"


class WorkRouteError(RunnerError):
    """The Work Route database is missing, has no `positions` table, or a read or write failed."""

    code = "workroute_unavailable"


class WorkRouteInvalid(WorkRouteError):
    """A card breaks the Work Route app's own rules; nothing was written."""

    code = "workroute_invalid"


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
