"""Work Route cards: the storage layer for the `jobs` task.

The `jobs` task writes vacancies into the SQLite database of the user's desktop app «Рабочий маршрут»
(Tauri + rusqlite) instead of Vault notes. This module turns an `AgentItem` into a card, checks a card with
the app's own rules, reads the cards already stored and adds the new ones.

The app owns the file: it sets `journal_mode`, `synchronous` and the schema, and it keeps the user's edits
with UPDATE and DELETE. This module never does any of that. It only reads, and it only adds rows with
INSERT OR IGNORE, so a card the user has already edited is left exactly as it is. A wrong path fails instead
of leaving a new empty database behind, and no PRAGMA here changes anything on disk.
"""

import hashlib
import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .domain import AgentItem
from .errors import WorkRouteError, WorkRouteInvalid

UNKNOWN = "не указано"
STATUS_NEW = "Новые"
MAX_ID_BYTES = 128
MAX_TITLE_BYTES = 2000
MAX_CARD_BYTES = 60000
MAX_REQUIREMENTS_CHARS = 20000
MAX_NOTES_CHARS = 10000
MAX_FIELD_CHARS = 500
ID_PREFIX = "af-"

RISKS_NO_SALARY = "Зарплата не указана"
FORMAT_REMOTE = "Полностью remote"

_KINDS = {
    "vacancy": "Вакансия",
    "job": "Вакансия",
    "вакансия": "Вакансия",
    "вакансія": "Вакансия",
    "project": "Проект",
    "freelance": "Проект",
    "проект": "Проект",
    "фриланс": "Проект",
    "фріланс": "Проект",
}

_SPOKEN = {
    "yes": "Да",
    "true": "Да",
    "да": "Да",
    "так": "Да",
    "no": "Нет",
    "false": "Нет",
    "нет": "Нет",
    "ні": "Нет",
}

_REMOTE_FORMATS = frozenset({
    "remote",
    "full remote",
    "fully remote",
    "100% remote",
    "полностью remote",
    "удаленно",
    "удалённо",
    "віддалено",
})


def _cut(text: str, limit: int) -> str:
    """Keep at most `limit` characters, marking a cut with an ellipsis."""
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def _text(value: object) -> str:
    """A stored field: anything that is not a string reads as empty."""
    return value if isinstance(value, str) else ""


def _fact(item: AgentItem, key: str) -> str:
    value = item.facts.get(key, "")
    if not isinstance(value, str):
        return ""
    return _cut(value.strip(), MAX_FIELD_CHARS)


def _field(item: AgentItem, key: str) -> str:
    return _fact(item, key) or UNKNOWN


def _kind(value: str) -> str:
    return _KINDS.get(value.strip().casefold(), UNKNOWN)


def _spoken(value: str) -> str:
    return _SPOKEN.get(value.strip().casefold(), UNKNOWN)


def _format(value: str) -> str:
    text = _cut(value.strip(), MAX_FIELD_CHARS)
    if not text:
        return UNKNOWN
    if text.casefold() in _REMOTE_FORMATS:
        return FORMAT_REMOTE
    return text


def _risks(item: AgentItem, salary: str) -> str:
    parts: list[str] = []
    risks = _fact(item, "risks")
    if risks:
        parts.append(risks)
    if salary == UNKNOWN:
        parts.append(RISKS_NO_SALARY)
    return "; ".join(parts) or UNKNOWN


def _notes(item: AgentItem, *, run_id: str, day: date) -> str:
    lines = [
        item.relevance.strip(),
        ("Совпадает: " + ", ".join(item.skills_match)) if item.skills_match else "",
        ("Не хватает: " + ", ".join(item.skills_gap)) if item.skills_gap else "",
        "Источники: " + ", ".join(source.url for source in item.sources),
        f"Agent Feeds · {day.isoformat()} · {run_id}",
    ]
    return _cut("\n".join(line for line in lines if line.strip()), MAX_NOTES_CHARS)


def card_id(item: AgentItem) -> str:
    """A stable id of the card: the prefix plus the first 32 hex digits of the source URL hash."""
    if not item.sources:
        raise WorkRouteInvalid("the item has no source")
    source = item.sources[0]
    url = source.canonical_url or source.url
    return ID_PREFIX + hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]


def card_from_item(item: AgentItem, *, run_id: str, day: date) -> dict[str, str]:
    """One agent item as a Work Route card: a new dict of 15 string fields, in the app's order.

    `next`, `due` and `verdict` are left out on purpose: they belong to the user.
    """
    ident = card_id(item)
    source = item.sources[0]
    salary = _field(item, "salary")
    return {
        "id": ident,
        "company": _field(item, "company"),
        "title": item.title.strip(),
        "url": source.url,
        "published": _fact(item, "published") or _cut((source.published_at or "").strip(), MAX_FIELD_CHARS) or UNKNOWN,
        "kind": _kind(_fact(item, "kind")),
        "format": _format(_fact(item, "format")),
        "country": _field(item, "country"),
        "language": _field(item, "language"),
        "spoken": _spoken(_fact(item, "spoken")),
        "requirements": _cut(item.summary.strip(), MAX_REQUIREMENTS_CHARS),
        "salary": salary,
        "status": STATUS_NEW,
        "risks": _risks(item, salary),
        "notes": _notes(item, run_id=run_id, day=day),
    }


def _dump(card: Mapping[str, object]) -> str:
    """The compact JSON form the app stores in `data`."""
    return json.dumps(dict(card), ensure_ascii=False, separators=(",", ":"))


def validate_card(card: Mapping[str, object]) -> str:
    """The app's own check, run before every write. Returns the card id."""
    if not isinstance(card, Mapping):
        raise WorkRouteInvalid("the card is not an object")
    for value in card.values():
        if not isinstance(value, str):
            raise WorkRouteInvalid("every card value must be a string")

    ident = card.get("id")
    if not isinstance(ident, str) or not ident:
        raise WorkRouteInvalid("the card id is missing or empty")
    if len(ident.encode("utf-8")) > MAX_ID_BYTES:
        raise WorkRouteInvalid("the card id is too long")

    title = card.get("title")
    if not isinstance(title, str) or not title.strip():
        raise WorkRouteInvalid("the card title is missing or empty")
    if len(title.encode("utf-8")) > MAX_TITLE_BYTES:
        raise WorkRouteInvalid("the card title is too long")

    if len(_dump(card).encode("utf-8")) > MAX_CARD_BYTES:
        raise WorkRouteInvalid("the card is too large")

    return ident


@dataclass(frozen=True, slots=True)
class KnownCard:
    """What the runner needs to know about a card that is already in the database."""

    id: str
    title: str
    company: str
    url: str
    status: str


class WorkRouteDb:
    """Reads and adds cards in the Work Route database. One instance per call."""

    def __init__(self, path: Path, *, timeout: float = 5.0) -> None:
        self.path = path
        self.timeout = timeout
        self.skipped = 0

    def _connect(self) -> sqlite3.Connection:
        if not self.path.is_file():
            raise WorkRouteError("the Work Route database is missing")
        try:
            connection = sqlite3.connect(str(self.path), timeout=self.timeout, isolation_level=None)
        except sqlite3.Error:
            raise WorkRouteError("cannot open the Work Route database") from None
        try:
            columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(positions)")}
        except sqlite3.Error:
            connection.close()
            raise WorkRouteError("cannot open the Work Route database") from None
        if not {"id", "data"}.issubset(columns):
            connection.close()
            raise WorkRouteError("the Work Route database has no positions table")
        return connection

    def known_cards(self) -> list[KnownCard]:
        """Every card in the database, newest first. Unreadable rows are counted in `skipped`."""
        self.skipped = 0
        connection = self._connect()
        try:
            try:
                connection.execute("PRAGMA query_only=ON")
                found = connection.execute(
                    "SELECT id, data FROM positions ORDER BY rowid DESC").fetchall()
            except sqlite3.Error:
                raise WorkRouteError("cannot read the Work Route database") from None
        finally:
            connection.close()

        cards: list[KnownCard] = []
        for row_id, data in found:
            parsed: object = None
            if isinstance(data, str):
                try:
                    parsed = json.loads(data)
                except (ValueError, RecursionError):
                    parsed = None
            if not isinstance(parsed, dict):
                self.skipped += 1
                continue
            cards.append(KnownCard(
                id=_text(row_id),
                title=_text(parsed.get("title")),
                company=_text(parsed.get("company")),
                url=_text(parsed.get("url")),
                status=_text(parsed.get("status")),
            ))
        return cards

    def insert_cards(self, cards: Sequence[Mapping[str, str]]) -> list[str]:
        """Add the cards the database does not have yet; return their ids in input order.

        Every card is checked before the database is opened, so one bad card writes nothing at all.
        An id that is already there is left untouched and is not returned.
        """
        if not cards:
            return []
        payloads = [(validate_card(card), _dump(card)) for card in cards]

        connection = self._connect()
        inserted: list[str] = []
        try:
            try:
                # Inside the handler: a lock held by the app past `timeout` fails here, not later.
                connection.execute("BEGIN IMMEDIATE")
                for ident, data in payloads:
                    cursor = connection.execute(
                        "INSERT OR IGNORE INTO positions(id, data) VALUES (?, ?)", (ident, data))
                    if cursor.rowcount == 1:
                        inserted.append(ident)
                connection.execute("COMMIT")
            except sqlite3.Error:
                _rollback(connection)
                raise WorkRouteError(
                    "cannot write to the Work Route database", code="workroute_write_failed") from None
        finally:
            connection.close()
        return inserted


def _rollback(connection: sqlite3.Connection) -> None:
    try:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
    except sqlite3.Error:
        pass
