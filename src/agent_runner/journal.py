"""Run journals and the runner lock, both in the state directory outside the Vault.

One JSON file per run, `runs/<run_id>.json`, mode 600 in a 700 directory. A journal is written when the run
starts (status `running`) and replaced atomically when it ends. It holds the public run record of
docs/runner-api-contract.md plus `slot` and `detail` (queries, URLs, accepted and rejected items, warnings,
drafts of a dry run). It never holds secrets or the profile text. Journals older than 90 days are removed.

One run at a time for the whole runner (the load rule of the HTTP API): `runner_lock()` takes a
non-blocking exclusive lock on `locks/runner.lock`. The lock also keeps two runs of one task apart.
"""

from collections.abc import Collection, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from .domain import RunStatus
from .errors import RunnerBusy, RunnerError
from .paths import RunnerPaths

RETENTION_DAYS = 90
MAX_JOURNAL_BYTES = 4 * 1024 * 1024
MAX_SAME_MINUTE = 99
RUN_ID = re.compile(r"^r-\d{8}-\d{4}-[a-z0-9][a-z0-9-]{0,70}$")
UNFINISHED = frozenset({RunStatus.QUEUED, RunStatus.RUNNING})


class RunJournal:
    def __init__(self, runs_dir: Path) -> None:
        self.runs_dir = runs_dir

    def reserve(self, task_id: str, local_time: datetime) -> str:
        """A new run id `r-YYYYMMDD-HHMM-<task>`, with `-2`, `-3`, … for further runs in the same minute.

        The file is created exclusively, so two processes can never get the same id.
        """
        self._ensure_dir()
        base = f"r-{local_time:%Y%m%d-%H%M}-{task_id}"
        for n in range(1, MAX_SAME_MINUTE + 1):
            run_id = base if n == 1 else f"{base}-{n}"
            try:
                fd = os.open(self._path(run_id), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            except FileExistsError:
                continue
            except OSError:
                raise RunnerError("cannot create the run journal", code="journal_unavailable") from None
            os.close(fd)
            return run_id
        raise RunnerError("too many runs of this task in one minute", code="journal_unavailable")

    def write(self, record: dict[str, Any]) -> None:
        run_id = record["run_id"]
        data = json.dumps(record, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8") + b"\n"
        self._ensure_dir()
        fd, temporary = tempfile.mkstemp(dir=self.runs_dir, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self._path(run_id))
        except OSError:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise RunnerError("cannot write the run journal", code="journal_unavailable") from None

    def read(self, run_id: str) -> dict[str, Any] | None:
        if not RUN_ID.match(run_id):
            return None
        return _load(self._path(run_id))

    def records(self, task_id: str | None = None) -> list[dict[str, Any]]:
        """Readable journals, newest first. Unreadable or foreign files are skipped."""
        if not self.runs_dir.is_dir():
            return []
        found: list[tuple[datetime, str, dict[str, Any]]] = []
        for entry in self.runs_dir.iterdir():
            if entry.suffix != ".json" or not RUN_ID.match(entry.stem):
                continue
            record = _load(entry)
            if record is None or record.get("run_id") != entry.stem:
                continue
            if task_id is not None and record.get("task") != task_id:
                continue
            created = _datetime(record.get("created_at"))
            if created is None:
                continue
            found.append((created, entry.stem, record))
        found.sort(key=lambda row: (row[0], row[1]), reverse=True)
        return [record for _, _, record in found]

    def prune(self, now: datetime) -> int:
        """Remove journals older than RETENTION_DAYS (by file time). Returns the number removed."""
        if not self.runs_dir.is_dir():
            return 0
        limit = (now - timedelta(days=RETENTION_DAYS)).timestamp()
        removed = 0
        for entry in self.runs_dir.iterdir():
            if entry.suffix != ".json" or not RUN_ID.match(entry.stem):
                continue
            try:
                if entry.lstat().st_mtime < limit:
                    entry.unlink()
                    removed += 1
            except OSError:
                continue
        return removed

    def close_unfinished(self, now: datetime, *, keep: Collection[str] = ()) -> list[str]:
        """Mark runs left `queued` or `running` by a process that died as failed (`interrupted`).

        Call only while holding the runner lock: then no run is in progress.
        """
        closed: list[str] = []
        for record in self.records():
            if record.get("status") in UNFINISHED and record["run_id"] not in keep:
                record["status"] = RunStatus.FAILED.value
                record["error"] = "interrupted"
                record["finished_at"] = record.get("finished_at") or now.isoformat(timespec="seconds")
                self.write(record)
                closed.append(record["run_id"])
        return closed

    def _path(self, run_id: str) -> Path:
        return self.runs_dir / f"{run_id}.json"

    def _ensure_dir(self) -> None:
        try:
            self.runs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            raise RunnerError("cannot create the run journal directory", code="journal_unavailable") from None


@contextmanager
def runner_lock(paths: RunnerPaths) -> Iterator[None]:
    """Hold the runner lock or raise RunnerBusy at once. The lock dies with the process."""
    try:
        paths.locks_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(paths.locks_dir / "runner.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        raise RunnerError("cannot open the runner lock", code="lock_unavailable") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RunnerBusy("another run is in progress") from None
        yield
    finally:
        os.close(fd)


def _load(path: Path) -> dict[str, Any] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        size = os.fstat(fd).st_size
        if size == 0 or size > MAX_JOURNAL_BYTES:
            return None
        chunks: list[bytes] = []
        while (chunk := os.read(fd, 1 << 20)) and sum(map(len, chunks)) <= MAX_JOURNAL_BYTES:
            chunks.append(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if len(data) > MAX_JOURNAL_BYTES:
        return None
    try:
        record = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None
