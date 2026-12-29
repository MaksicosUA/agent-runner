"""The employer check inside `agent-runner serve`: answers the requests of Work Route one by one.

It needs the local model, so it takes the same runner lock as every run and gives it back after each company: a
scheduled search or a dictated idea never waits for more than one of them. While the search service or the
model does not answer, a request stays in the database and is looked at again.

Work Route owns the database and creates the tables. This module reads `positions`, `posting_texts` and
`employer_requests`, adds rows to `employer_checks` and removes answered requests.
"""

import asyncio
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager, closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
import threading
from typing import Any

from .employer_check import EmployerCheck, check_employer
from .errors import RunnerBusy, RunnerError, WorkRouteError
from .interfaces import ModelClient, SearchTools
from .journal import runner_lock
from .page_fetch import PageFetcher
from .paths import RunnerPaths
from .posting_check import SavedPosting
from .posting_service import CheckStore, _object, _rollback, _stamp
from .readiness import Probe, answers, missing_services

RULES = 1
POLL_SECONDS = 5.0
SEARCH_PAUSE_SECONDS = 4.0
MAX_CHECK_SECONDS = 300.0
TABLES = frozenset({"positions", "posting_texts", "employer_requests", "employer_checks"})


@dataclass(frozen=True, slots=True)
class EmployerSetup:
    """What one check needs; read again for every request, so a change of the settings applies at once."""

    database: Path
    model: Callable[[], AbstractAsyncContextManager[ModelClient]]
    tools: Callable[[], AbstractAsyncContextManager[SearchTools]]
    services: Mapping[str, str]


class EmployerStore(CheckStore):
    TABLES = TABLES
    VERSION = "1.8.0"

    def next_request(self) -> tuple[SavedPosting, str, str] | None:
        """The oldest request with its card: the posting, its text and the time of the request."""
        with closing(self._connect()) as connection:
            requests = connection.execute("SELECT position_id, requested_at FROM employer_requests ORDER BY requested_at").fetchall()
            if not requests:
                return None
            cards = self._cards(connection)
            for ident, at in requests:
                if ident not in cards:
                    connection.execute("DELETE FROM employer_requests WHERE position_id = ?", (ident,))
                    continue
                card = cards[ident][0]
                row = connection.execute("SELECT text FROM posting_texts WHERE position_id = ? AND url = ?", (ident, card.url)).fetchone()
                data = _object(connection.execute("SELECT data FROM positions WHERE id = ?", (ident,)).fetchone()[0])
                written = data.get("requirements")
                return card, row[0] if row else written if isinstance(written, str) else "", at
        return None

    def save_employer(self, card: SavedPosting, requested_at: str, check: EmployerCheck, now: datetime) -> bool:
        """False when the card is gone or names another company or link by now; then nothing is written."""
        document = {"rules": RULES, "url": card.url, "company": card.company, "outcome": check.outcome,
                    "proofs": [asdict(proof) for proof in check.proofs]}
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                current = self._cards(connection).get(card.id)
                same = current is not None and (current[0].url, current[0].company) == (card.url, card.company)
                if same:
                    connection.execute("INSERT INTO employer_checks(position_id, checked_at, data) VALUES (?, ?, ?)",
                                       (card.id, _stamp(now), json.dumps(document, ensure_ascii=False, separators=(",", ":"))))
                    connection.execute("DELETE FROM employer_requests WHERE position_id = ? AND requested_at = ?", (card.id, requested_at))
                connection.execute("COMMIT")
            except sqlite3.Error:
                _rollback(connection)
                raise WorkRouteError("cannot write employer checks", code="workroute_write_failed") from None
        return same


class EmployerService:
    """The thread that answers requests. `setup` returns None while the check is switched off."""

    def __init__(self, paths: RunnerPaths, setup: Callable[[], EmployerSetup | None], *, probe: Probe = answers,
                 fetcher: Callable[[], Any] = PageFetcher, clock: Callable[[], datetime] | None = None,
                 search_pause: float = SEARCH_PAUSE_SECONDS, max_seconds: float = MAX_CHECK_SECONDS) -> None:
        self._paths = paths
        self._setup = setup
        self._probe = probe
        self._fetcher = fetcher
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._pause = search_pause
        self._max_seconds = max_seconds
        self._told: str | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="agent-runner-employers", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout)

    def step(self) -> str | None:
        """Answer at most one request; the outcome, or None when there was nothing to do or something is missing."""
        setup = self._setup()
        if setup is None:
            return None
        store = EmployerStore(setup.database)
        request = store.next_request()
        if request is None:
            return None
        [waiting] = missing_services([setup.services], self._probe)
        if waiting:
            self._tell(f"employer check waits for {', '.join(waiting)}")
            return None
        card, text, requested_at = request
        try:
            with runner_lock(self._paths):
                check = asyncio.run(self._check(setup, card, text))
        except RunnerBusy:
            return None  # a run is using the model
        store.save_employer(card, requested_at, check, self._clock())
        self._tell(f"employer check: {check.outcome}", again=True)
        return check.outcome

    async def _check(self, setup: EmployerSetup, card: SavedPosting, text: str) -> EmployerCheck:
        try:
            async with asyncio.timeout(self._max_seconds):
                async with setup.tools() as tools, setup.model() as model:
                    return await check_employer(card, text, tools=_Paced(tools, self._pause), model=model, fetch=self._fetcher().get)
        except TimeoutError:
            return EmployerCheck("unavailable", notes=("timeout",))
        except RunnerError as error:  # the model or the search stopped in the middle
            self._tell(f"employer check: {error.code}", again=True)
            return EmployerCheck("unavailable", notes=(error.code,))

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.step()
            except RunnerError as error:
                self._tell(f"{error.code}: {error.message}")
            except Exception as error:  # the API must stay up whatever a foreign page does
                self._tell(f"employer check failed: {type(error).__name__}")
            self._stop.wait(POLL_SECONDS)

    def _tell(self, text: str, *, again: bool = False) -> None:
        """The same trouble is written once, not every five seconds. Never a company or a job."""
        if again or text != self._told:
            print(f"agent-runner serve: {text}", file=sys.stderr, flush=True)
        self._told = text


class _Paced:
    """Keeps a pause between searches, like the agent loop does."""

    def __init__(self, tools: SearchTools, pause: float) -> None:
        self._tools = tools
        self._pause = pause
        self._first = True

    async def web_search(self, arguments: Mapping[str, Any]) -> Any:
        if not self._first:
            await asyncio.sleep(self._pause)
        self._first = False
        return await self._tools.web_search(arguments)
