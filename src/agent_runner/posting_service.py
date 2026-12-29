"""The posting check inside `agent-runner serve`: which cards to check now, and where the results go.

Work Route owns the database and creates the tables (its docs/vacancy-check). This module reads `positions`,
`kept` and `check_requests`, adds rows to `checks` and `posting_texts` and removes answered requests. It never
writes to `positions`. No model and no runner lock are involved, so a check does not wait for a search run.

- A request of the user is answered first and at once.
- Cards before an application are checked once a day; pages that refuse or are about something else once a week.
  A closed card is archived by the app and only checked again on request.
- A failure that may be ours (no network, a server error) is stored only when the user asked: otherwise a day
  without internet would replace every good result.
"""

from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time
from typing import Any

from .errors import RunnerError, WorkRouteError
from .page_fetch import PageFetcher
from .posting_check import RULES, PostingCheck, SavedPosting, check_postings

BEFORE_APPLICATION = frozenset({"Новые", "Подходит", "Нужно проверить", "Нужно подать заявку"})
CHECK_AGAIN = timedelta(hours=24)
ASK_AGAIN = timedelta(days=7)
RETRY = timedelta(hours=1)
LASTING_PROBLEMS = frozenset({"refused", "robots", "another_page", "no_link", "bad_url", "private_address", "not_html", "too_large",
                              "redirects", "unreadable", "check_failed"})
PASSING_PROBLEMS = frozenset({"unreachable", "http_error"})
MAX_BATCH = 40
REQUEST_POLL_SECONDS = 5.0
DUE_POLL_SECONDS = 600.0
SETTINGS_SECONDS = 60.0
TABLES = frozenset({"positions", "check_requests", "checks", "posting_texts", "kept"})


@dataclass(frozen=True, slots=True)
class Work:
    cards: tuple[SavedPosting, ...] = ()
    requests: Mapping[str, str] = field(default_factory=dict)  # card id to the time of the request
    among: tuple[SavedPosting, ...] = ()


class CheckStore:
    """The tables of the check in the Work Route database. One connection per call."""

    TABLES = TABLES
    VERSION = "1.7.0"  # of Work Route, the first that creates them

    def __init__(self, path: Path, *, timeout: float = 5.0) -> None:
        self.path = path
        self.timeout = timeout

    def requested(self) -> Work:
        with closing(self._connect()) as connection:
            requests = dict(connection.execute("SELECT position_id, requested_at FROM check_requests ORDER BY requested_at"))
            if not requests:
                return Work()
            cards = self._cards(connection)
        chosen = [cards[ident][0] for ident in requests if ident in cards][:MAX_BATCH]
        gone = {ident: at for ident, at in requests.items() if ident not in cards}
        if gone:
            self._answer(gone)
        return Work(tuple(chosen), requests, tuple(card for card, _ in cards.values()))

    def due(self, now: datetime, *, skip: Callable[[str], bool] = lambda ident: False) -> Work:
        with closing(self._connect()) as connection:
            cards = self._cards(connection)
            latest = self._latest(connection)
        waiting: list[tuple[datetime, SavedPosting]] = []
        for card, status in cards.values():
            if status not in BEFORE_APPLICATION or not card.url or skip(card.id):
                continue
            checked_at, result = latest.get(card.id, (None, {}))
            if checked_at is None or result.get("url") != card.url:
                waiting.append((datetime.min.replace(tzinfo=timezone.utc), card))
            elif result.get("verdict") != "closed":
                pause = ASK_AGAIN if result.get("problem") in LASTING_PROBLEMS else CHECK_AGAIN
                if now - checked_at >= pause:
                    waiting.append((checked_at, card))
        waiting.sort(key=lambda pair: pair[0])
        return Work(tuple(card for _, card in waiting[:MAX_BATCH]), {}, tuple(card for card, _ in cards.values()))

    def save(self, work: Work, checks: Mapping[str, PostingCheck], now: datetime) -> list[str]:
        """Write the results; return the ids that were stored. A card that changed its link meanwhile is left out."""
        stored: list[str] = []
        at = _stamp(now)
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                cards = self._cards(connection)
                latest = self._latest(connection)
                for card in work.cards:
                    check = checks[card.id]
                    if card.id not in cards or cards[card.id][0].url != card.url:
                        continue
                    if check.problem in PASSING_PROBLEMS and card.id not in work.requests:
                        continue
                    before = latest.get(card.id, (None, {}))[1]
                    data = _document(card, check, before if before.get("url") == card.url else {})
                    row = connection.execute("SELECT max(id), data FROM checks WHERE position_id = ?", (card.id,)).fetchone()
                    if row[1] == data:
                        connection.execute("UPDATE checks SET checked_at = ? WHERE id = ?", (at, row[0]))
                    else:
                        connection.execute("INSERT INTO checks(position_id, first_at, checked_at, data) VALUES (?, ?, ?, ?)",
                                           (card.id, at, at, data))
                    if check.text:
                        connection.execute("INSERT OR IGNORE INTO posting_texts(position_id, url, saved_at, text) VALUES (?, ?, ?, ?)",
                                           (card.id, card.url, at, check.text))
                    if card.id in work.requests:
                        connection.execute("DELETE FROM check_requests WHERE position_id = ? AND requested_at = ?",
                                           (card.id, work.requests[card.id]))
                    stored.append(card.id)
                connection.execute("COMMIT")
            except sqlite3.Error:
                _rollback(connection)
                raise WorkRouteError("cannot write posting checks", code="workroute_write_failed") from None
        return stored

    def _answer(self, requests: Mapping[str, str]) -> None:
        with closing(self._connect()) as connection:
            try:
                connection.executemany("DELETE FROM check_requests WHERE position_id = ? AND requested_at = ?", list(requests.items()))
            except sqlite3.Error:
                raise WorkRouteError("cannot write posting checks", code="workroute_write_failed") from None

    def _connect(self) -> sqlite3.Connection:
        if not self.path.is_file():
            raise WorkRouteError("the Work Route database is missing")
        try:
            connection = sqlite3.connect(str(self.path), timeout=self.timeout, isolation_level=None)
        except sqlite3.Error:
            raise WorkRouteError("cannot open the Work Route database") from None
        try:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        except sqlite3.Error:
            connection.close()
            raise WorkRouteError("cannot open the Work Route database") from None
        if not self.TABLES <= tables:
            connection.close()
            raise WorkRouteError(f"the Work Route database has no tables for this check; start Work Route {self.VERSION} or newer once")
        return connection

    @staticmethod
    def _cards(connection: sqlite3.Connection) -> dict[str, tuple[SavedPosting, str]]:
        cards = {}
        for ident, data in connection.execute("SELECT id, data FROM positions ORDER BY rowid DESC"):
            card = _object(data)
            if isinstance(ident, str) and card:
                text = {key: card.get(key) if isinstance(card.get(key), str) else "" for key in ("title", "company", "url", "status")}
                cards[ident] = (SavedPosting(ident, text["title"], text["company"], text["url"]), text["status"])
        return cards

    @staticmethod
    def _latest(connection: sqlite3.Connection) -> dict[str, tuple[datetime | None, dict[str, Any]]]:
        rows = connection.execute("SELECT position_id, checked_at, data FROM checks"
                                  " WHERE id IN (SELECT max(id) FROM checks GROUP BY position_id)")
        return {ident: (_time(at), _object(data)) for ident, at, data in rows}


class PostingService:
    """The thread that looks for work. `settings` returns the database path, or None when the check is off."""

    def __init__(self, settings: Callable[[], Path | None], *, clock: Callable[[], datetime] | None = None,
                 fetcher: Callable[[], Any] = PageFetcher, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._settings = settings
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._fetcher = fetcher
        self._monotonic = monotonic
        self._retry_at: dict[str, datetime] = {}
        self._path: Path | None = None
        self._next_settings = self._next_due = float("-inf")
        self._told: str | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="agent-runner-postings", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout)

    def step(self) -> list[str]:
        """One look at the database; the ids that got a result."""
        now = self._monotonic()
        if now >= self._next_settings:
            self._next_settings = now + SETTINGS_SECONDS
            self._path = self._settings()
        if self._path is None:
            return []
        store = CheckStore(self._path)
        work = store.requested()
        if not work.cards and now >= self._next_due:
            self._next_due = now + DUE_POLL_SECONDS
            moment = self._clock()
            work = store.due(moment, skip=lambda ident: ident in self._retry_at and moment < self._retry_at[ident])
        if not work.cards:
            return []
        checks = check_postings(work.cards, fetch=self._fetcher().get, now=self._clock(), among=work.among)
        moment = self._clock()
        for card in work.cards:
            if checks[card.id].problem in PASSING_PROBLEMS:
                self._retry_at[card.id] = moment + RETRY
            else:
                self._retry_at.pop(card.id, None)
        return store.save(work, checks, moment)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                stored = self.step()
                if stored:
                    self._tell(f"checked {len(stored)} postings", again=True)
            except RunnerError as error:
                self._tell(f"{error.code}: {error.message}")
            except Exception as error:  # the API must stay up whatever a foreign page does
                self._tell(f"posting check failed: {type(error).__name__}")
            self._stop.wait(REQUEST_POLL_SECONDS)

    def _tell(self, text: str, *, again: bool = False) -> None:
        """The same trouble is written once, not every five seconds."""
        if again or text != self._told:
            print(f"agent-runner serve: {text}", file=sys.stderr, flush=True)
        self._told = text


def _document(card: SavedPosting, check: PostingCheck, before: Mapping[str, Any]) -> str:
    facts = dict(check.facts)
    facts.pop("age_days", None)  # counted by the app when it is shown
    old = before.get("facts") if isinstance(before.get("facts"), dict) else {}
    if old.get("renewed") is True or _later(facts.get("posted"), old.get("posted")):
        facts["renewed"] = True
    document = {"rules": RULES, "url": card.url, "verdict": check.verdict, "http": check.http, "problem": check.problem,
                "reasons": [asdict(reason) for reason in check.reasons], "facts": facts}
    return json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _later(new: Any, old: Any) -> bool:
    return isinstance(new, str) and isinstance(old, str) and new > old  # ISO dates


def _object(data: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(data) if isinstance(data, str) else None
    except (ValueError, RecursionError):
        parsed = None
    return parsed if isinstance(parsed, dict) else {}


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _time(value: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo is not None else None


def _rollback(connection: sqlite3.Connection) -> None:
    try:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
    except sqlite3.Error:
        pass
