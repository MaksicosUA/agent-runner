"""VaultGateway over the knowledge-service CLI.

The runner never touches Vault files itself. Every call is one `knowledge-service --json` process:

- no shell; argv is a list, and every value that may come from web text is passed as `--option=value`, so a
  title such as `--write` can never be read as an option;
- note bodies go through stdin, never argv (argv is visible to other local users in the process list);
- the child gets a minimal environment: model API keys and tokens in the runner's environment never reach it;
- writes use `--scoped-writer` with scopes that must contain an `agent-feeds` segment; the adapter checks the
  target path against them before calling the CLI, and knowledge-service checks again;
- errors become VaultError with the CLI's machine code only. Messages from the CLI are not copied, because
  they can echo paths built from web text.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
import json
from pathlib import Path, PurePosixPath
import subprocess
from typing import Any

from .domain import ArchiveOutcome, CreatedNote, NoteDraft, VaultNote
from .errors import VaultError


SEARCH_PAGE = 100           # knowledge-service MAX_LIMIT
MAX_SEARCH_PAGES = 50       # at most 5000 notes per query
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
ARCHIVE_ROOT = "09_archive/agent-feeds"
_BASE_ENV = {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
# Codes that mean "the archive is legitimately blocked", reported in the digest instead of failing the run.
_ARCHIVE_BLOCKED = frozenset({"move_link_conflict"})
# Note states that carry a valid standard document; legacy, invalid and unsupported notes are refused.
_VALID_STATES = frozenset({"registered", "draft"})


@dataclass(frozen=True)
class KnowledgeServiceCLI:
    """Run knowledge-service as a child process.

    `command` is the argv prefix, e.g. ("/path/.venv/bin/knowledge-service",) or (python, "-m",
    "knowledge_service"); its first element must be an absolute path, so PATH cannot pick another program.
    `env` adds variables to the minimal child environment (for development, e.g. PYTHONPATH).
    """

    command: tuple[str, ...]
    vault_root: Path
    obsidian_root: Path | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    timeout_s: float = 120.0
    lock_timeout_s: float = 30.0

    def __post_init__(self) -> None:
        if not self.command or not Path(self.command[0]).is_absolute():
            raise ValueError("knowledge-service command must start with an absolute executable path")
        if not self.vault_root.is_absolute():
            raise ValueError("vault_root must be an absolute path")
        if self.obsidian_root is not None and not self.obsidian_root.is_absolute():
            raise ValueError("obsidian_root must be an absolute path")
        if self.obsidian_root is not None and not self.vault_root.is_relative_to(self.obsidian_root):
            raise ValueError("vault_root must be inside obsidian_root")

    # --- reads --------------------------------------------------------------------------------------

    def read_note(self, path: str) -> str:
        _check_relative(path)
        # Exit code 1 marks an invalid note; the state field below decides either way.
        result = self._run("get", [f"--path={path}"], read_exit_codes=(0, 1))
        if not isinstance(result, dict) or result.get("state") not in _VALID_STATES:
            raise VaultError("the note is not a valid Vault document", code="invalid_note")
        body = result.get("body")
        if not isinstance(body, str):
            raise VaultError("knowledge-service get returned no body", code="invalid_output")
        return body

    def find_notes(
        self, *, tag: str, created_from: date | None = None, created_to: date | None = None,
        include_archived: bool = True,
    ) -> list[VaultNote]:
        args = [f"--tag={tag}", f"--limit={SEARCH_PAGE}"]
        if created_from is not None:
            args.append(f"--created-from={created_from.isoformat()}")
        if created_to is not None:
            args.append(f"--created-to={created_to.isoformat()}")
        if include_archived:
            args.append("--include-archived")
        notes: list[VaultNote] = []
        offset = 0
        for _ in range(MAX_SEARCH_PAGES):
            # Exit code 1 only reports errors elsewhere in the Vault; the results are still complete.
            page = self._run("search", [*args, f"--offset={offset}"], read_exit_codes=(0, 1))
            try:
                notes.extend(_note(item) for item in page["results"])
                next_offset = page["next_offset"]
            except (KeyError, TypeError):
                raise VaultError("knowledge-service search returned an unexpected shape", code="invalid_output") from None
            if next_offset is None:
                return notes
            if not isinstance(next_offset, int) or next_offset <= offset:
                raise VaultError("knowledge-service search returned a bad offset", code="invalid_output")
            offset = next_offset
        raise VaultError("too many notes for one query", code="too_many_results")

    def existing_basenames(self) -> frozenset[str]:
        return frozenset(PurePosixPath(path).stem for path in self.list_notes())

    def list_notes(self) -> dict[str, str]:
        rows = self._run("list", [], read_exit_codes=(0, 1))
        try:
            notes = {row["path"]: row["state"] for row in rows}
        except (KeyError, TypeError):
            raise VaultError("knowledge-service list returned an unexpected shape", code="invalid_output") from None
        if not all(isinstance(path, str) and isinstance(state, str) for path, state in notes.items()):
            raise VaultError("knowledge-service list returned an unexpected shape", code="invalid_output")
        return notes

    @property
    def obsidian_prefix(self) -> tuple[str, ...]:
        # knowledge-service uses the parent of the Vault when --obsidian-root is not given.
        root = self.obsidian_root if self.obsidian_root is not None else self.vault_root.parent
        return self.vault_root.relative_to(root).parts

    # --- writes -------------------------------------------------------------------------------------

    def create_note(self, draft: NoteDraft, *, scopes: Sequence[str]) -> CreatedNote:
        scope_args = _scope_args(scopes)
        _check_relative(draft.path)
        if not any(_within(draft.path, scope) for scope in scopes):
            raise VaultError("note path is outside the task's scopes", code="scope_denied")
        metadata = json.dumps(dict(draft.metadata), ensure_ascii=False, allow_nan=False)
        args = [
            f"--path={draft.path}", f"--type={draft.note_type}", f"--title={draft.title}",
            f"--author={draft.author}", "--register", f"--metadata={metadata}", "--body-stdin",
        ]
        try:
            result = self._run("create", args, write=True, scope_args=scope_args, stdin=draft.body)
        except VaultError as error:
            if error.code == "not_found":  # knowledge-service does not create folders; setup must
                raise VaultError("the note's folder does not exist in the Vault", code="folder_missing") from None
            raise
        try:
            return CreatedNote(path=result["path"], note_id=result["note_id"], revision=result["revision"])
        except (KeyError, TypeError):
            raise VaultError("knowledge-service create returned an unexpected shape", code="invalid_output") from None

    def archive_note(
        self, path: str, *, expected_revision: str, target: str, scopes: Sequence[str], dry_run: bool = False
    ) -> ArchiveOutcome:
        scope_args = _scope_args(scopes)
        _check_relative(path)
        _check_relative(target)
        if not any(_within(path, scope) for scope in scopes):
            raise VaultError("note path is outside the task's scopes", code="scope_denied")
        if not _within(target, ARCHIVE_ROOT):
            raise VaultError("archive target is outside 09_archive/agent-feeds", code="scope_denied")
        args = [f"--path={path}", f"--expected-revision={expected_revision}", f"--to={target}"]
        if dry_run:
            args.append("--dry-run")
        try:
            result = self._run("archive", args, write=True, scope_args=scope_args)
        except VaultError as error:
            if error.code in _ARCHIVE_BLOCKED:
                return ArchiveOutcome(path=path, archived=False, target=target, blocked_reason=error.code)
            raise
        if not isinstance(result, dict) or result.get("target") != target:
            raise VaultError("knowledge-service archive returned an unexpected shape", code="invalid_output")
        return ArchiveOutcome(path=path, archived=not dry_run, target=target)

    # --- process ------------------------------------------------------------------------------------

    def _run(
        self, command: str, args: list[str], *, write: bool = False, scope_args: Sequence[str] = (),
        stdin: str | None = None, read_exit_codes: tuple[int, ...] = (0,),
    ) -> Any:
        argv = [*self.command, f"--vault-root={self.vault_root}", "--json"]
        if self.obsidian_root is not None:
            argv.append(f"--obsidian-root={self.obsidian_root}")
        if write:
            argv += ["--write", "--scoped-writer", f"--lock-timeout={self.lock_timeout_s:g}", *scope_args]
        argv += [command, *args]
        if any("\x00" in part for part in argv) or (stdin is not None and "\x00" in stdin):
            raise VaultError("NUL character in a knowledge-service argument", code="invalid_input")
        try:
            completed = subprocess.run(
                argv, input=None if stdin is None else stdin.encode("utf-8"),
                stdin=subprocess.DEVNULL if stdin is None else None,
                capture_output=True, timeout=self.timeout_s, env={**_BASE_ENV, **self.env}, check=False,
            )
        except subprocess.TimeoutExpired:
            # A write that timed out may still have been published; recovery must look at it.
            raise VaultError(f"knowledge-service {command} timed out",
                             code="commit_unknown" if write else "timeout") from None
        except OSError as exc:
            raise VaultError(f"knowledge-service could not be started ({type(exc).__name__})",
                             code="unavailable") from None

        if len(completed.stdout) > MAX_OUTPUT_BYTES:
            raise VaultError(f"knowledge-service {command} output is too large", code="invalid_output")
        ok_codes = read_exit_codes if not write else (0,)
        if completed.returncode in ok_codes:
            try:
                return json.loads(completed.stdout.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise VaultError(f"knowledge-service {command} returned invalid JSON", code="invalid_output") from None
        raise VaultError(f"knowledge-service {command} failed", code=_error_code(completed))


def _error_code(completed: subprocess.CompletedProcess) -> str:
    if completed.returncode == 3:
        return "commit_unknown"
    try:
        details = json.loads(completed.stderr.decode("utf-8"))
        code = details["error"]
    except (UnicodeDecodeError, ValueError, KeyError, TypeError):
        return f"exit_{completed.returncode}"
    if not isinstance(code, str) or not code.isascii() or not code.replace("_", "").isalnum() or len(code) > 40:
        return "invalid_output"
    return code


def _note(item: Mapping[str, Any]) -> VaultNote:
    return VaultNote(
        path=item["path"], title=item["title"], revision=item["revision"],
        note_type=item["type"], status=item["status"], note_id=item.get("id"),
    )


def _scope_args(scopes: Sequence[str]) -> list[str]:
    if not scopes:
        raise VaultError("a scoped write needs at least one scope", code="invalid_scope")
    for scope in scopes:
        _check_relative(scope)
        if "agent-feeds" not in PurePosixPath(scope).parts:
            raise VaultError("scope must contain an agent-feeds segment", code="invalid_scope")
    return [f"--scope={scope}" for scope in scopes]


def _check_relative(path: str) -> None:
    pure = PurePosixPath(path)
    if not path or pure.is_absolute() or "\\" in path or any(part in {"", ".", ".."} for part in path.split("/")):
        raise VaultError("Vault paths must be plain relative POSIX paths", code="invalid_path")


def _within(path: str, folder: str) -> bool:
    return PurePosixPath(path).parts[: len(PurePosixPath(folder).parts)] == PurePosixPath(folder).parts \
        and len(PurePosixPath(path).parts) > len(PurePosixPath(folder).parts)
