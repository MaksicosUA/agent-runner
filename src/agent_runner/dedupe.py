"""Deduplication of agent items by task-specific keys.

Each item is checked against a JSONL log of SHA-256 hashes, Vault note titles, and
already-kept items in the same run. The log stores only hashes, never raw key text.
"""

import fcntl
import hashlib
import json
import os
import re
import unicodedata
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .domain import AgentItem, RejectedItem, RejectReason
from .errors import RunnerError

KEY_KINDS = re.compile(r"^(url|title|fact:[a-z_]{1,32})$")
MAX_LINE_BYTES = 1024


def normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    text = text.casefold()
    text = re.sub(r"[\W_]+", " ", text)
    return text.strip()


def item_keys(item: AgentItem, kinds: Sequence[str]) -> tuple[tuple[str, str], ...]:
    seen: set[tuple[str, str]] = set()
    result: list[tuple[str, str]] = []
    for kind in kinds:
        if not KEY_KINDS.match(kind):
            raise ValueError(f"invalid dedupe kind: {kind!r}")
        if kind == "url":
            for src in item.sources:
                url = src.canonical_url or src.url
                pair = ("url", f"url:{url}")
                if pair not in seen:
                    seen.add(pair)
                    result.append(pair)
        elif kind == "title":
            norm = normalize_text(item.title)
            if norm:
                pair = ("title", f"title:{norm}")
                if pair not in seen:
                    seen.add(pair)
                    result.append(pair)
        elif kind.startswith("fact:"):
            name = kind[5:]
            if name in item.facts:
                norm = normalize_text(item.facts[name])
                if norm:
                    pair = (kind, f"{kind}:{norm}")
                    if pair not in seen:
                        seen.add(pair)
                        result.append(pair)
    return tuple(result)


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class DedupeEntry:
    task: str
    day: date
    kind: str
    key_hash: str
    run_id: str


@dataclass(frozen=True, slots=True)
class DedupeResult:
    kept: tuple[AgentItem, ...]
    rejected: tuple[RejectedItem, ...]
    entries: tuple[DedupeEntry, ...]


def dedupe_items(
    items: Sequence[AgentItem],
    *,
    kinds: Sequence[str],
    seen: Collection[str],
    vault_titles: Iterable[str],
    task_id: str,
    run_id: str,
    day: date,
) -> DedupeResult:
    vault_hashes: set[str] = set()
    if "title" in kinds:
        for title in vault_titles:
            norm = normalize_text(title)
            if norm:
                vault_hashes.add(key_hash(f"title:{norm}"))

    kept_hashes: set[str] = set()
    kept_items: list[AgentItem] = []
    rejected_items: list[RejectedItem] = []
    all_entries: list[DedupeEntry] = []

    for item in items:
        keys = item_keys(item, kinds)
        if not keys:
            kept_items.append(item)
            continue

        hashes = [(kind, key_hash(key)) for kind, key in keys]
        dup_kind: str | None = None
        for kind, h in hashes:
            if h in seen or h in vault_hashes or h in kept_hashes:
                dup_kind = kind
                break

        if dup_kind is not None:
            rejected_items.append(
                RejectedItem(
                    title=item.title,
                    reason=RejectReason.DUPLICATE,
                    detail=f"duplicate {dup_kind} key",
                )
            )
        else:
            kept_items.append(item)
            for _, h in hashes:
                kept_hashes.add(h)
            for kind, key in keys:
                all_entries.append(
                    DedupeEntry(task=task_id, day=day, kind=kind, key_hash=key_hash(key), run_id=run_id)
                )

    return DedupeResult(
        kept=tuple(kept_items),
        rejected=tuple(rejected_items),
        entries=tuple(all_entries),
    )


class DedupeLog:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.skipped: int = 0

    def load(self, task_id: str, *, since: date) -> frozenset[str]:
        self.skipped = 0
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return frozenset()
        except OSError:
            raise RunnerError("cannot read the dedupe log", code="dedupe_log_unavailable") from None

        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            size = os.fstat(fd).st_size
            chunks: list[bytes] = []
            if size > 0:
                while True:
                    chunk = os.read(fd, 1 << 20)
                    if not chunk:
                        break
                    chunks.append(chunk)
            data = b"".join(chunks)
        except OSError:
            raise RunnerError("cannot read the dedupe log", code="dedupe_log_unavailable") from None
        finally:
            os.close(fd)

        result: list[str] = []
        for line in data.split(b"\n"):
            if not line:
                continue
            if len(line) > MAX_LINE_BYTES:
                self.skipped += 1
                continue
            try:
                obj = json.loads(line.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self.skipped += 1
                continue
            if not isinstance(obj, dict):
                self.skipped += 1
                continue
            if set(obj.keys()) != {"day", "key", "kind", "run", "task", "v"}:
                self.skipped += 1
                continue
            if not isinstance(obj["v"], int) or isinstance(obj["v"], bool) or obj["v"] != 1:
                self.skipped += 1
                continue
            if not isinstance(obj["task"], str):
                self.skipped += 1
                continue
            if not isinstance(obj["run"], str):
                self.skipped += 1
                continue
            if not isinstance(obj["key"], str) or len(obj["key"]) != 64 or not re.fullmatch(r"[0-9a-f]{64}", obj["key"]):
                self.skipped += 1
                continue
            if not isinstance(obj["kind"], str) or not KEY_KINDS.fullmatch(obj["kind"]):
                self.skipped += 1
                continue
            if not isinstance(obj["day"], str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", obj["day"]):
                self.skipped += 1
                continue
            try:
                d = date.fromisoformat(obj["day"])
            except ValueError:
                self.skipped += 1
                continue
            if obj["task"] == task_id and d >= since:
                result.append(obj["key"])

        return frozenset(result)

    def append(self, entries: Sequence[DedupeEntry]) -> None:
        if not entries:
            return

        for entry in entries:
            if not KEY_KINDS.fullmatch(entry.kind):
                raise ValueError(f"invalid kind in dedupe entry: {entry.kind!r}")
            if not re.fullmatch(r"[0-9a-f]{64}", entry.key_hash):
                raise ValueError(f"invalid key_hash in dedupe entry: {entry.key_hash!r}")

        fd = -1
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(
                self.path,
                os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
            fcntl.flock(fd, fcntl.LOCK_EX)
            size = os.fstat(fd).st_size
            if size > 0 and os.pread(fd, 1, size - 1) != b"\n":
                if os.write(fd, b"\n") != 1:
                    raise OSError("short write")

            lines_bytes = b""
            for entry in entries:
                obj = {
                    "day": entry.day.isoformat(),
                    "key": entry.key_hash,
                    "kind": entry.kind,
                    "run": entry.run_id,
                    "task": entry.task,
                    "v": 1,
                }
                lines_bytes += json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8") + b"\n"

            written = 0
            while written < len(lines_bytes):
                written += os.write(fd, lines_bytes[written:])
            os.fsync(fd)
        except OSError:
            raise RunnerError("cannot write the dedupe log", code="dedupe_log_unavailable") from None
        finally:
            if fd >= 0:
                os.close(fd)
