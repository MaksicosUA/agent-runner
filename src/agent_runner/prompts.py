"""Prompt files: resolve a task's prompt path and read it only from inside the prompts directory.

The prompt is sent to the model, so a path that escapes `<config>/prompts/` would let a task file (or a
symlink) hand the model any file the runner can read, such as `<config>/api-token`. The check is made on
the fully resolved path, and the file that is finally read must be the very file that was checked.

A prompt variant is a named alternative of the task's prompt, `<stem>.<variant>.md` next to the main one.
It is read through exactly the same checks and is used for dry runs only, so that prompt versions can be
compared without writing to the Vault.
"""

import os
from pathlib import Path, PurePosixPath
import re
import stat

from .domain import Task
from .errors import ConfigError, ConfinementError, RunnerError, UnknownPrompt
from .paths import RunnerPaths


MAX_PROMPT_BYTES = 32 * 1024
MAX_VARIANT_NAME = 32
VARIANT_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*$")


def is_variant_name(value: object) -> bool:
    """True for a name a variant file may carry: at most 32 characters, such as `v3.3`, `short`, `empty-test`."""
    return isinstance(value, str) and len(value) <= MAX_VARIANT_NAME and VARIANT_NAME.fullmatch(value) is not None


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
