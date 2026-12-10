"""Prompt files: resolve a task's prompt path and read it only from inside the prompts directory.

The prompt is sent to the model, so a path that escapes `<config>/prompts/` would let a task file (or a
symlink) hand the model any file the runner can read, such as `<config>/api-token`. The check is made on
the fully resolved path, and the file that is finally read must be the very file that was checked.
"""

import os
from pathlib import Path, PurePosixPath
import stat

from .domain import Task
from .errors import ConfigError, ConfinementError
from .paths import RunnerPaths


MAX_PROMPT_BYTES = 32 * 1024


def resolve_prompt_path(task: Task, paths: RunnerPaths) -> Path:
    """Return the real path of the task's prompt, guaranteed to be a regular .md file inside prompts_dir."""
    return _resolve(task, paths)[0]


def _resolve(task: Task, paths: RunnerPaths) -> tuple[Path, Path]:
    raw = task.prompt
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
        raise ConfigError(f"{where}: file not found") from None
    except (OSError, RuntimeError):
        raise ConfigError(f"{where}: cannot be resolved") from None

    if not resolved.is_relative_to(root):
        raise ConfinementError(f"{where}: resolves outside the prompts directory")
    if not resolved.is_file():
        raise ConfigError(f"{where}: not a regular file")
    return resolved, root


def read_prompt(task: Task, paths: RunnerPaths) -> str:
    """Read the confined prompt as UTF-8 text, at most MAX_PROMPT_BYTES."""
    resolved, root = _resolve(task, paths)
    where = f"task {task.id!r}: prompt {task.prompt!r}"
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
