"""The queue: one SQLite file that survives a restart at any point.

Every step is one transaction, written before the next action starts:

    received -> transcribed -> sent -> done
        \\____________\\__________\\____-> failed (kept until the user decides)

The replies of the bot are rows too. An idea and the reply about it are saved together, so a lost connection
delays a reply and never drops it.
"""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import threading
from typing import Any, Literal

SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE items (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    message_id INTEGER NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('voice', 'text')),
    state TEXT NOT NULL CHECK (state IN ('received', 'transcribed', 'sent', 'done', 'failed')),
    received_at INTEGER NOT NULL,
    file_id TEXT,
    text TEXT,
    run_id TEXT,
    speech_attempts INTEGER NOT NULL DEFAULT 0,
    run_attempts INTEGER NOT NULL DEFAULT 0,
    not_before REAL NOT NULL DEFAULT 0,
    error TEXT,
    done_at REAL
);
CREATE TABLE outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('message', 'reaction')),
    message_id INTEGER,
    text TEXT NOT NULL
);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
STATES = ("received", "transcribed", "sent", "done", "failed")


@dataclass(frozen=True, slots=True)
class NewItem:
    """An accepted message. A voice message has a `file_id` and no text yet, a typed one the other way round."""

    id: str
    message_id: int
    received_at: int
    file_id: str | None = None
    text: str | None = None

    @property
    def source(self) -> str:
        return "voice" if self.file_id is not None else "text"


@dataclass(frozen=True, slots=True)
class Item:
    id: str
    message_id: int
    source: str
    state: str
    received_at: int
    file_id: str | None
    text: str | None
    run_id: str | None
    speech_attempts: int
    run_attempts: int
    error: str | None


@dataclass(frozen=True, slots=True)
class Reply:
    """What the bot sends: a message, or a reaction (`text` is the emoji) to `message_id`."""

    text: str
    message_id: int | None = None
    kind: Literal["message", "reaction"] = "message"
    seq: int = 0


_COLUMNS = ("id, message_id, source, state, received_at, file_id, text, run_id, speech_attempts, run_attempts, "
            "error")


class WrongState(Exception):
    """The item is not in a state that allows the step, or another run owns it."""


class UnknownItem(Exception):
    pass


class Store:
    """One connection behind a lock: the threads of the service share it, the CLI opens its own."""

    def __init__(self, path: Path) -> None:
        self._lock = threading.RLock()
        path.touch(mode=0o600, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=10)
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA synchronous = FULL")
        self._db.execute("PRAGMA secure_delete = ON")  # deleted texts are overwritten, not just unlinked
        with self._write():
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for statement in SCHEMA.split(";"):
                    if statement.strip():
                        self._db.execute(statement)
                self._db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            elif version != SCHEMA_VERSION:
                raise RuntimeError(f"the queue has format {version}, this version reads {SCHEMA_VERSION}")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _write(self) -> Iterator[None]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _rows(self, sql: str, values: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        with self._lock:
            return self._db.execute(sql, values).fetchall()

    # --- Telegram -------------------------------------------------------------------------------------

    def offset(self) -> int | None:
        rows = self._rows("SELECT value FROM meta WHERE key = 'offset'")
        return int(rows[0][0]) if rows else None

    def accept(self, update_id: int, item: NewItem | None = None, replies: Sequence[Reply] = ()) -> bool:
        """Save what one update brought and move past it. A message seen before adds nothing.

        The number of the last update wins, not the highest: after a quiet week Telegram starts from a random one.
        """
        with self._write():
            new = True
            if item is not None:
                state = "received" if item.text is None else "transcribed"
                new = self._db.execute(
                    "INSERT OR IGNORE INTO items (id, message_id, source, state, received_at, file_id, text) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (item.id, item.message_id, item.source, state, item.received_at, item.file_id, item.text),
                ).rowcount == 1
            if new:
                self._add_replies(replies)
            self._db.execute(
                "INSERT INTO meta (key, value) VALUES ('offset', ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (str(update_id + 1),))
            return new

    def confirmed(self) -> None:
        """Telegram took the offset and has nothing newer. Without one it returns the oldest unread message,
        so an old number can never hide a new message."""
        with self._write():
            self._db.execute("DELETE FROM meta WHERE key = 'offset'")

    def next_reply(self) -> Reply | None:
        rows = self._rows("SELECT text, message_id, kind, seq FROM outbox ORDER BY seq LIMIT 1")
        return Reply(*rows[0]) if rows else None

    def drop_reply(self, seq: int) -> None:
        with self._write():
            self._db.execute("DELETE FROM outbox WHERE seq = ?", (seq,))

    def _add_replies(self, replies: Sequence[Reply]) -> None:
        self._db.executemany("INSERT INTO outbox (kind, message_id, text) VALUES (?, ?, ?)",
                             [(reply.kind, reply.message_id, reply.text) for reply in replies])

    # --- speech ---------------------------------------------------------------------------------------

    def next_recording(self, now: float) -> Item | None:
        return self._one("state = 'received' AND not_before <= ? ORDER BY seq LIMIT 1", (now,))

    def begin_speech(self, item_id: str) -> int:
        """Count the attempt before it starts: a recording that kills the service must not do so for ever."""
        with self._write():
            self._db.execute("UPDATE items SET speech_attempts = speech_attempts + 1 WHERE id = ?", (item_id,))
            return self._need(item_id).speech_attempts

    def undo_speech(self, item_id: str) -> None:
        """The attempt was stopped from outside and says nothing about the recording."""
        with self._write():
            self._db.execute("UPDATE items SET speech_attempts = MAX(speech_attempts - 1, 0) WHERE id = ?", (item_id,))

    def transcribed(self, item_id: str, text: str, replies: Sequence[Reply]) -> None:
        self._step(item_id, ("received",), replies, state="transcribed", text=text, error=None, not_before=0)

    def postpone(self, item_id: str, until: float, error: str) -> None:
        with self._write():
            self._db.execute("UPDATE items SET not_before = ?, error = ? WHERE id = ?", (until, error, item_id))

    # --- the runner -----------------------------------------------------------------------------------

    def pending(self, now: float, limit: int) -> list[Item]:
        """Texts for the runner, oldest first: new ones that are due and those a run already has."""
        rows = self._rows(
            f"SELECT {_COLUMNS} FROM items WHERE state = 'sent' OR (state = 'transcribed' AND not_before <= ?) "
            "ORDER BY seq LIMIT ?", (now, limit))
        return [Item(*row) for row in rows]

    def sent(self, item_id: str, run_id: str) -> None:
        with self._write():
            item = self._need(item_id)
            if item.state == "sent" and item.run_id == run_id:
                return
            if item.state != "transcribed":
                raise WrongState
            self._set(item_id, state="sent", run_id=run_id, run_attempts=item.run_attempts + 1)

    def done(self, item_id: str, run_id: str, now: float, replies: Sequence[Reply]) -> bool:
        """False when the same result was reported before; the user is told only once."""
        with self._write():
            item = self._need(item_id)
            if item.state == "done" and item.run_id == run_id:
                return False
            if item.state != "transcribed" and not (item.state == "sent" and item.run_id == run_id):
                raise WrongState
            self._set(item_id, state="done", run_id=run_id, error=None, done_at=now)
            self._add_replies(replies)
            return True

    def run_failed(self, item_id: str, run_id: str, code: str, *, retry_at: Sequence[float],
                   replies: Sequence[Reply]) -> str:
        """Queue the text again after a pause, or give up when the pauses in `retry_at` are used up."""
        with self._write():
            item = self._need(item_id)
            if item.state in ("transcribed", "failed") and item.run_id == run_id:
                return item.state  # the same report again
            if item.state != "sent" or item.run_id != run_id:
                raise WrongState
            if item.run_attempts <= len(retry_at):
                self._set(item_id, state="transcribed", error=code, not_before=retry_at[item.run_attempts - 1])
                return "transcribed"
            self._set(item_id, state="failed", error=code)
            self._add_replies(replies)
            return "failed"

    # --- the user -------------------------------------------------------------------------------------

    def failed(self, item_id: str, code: str, replies: Sequence[Reply]) -> None:
        self._step(item_id, ("received",), replies, state="failed", error=code)

    def closed(self, item_id: str, code: str, now: float, replies: Sequence[Reply]) -> None:
        """A recording that no further attempt can help, such as a silent one: the user was told to repeat it."""
        self._step(item_id, ("received",), replies, state="done", error=code, done_at=now)

    def retry(self, item_id: str | None = None) -> int:
        """Give one failed idea, or all of them, a fresh set of attempts from the step that failed."""
        where, values = ("id = ? AND ", (item_id,)) if item_id is not None else ("", ())
        with self._write():
            if item_id is not None:
                self._need(item_id)
            return self._db.execute(
                "UPDATE items SET state = CASE WHEN text IS NULL THEN 'received' ELSE 'transcribed' END, "
                "run_id = NULL, speech_attempts = 0, run_attempts = 0, not_before = 0 "
                f"WHERE {where}state = 'failed'", values).rowcount

    def drop(self, item_id: str) -> None:
        """Not while a recording is being transcribed or a run has the text: they would report to nobody."""
        with self._write():
            if self._need(item_id).state not in ("transcribed", "failed", "done"):
                raise WrongState
            self._db.execute("DELETE FROM items WHERE id = ?", (item_id,))

    def expired(self, before: float) -> list[str]:
        return [row[0] for row in self._rows("SELECT id FROM items WHERE state = 'done' AND done_at < ?", (before,))]

    def droppable(self) -> list[Item]:
        """What the user may want to name in `retry` or `drop`: failed ideas and texts no run has yet."""
        rows = self._rows(f"SELECT {_COLUMNS} FROM items WHERE state IN ('failed', 'transcribed') ORDER BY seq")
        return [Item(*row) for row in rows]

    def counts(self) -> dict[str, int]:
        found = dict(self._rows("SELECT state, COUNT(*) FROM items GROUP BY state"))
        return {state: found.get(state, 0) for state in STATES}

    def replies_waiting(self) -> int:
        return self._rows("SELECT COUNT(*) FROM outbox")[0][0]

    def ids(self) -> set[str]:
        return {row[0] for row in self._rows("SELECT id FROM items")}

    def get(self, item_id: str) -> Item:
        with self._lock:
            return self._need(item_id)

    # --- helpers --------------------------------------------------------------------------------------

    def _one(self, where: str, values: Sequence[Any]) -> Item | None:
        rows = self._rows(f"SELECT {_COLUMNS} FROM items WHERE {where}", values)
        return Item(*rows[0]) if rows else None

    def _need(self, item_id: str) -> Item:
        item = self._one("id = ?", (item_id,))
        if item is None:
            raise UnknownItem
        return item

    def _set(self, item_id: str, **values: Any) -> None:
        columns = ", ".join(f"{name} = ?" for name in values)  # names come from this module only
        self._db.execute(f"UPDATE items SET {columns} WHERE id = ?", (*values.values(), item_id))

    def _step(self, item_id: str, allowed: Sequence[str], replies: Sequence[Reply], **values: Any) -> None:
        with self._write():
            if self._need(item_id).state not in allowed:
                raise WrongState
            self._set(item_id, **values)
            self._add_replies(replies)
