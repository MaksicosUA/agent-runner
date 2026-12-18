"""Prompt files: resolve a task's prompt path and read it only from inside the prompts directory.

The prompt is sent to the model, so a path that escapes `<config>/prompts/` would let a task file (or a
symlink) hand the model any file the runner can read, such as `<config>/api-token`. The check is made on
the fully resolved path, and the file that is finally read must be the very file that was checked.

A prompt variant is a named alternative of the task's prompt, `<stem>.<variant>.md` next to the main one.
It is read through exactly the same checks and is used for dry runs only, so that prompt versions can be
compared without writing to the Vault.

Variants, never the main prompt, can also be written through `write_variant`: the caller sends the text and
the SHA-256 of the version it read, so a lost update is refused, and the version being replaced is copied to
`<state>/prompt-history/<task>/` before the file is replaced.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile
import threading

from .domain import Task
from .errors import (ConfigError, ConfinementError, InvalidRequest, PromptConflict, PromptInvalid,
                     RunnerError, UnknownPrompt)
from .paths import RunnerPaths


MAX_PROMPT_BYTES = 32 * 1024
MAX_VARIANT_NAME = 32
RESERVED_NAMES = frozenset({"main"})
VARIANT_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_WRITE_LOCK = threading.Lock()


def is_variant_name(value: object) -> bool:
    """True for a name a variant file may carry: at most 32 characters, such as `v3.3`, `short`, `empty-test`.

    A reserved name never is one: the API calls the main prompt `main`, so `tech-radar.main.md` is not a
    variant of the task and `main` is not a valid `prompt` of a dry run.
    """
    return (isinstance(value, str) and len(value) <= MAX_VARIANT_NAME and value not in RESERVED_NAMES
            and VARIANT_NAME.fullmatch(value) is not None)


def resolve_prompt_path(task: Task, paths: RunnerPaths) -> Path:
    """Return the real path of the task's prompt, guaranteed to be a regular .md file inside prompts_dir."""
    return _resolve(task, paths)[0]


def list_prompt_variants(task: Task, paths: RunnerPaths) -> tuple[str, ...]:
    """The sorted names of the task's prompt variants, found next to its raw prompt path.

    Only names that match VARIANT_NAME and whose file passes the very checks of the main prompt are listed;
    anything else (the main prompt itself, another task's variants, a broken or escaping file) is skipped.
    """
    raw = task.prompt
    if not raw.endswith(".md"):
        return ()
    try:
        root = paths.prompts_dir.resolve(strict=True)
    except (OSError, RuntimeError):
        return ()
    if not root.is_dir():
        return ()
    try:
        entries = sorted((task.source_path.parent / PurePosixPath(raw).parent).iterdir(),
                         key=lambda path: path.name)
    except OSError:
        return ()
    prefix = f"{PurePosixPath(raw[:-3]).name}."
    variants = []
    for entry in entries:
        if not entry.name.startswith(prefix) or not entry.name.endswith(".md"):
            continue
        variant = entry.name[len(prefix):-3]
        if not is_variant_name(variant):
            continue
        try:
            _resolve(task, paths, variant)
        except RunnerError:
            continue
        variants.append(variant)
    return tuple(variants)


@dataclass(frozen=True, slots=True)
class PromptFile:
    """One prompt file of a task: which one it is, its metadata, and its text when it was read."""

    variant: str | None
    file: str
    sha256: str
    size: int
    modified_at: datetime
    text: str | None = None


def prompt_file(task: Task, paths: RunnerPaths, variant: str | None = None,
                *, with_text: bool = True) -> PromptFile:
    """One prompt of the task with its metadata, read through every check of `read_prompt`."""
    text = read_prompt(task, paths, variant)
    resolved = resolve_prompt_path(task, paths) if variant is None else _resolve(task, paths, variant)[0]
    data = text.encode("utf-8")
    return PromptFile(
        variant=variant,
        file=resolved.name,
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
        modified_at=datetime.fromtimestamp(os.stat(resolved).st_mtime, timezone.utc),
        text=text if with_text else None,
    )


def prompt_files(task: Task, paths: RunnerPaths) -> list[PromptFile]:
    """The task's prompts without their text: the main prompt first, then every variant in name order.

    An error reading the main prompt propagates; a variant that fails to read after it was listed is skipped.
    """
    files = [prompt_file(task, paths, with_text=False)]
    for variant in list_prompt_variants(task, paths):
        try:
            files.append(prompt_file(task, paths, variant, with_text=False))
        except RunnerError:
            continue
    return files


def _resolve(task: Task, paths: RunnerPaths, variant: str | None = None) -> tuple[Path, Path]:
    raw = _raw_prompt(task, variant)
    where = f"task {task.id!r}: prompt {raw!r}"
    if not raw or "\x00" in raw or "\\" in raw:
        raise ConfinementError(f"{where}: invalid path")
    if PurePosixPath(raw).is_absolute() or raw.startswith("~"):
        raise ConfinementError(f"{where}: must be relative to the task file")
    if PurePosixPath(raw).suffix != ".md":
        raise ConfigError(f"{where}: must be a .md file")

    try:
        root = paths.prompts_dir.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ConfigError("prompts directory not found") from None
    if not root.is_dir():
        raise ConfigError("prompts directory not found")

    candidate = task.source_path.parent / raw
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError:
        # Report escape before absence, so a missing file outside the root is still named as an escape.
        if not candidate.resolve(strict=False).is_relative_to(root):
            raise ConfinementError(f"{where}: resolves outside the prompts directory") from None
        if variant is not None:
            raise UnknownPrompt(f"{where}: file not found") from None
        raise ConfigError(f"{where}: file not found") from None
    except (OSError, RuntimeError):
        raise ConfigError(f"{where}: cannot be resolved") from None

    if not resolved.is_relative_to(root):
        raise ConfinementError(f"{where}: resolves outside the prompts directory")
    if not resolved.is_file():
        raise ConfigError(f"{where}: not a regular file")
    return resolved, root


def read_prompt(task: Task, paths: RunnerPaths, variant: str | None = None) -> str:
    """Read the confined prompt as UTF-8 text, at most MAX_PROMPT_BYTES."""
    if variant is not None and not is_variant_name(variant):
        raise UnknownPrompt("no such prompt variant")
    resolved, root = _resolve(task, paths, variant)
    where = f"task {task.id!r}: prompt {_raw_prompt(task, variant)!r}"
    try:
        checked = os.stat(resolved, follow_symlinks=False)
        # O_NOFOLLOW: the resolved path has no symlinks, so one appearing now means the file was swapped.
        # O_NONBLOCK: a FIFO swapped in cannot block the runner; fstat below rejects it.
        fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError as exc:
        raise ConfigError(f"{where}: cannot open ({type(exc).__name__})") from None
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (checked.st_dev, checked.st_ino):
            raise ConfigError(f"{where}: file changed while it was being read")
        # O_NOFOLLOW covers only the last component; a parent directory swapped for a symlink after the
        # check would still be followed. The kernel's path of the open descriptor settles it.
        if not _opened_path(fd).is_relative_to(root):
            raise ConfinementError(f"{where}: resolves outside the prompts directory")
        if opened.st_size > MAX_PROMPT_BYTES:
            raise ConfigError(f"{where}: larger than 32 KiB")
        data = _read_at_most(fd, MAX_PROMPT_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_PROMPT_BYTES:
        raise ConfigError(f"{where}: larger than 32 KiB")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError(f"{where}: not valid UTF-8") from None
    if "\x00" in text:
        raise ConfigError(f"{where}: contains a NUL character")
    if not text.strip():
        raise ConfigError(f"{where}: is empty")
    return text


def _raw_prompt(task: Task, variant: str | None = None) -> str:
    """The prompt path as written in the task file: the main one, or the variant's."""
    return _variant_path(task.prompt, variant) if variant else task.prompt


def _variant_path(raw: str, variant: str) -> str:
    """`<stem>.<variant>.md` next to the main prompt, built from the raw prompt value, never from a resolved one."""
    path = PurePosixPath(raw)
    return str(path.with_name(f"{path.stem}.{variant}{path.suffix}"))


def _opened_path(fd: int) -> Path:
    try:
        return Path(os.readlink(f"/proc/self/fd/{fd}"))
    except OSError:
        raise ConfigError("cannot verify the opened prompt file (/proc is unavailable)") from None


def _read_at_most(fd: int, limit: int) -> bytes:
    chunks: list[bytes] = []
    remaining = limit
    while remaining > 0:
        chunk = os.read(fd, min(remaining, 64 * 1024))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def write_variant(task: Task, paths: RunnerPaths, variant: str, text: object, *,
                  base_sha256: str | None, now: datetime) -> tuple[PromptFile, bool]:
    """Store a variant of the task's prompt; the main prompt is never written here.

    `base_sha256` is the SHA-256 of the version the caller read, or None when there is no such file yet, so a
    variant that changed in the meantime is refused instead of overwritten. The version being replaced is
    copied to `<state>/prompt-history/<task>/` first. Returns the stored variant and whether it was created.
    """
    if not is_variant_name(variant):
        raise InvalidRequest("invalid variant name")
    data = _encoded(text)
    if base_sha256 is not None and not (isinstance(base_sha256, str) and _SHA256.fullmatch(base_sha256)):
        raise InvalidRequest("base_sha256 must be 64 lowercase hex characters")

    directory, name = _variant_target(task, paths, variant)
    target = directory / name
    if _not_a_file(target):
        raise ConfinementError(f"task {task.id!r}: variant {name!r} is not a regular file")

    with _WRITE_LOCK:
        current = _current_sha256(task, paths, variant, target)
        if current is None:
            if base_sha256 is not None:
                raise PromptConflict("the variant does not exist", current_sha256=None)
        elif base_sha256 is None:
            raise PromptConflict("the variant already exists; send base_sha256 to replace it",
                                 current_sha256=current)
        elif base_sha256 != current:
            raise PromptConflict("the variant changed since it was read", current_sha256=current)
        elif base_sha256 == hashlib.sha256(data).hexdigest():
            return prompt_file(task, paths, variant), False
        if current is not None:
            _keep_history(task, paths, variant, target, now)
        _write(target, directory, data)
    return prompt_file(task, paths, variant), current is None


def _variant_target(task: Task, paths: RunnerPaths, variant: str) -> tuple[Path, str]:
    """The resolved directory of the variant and its file name, both inside the prompts directory."""
    raw = _variant_path(task.prompt, variant)
    where = f"task {task.id!r}: variant {raw!r}"
    try:
        root = paths.prompts_dir.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ConfigError("prompts directory not found") from None
    try:
        directory = (task.source_path.parent / raw).parent.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ConfinementError(f"{where}: resolves outside the prompts directory") from None
    if not directory.is_relative_to(root):
        raise ConfinementError(f"{where}: resolves outside the prompts directory")
    return directory, PurePosixPath(raw).name


def _not_a_file(path: Path) -> bool:
    """True when the path exists but is not a regular file: a symlink, a directory, a FIFO."""
    try:
        found = os.lstat(path)
    except OSError:
        return False
    return not stat.S_ISREG(found.st_mode)


def _current_sha256(task: Task, paths: RunnerPaths, variant: str, target: Path) -> str | None:
    """The SHA-256 of the variant as it is on disk now, or None when there is no such file.

    A variant that cannot be read (broken UTF-8, a NUL character) still has a hash: the raw bytes on disk, so
    that the caller can replace it.
    """
    try:
        os.lstat(target)
    except OSError:
        return None
    try:
        return prompt_file(task, paths, variant, with_text=False).sha256
    except RunnerError:
        pass
    try:
        return hashlib.sha256(_read_bytes(target)).hexdigest()
    except OSError:
        raise RunnerError("cannot read the variant on disk", code="prompt_write_failed") from None


def _keep_history(task: Task, paths: RunnerPaths, variant: str, target: Path, now: datetime) -> None:
    """Copy the bytes of the variant that is being replaced into the state directory, mode 0600."""
    moment = now.astimezone(timezone.utc)
    folder = paths.prompt_history_dir / task.id
    stem = PurePosixPath(task.prompt).stem
    try:
        # One level at a time: `parents=True` would create the missing parents with the default mode.
        paths.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        paths.prompt_history_dir.mkdir(mode=0o700, exist_ok=True)
        folder.mkdir(mode=0o700, exist_ok=True)
        data = _read_bytes(target)
    except OSError:
        raise RunnerError("cannot keep the previous version of the variant",
                          code="prompt_write_failed") from None
    for attempt in range(99):
        stamp = f"{moment:%Y%m%dT%H%M%SZ}" + ("" if attempt == 0 else f"-{attempt + 1}")
        try:
            fd = os.open(folder / f"{stem}.{variant}.{stamp}.md",
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except FileExistsError:
            continue
        except OSError:
            raise RunnerError("cannot keep the previous version of the variant",
                              code="prompt_write_failed") from None
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            raise RunnerError("cannot keep the previous version of the variant",
                              code="prompt_write_failed") from None
        return
    raise RunnerError("cannot keep the previous version of the variant", code="prompt_write_failed")


def _write(target: Path, directory: Path, data: bytes) -> None:
    """Write the new text atomically: a temporary file in the same directory, then `os.replace`."""
    fd, temp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".md")
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except OSError:
        _remove(temp)
        raise RunnerError("cannot write the variant", code="prompt_write_failed") from None


def _remove(path: str) -> None:
    """Delete a temporary file, if it is still there."""
    try:
        os.unlink(path)
    except OSError:
        pass


def _read_bytes(path: Path) -> bytes:
    """At most MAX_PROMPT_BYTES + 1 bytes of a file, so a huge one cannot exhaust the runner."""
    with open(path, "rb") as handle:
        return handle.read(MAX_PROMPT_BYTES + 1)


def _encoded(text: object) -> bytes:
    """The UTF-8 bytes of a prompt text, or the reason the runner refuses to store it."""
    if not isinstance(text, str):
        raise PromptInvalid("text must be a string")
    try:
        data = text.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise PromptInvalid("text is not valid UTF-8") from None
    if len(data) > MAX_PROMPT_BYTES:
        raise PromptInvalid("larger than 32 KiB")
    if "\x00" in text:
        raise PromptInvalid("contains a NUL character")
    if not text.strip():
        raise PromptInvalid("is empty")
    return data
