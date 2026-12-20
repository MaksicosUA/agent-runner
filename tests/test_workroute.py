"""Work Route storage layer: cards, the app's own check, and the no-touch rule for existing rows."""

import dataclasses
import hashlib
import json
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path

from agent_runner.domain import AgentItem, Source
from agent_runner.errors import WorkRouteError, WorkRouteInvalid
from agent_runner.workroute import (
    MAX_CARD_BYTES,
    MAX_ID_BYTES,
    MAX_REQUIREMENTS_CHARS,
    MAX_TITLE_BYTES,
    STATUS_NEW,
    UNKNOWN,
    KnownCard,
    WorkRouteDb,
    card_from_item,
    card_id,
    validate_card,
)

DAY = date(2026, 12, 20)
RUN_ID = "r-test"
URL = "https://jobs.example/1?utm=x"
CANONICAL = "https://jobs.example/1"


def make_db(folder: Path) -> Path:
    """A database built exactly the way the app builds it."""
    path = folder / "work-route.sqlite3"
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(
            "PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;"
            "CREATE TABLE IF NOT EXISTS positions(id TEXT PRIMARY KEY NOT NULL, data TEXT NOT NULL);"
        )
    finally:
        connection.close()
    return path


def make_item(**changes) -> AgentItem:
    item = AgentItem(
        title="Junior Python Developer",
        summary="Python, FastAPI, PostgreSQL. Remote.",
        relevance="Стек совпадает.",
        skills_match=("Python", "FastAPI"),
        skills_gap=("Kubernetes",),
        facts={
            "company": "Acme",
            "kind": "vacancy",
            "format": "Remote",
            "country": "Украина",
            "language": "English",
            "spoken": "yes",
            "salary": "1500 USD",
        },
        sources=(Source(
            url=URL,
            title="Acme",
            published_at="2026-12-19",
            canonical_url=CANONICAL,
        ),),
        tags=("jobs",),
    )
    return dataclasses.replace(item, **changes)


def rows(path: Path) -> dict[str, dict]:
    """id -> parsed `data`, read with a plain connection."""
    connection = sqlite3.connect(str(path))
    try:
        found = connection.execute("SELECT id, data FROM positions").fetchall()
    finally:
        connection.close()
    return {row_id: json.loads(data) for row_id, data in found}


def card(**changes) -> dict[str, str]:
    return card_from_item(make_item(**changes), run_id=RUN_ID, day=DAY)


class CardTests(unittest.TestCase):
    def test_card_from_item_builds_the_fifteen_fields(self):
        built = card()
        self.assertEqual(
            list(built),
            ["id", "company", "title", "url", "published", "kind", "format", "country",
             "language", "spoken", "requirements", "salary", "status", "risks", "notes"],
        )
        self.assertTrue(all(isinstance(value, str) for value in built.values()))
        self.assertEqual(built["status"], STATUS_NEW)
        self.assertEqual(built["kind"], "Вакансия")
        self.assertEqual(built["format"], "Полностью remote")
        self.assertEqual(built["spoken"], "Да")
        self.assertEqual(built["published"], "2026-12-19")
        self.assertEqual(built["url"], URL)
        self.assertEqual(built["company"], "Acme")
        self.assertEqual(built["title"], "Junior Python Developer")
        self.assertEqual(built["requirements"], "Python, FastAPI, PostgreSQL. Remote.")
        self.assertEqual(built["salary"], "1500 USD")
        self.assertEqual(built["risks"], UNKNOWN)
        for key in ("next", "due", "verdict"):
            self.assertNotIn(key, built)

    def test_card_id_comes_from_the_canonical_url(self):
        ident = card_id(make_item())
        self.assertTrue(ident.startswith("af-"))
        self.assertEqual(len(ident), 35)
        self.assertEqual(ident, "af-" + hashlib.sha256(CANONICAL.encode("utf-8")).hexdigest()[:32])
        self.assertEqual(card_id(make_item(title="Senior Python Developer")), ident)

    def test_missing_facts_become_unknown(self):
        built = card(facts={})
        for key in ("company", "country", "language", "salary", "kind", "spoken", "format"):
            self.assertEqual(built[key], UNKNOWN, key)
        self.assertEqual(built["risks"], "Зарплата не указана")

        built = card(facts={"risks": "Только B2B"})
        self.assertEqual(built["risks"], "Только B2B; Зарплата не указана")

        built = card(facts={"risks": "Только B2B", "salary": "1500 USD"})
        self.assertEqual(built["risks"], "Только B2B")

        self.assertEqual(card()["risks"], UNKNOWN)

        undated = make_item(facts={}, sources=(Source(url=URL, title="Acme"),))
        self.assertEqual(card_from_item(undated, run_id=RUN_ID, day=DAY)["published"], UNKNOWN)
        self.assertEqual(card(facts={"published": "2026-12-18"})["published"], "2026-12-18")

    def test_normalizers(self):
        for value in ("Проект", "freelance"):
            self.assertEqual(card(facts={"kind": value})["kind"], "Проект", value)
        self.assertEqual(card(facts={"spoken": "ні"})["spoken"], "Нет")
        self.assertEqual(card(facts={"spoken": "maybe"})["spoken"], UNKNOWN)
        self.assertEqual(card(facts={"format": "Hybrid, Berlin"})["format"], "Hybrid, Berlin")

    def test_notes_lines(self):
        built = card()
        lines = built["notes"].split("\n")
        self.assertEqual(lines[0], "Стек совпадает.")
        self.assertIn("Совпадает: Python, FastAPI", lines)
        self.assertIn("Не хватает: Kubernetes", lines)
        self.assertIn(f"Источники: {URL}", lines)
        self.assertEqual(lines[-1], "Agent Feeds · 2026-12-20 · r-test")

        plain = card(skills_match=(), skills_gap=())
        self.assertNotIn("Совпадает: ", plain["notes"])
        self.assertNotIn("Не хватает: ", plain["notes"])

    def test_a_long_summary_is_cut(self):
        built = card(summary="x" * 70000)
        self.assertEqual(len(built["requirements"]), MAX_REQUIREMENTS_CHARS)
        self.assertTrue(built["requirements"].endswith("…"))
        self.assertEqual(validate_card(built), built["id"])

    def test_an_item_without_sources_is_invalid(self):
        with self.assertRaises(WorkRouteInvalid):
            card_from_item(make_item(sources=()), run_id=RUN_ID, day=DAY)


class ValidateTests(unittest.TestCase):
    def test_validate_card_refuses_bad_cards(self):
        good = card()
        self.assertEqual(validate_card(good), good["id"])

        with self.assertRaises(WorkRouteInvalid):
            validate_card([("id", "a"), ("title", "t")])
        with self.assertRaises(WorkRouteInvalid):
            validate_card({"id": "a", "title": "t", "x": 1})
        with self.assertRaises(WorkRouteInvalid):
            validate_card({"title": "t"})
        with self.assertRaises(WorkRouteInvalid):
            validate_card({"id": "", "title": "t"})
        with self.assertRaises(WorkRouteInvalid):
            validate_card({"id": "a" * (MAX_ID_BYTES + 1), "title": "t"})
        with self.assertRaises(WorkRouteInvalid):
            validate_card({"id": "a", "title": "  "})
        with self.assertRaises(WorkRouteInvalid):
            validate_card({"id": "a", "title": "я" * (MAX_TITLE_BYTES // 2 + 1)})
        with self.assertRaises(WorkRouteInvalid):
            validate_card({"id": "a", "title": "t", "notes": "x" * MAX_CARD_BYTES})

        self.assertEqual(validate_card({"id": "a", "title": "я" * (MAX_TITLE_BYTES // 2)}), "a")


class DatabaseTests(unittest.TestCase):
    def test_insert_cards_stores_the_compact_json(self):
        with tempfile.TemporaryDirectory() as folder:
            path = make_db(Path(folder))
            built = card()
            self.assertEqual(WorkRouteDb(path).insert_cards([built]), [built["id"]])

            stored = rows(path)
            self.assertEqual(list(stored), [built["id"]])
            self.assertEqual(stored[built["id"]], built)

            connection = sqlite3.connect(str(path))
            try:
                data = connection.execute("SELECT data FROM positions").fetchone()[0]
            finally:
                connection.close()
            self.assertEqual(data, json.dumps(built, ensure_ascii=False, separators=(",", ":")))
            self.assertNotIn('", "', data)
            self.assertNotIn('": "', data)
            self.assertIn("Совпадает", data)
            self.assertNotIn("\\u0421", data)

    def test_an_existing_row_is_left_untouched(self):
        with tempfile.TemporaryDirectory() as folder:
            path = make_db(Path(folder))
            built = card()
            edited = dict(built, status="Откликнулся", notes="Мои правки")
            connection = sqlite3.connect(str(path))
            try:
                connection.execute(
                    "INSERT INTO positions(id, data) VALUES (?, ?)",
                    (built["id"], json.dumps(edited, ensure_ascii=False)),
                )
                connection.commit()
            finally:
                connection.close()

            self.assertEqual(WorkRouteDb(path).insert_cards([built]), [])
            self.assertEqual(rows(path)[built["id"]], edited)

    def test_the_same_card_twice_in_one_batch(self):
        with tempfile.TemporaryDirectory() as folder:
            path = make_db(Path(folder))
            built = card()
            inserted = WorkRouteDb(path).insert_cards([built, dict(built)])
            self.assertEqual(inserted, [built["id"]])
            self.assertEqual(len(rows(path)), 1)

    def test_one_invalid_card_writes_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            path = make_db(Path(folder))
            with self.assertRaises(WorkRouteInvalid):
                WorkRouteDb(path).insert_cards([card(), {"id": "", "title": "t"}])
            self.assertEqual(rows(path), {})

    def test_known_cards_reads_newest_first_and_skips_bad_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            path = make_db(Path(folder))
            stored = [
                ("old", json.dumps(
                    {"id": "old", "title": "Старая", "company": "Acme", "url": "u1", "status": "Новые"},
                    ensure_ascii=False)),
                ("new", json.dumps(
                    {"id": "new", "title": "Новая", "company": "Acme", "url": "u2", "status": "Откликнулся"},
                    ensure_ascii=False)),
                ("broken", "not json"),
                ("list", "[1]"),
                ("sparse", json.dumps({"id": "sparse", "title": "Без полей"}, ensure_ascii=False)),
            ]
            connection = sqlite3.connect(str(path))
            try:
                connection.executemany("INSERT INTO positions(id, data) VALUES (?, ?)", stored)
                connection.commit()
            finally:
                connection.close()

            db = WorkRouteDb(path)
            found = db.known_cards()
            self.assertEqual(db.skipped, 2)
            self.assertEqual([item.id for item in found], ["sparse", "new", "old"])
            self.assertEqual(found[0], KnownCard(
                id="sparse", title="Без полей", company="", url="", status=""))
            self.assertEqual(found[1], KnownCard(
                id="new", title="Новая", company="Acme", url="u2", status="Откликнулся"))
            self.assertEqual(found[2], KnownCard(
                id="old", title="Старая", company="Acme", url="u1", status="Новые"))

    def test_a_missing_database_is_not_created(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "work-route.sqlite3"
            db = WorkRouteDb(path)
            with self.assertRaises(WorkRouteError) as caught:
                db.known_cards()
            self.assertEqual(caught.exception.code, "workroute_unavailable")
            with self.assertRaises(WorkRouteError) as caught:
                db.insert_cards([card()])
            self.assertEqual(caught.exception.code, "workroute_unavailable")
            self.assertFalse(path.exists())

    def test_a_database_without_the_positions_table(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "work-route.sqlite3"
            connection = sqlite3.connect(str(path))
            try:
                connection.executescript("CREATE TABLE IF NOT EXISTS other(id TEXT PRIMARY KEY NOT NULL);")
            finally:
                connection.close()

            with self.assertRaises(WorkRouteError) as caught:
                WorkRouteDb(path).known_cards()
            self.assertEqual(caught.exception.code, "workroute_unavailable")
            with self.assertRaises(WorkRouteError) as caught:
                WorkRouteDb(path).insert_cards([card()])
            self.assertEqual(caught.exception.code, "workroute_unavailable")

    def test_a_locked_database_fails_the_write(self):
        with tempfile.TemporaryDirectory() as folder:
            path = make_db(Path(folder))
            blocker = sqlite3.connect(str(path), timeout=0.1, isolation_level=None)
            blocker.execute("BEGIN IMMEDIATE")
            try:
                with self.assertRaises(WorkRouteError) as caught:
                    WorkRouteDb(path, timeout=0.1).insert_cards([card()])
            finally:
                blocker.execute("ROLLBACK")
                blocker.close()
            self.assertEqual(caught.exception.code, "workroute_write_failed")
            self.assertEqual(rows(path), {})

    def test_the_journal_mode_is_untouched(self):
        with tempfile.TemporaryDirectory() as folder:
            path = make_db(Path(folder))
            WorkRouteDb(path).insert_cards([card()])
            connection = sqlite3.connect(str(path))
            try:
                mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
            finally:
                connection.close()
            self.assertEqual(mode, "wal")

    def test_error_messages_never_leak_the_path(self):
        with tempfile.TemporaryDirectory() as folder:
            path = make_db(Path(folder))
            missing = Path(folder) / "absent.sqlite3"
            no_table = Path(folder) / "no-table.sqlite3"
            sqlite3.connect(str(no_table)).close()
            blocker = sqlite3.connect(str(path), timeout=0.1, isolation_level=None)
            blocker.execute("BEGIN IMMEDIATE")
            try:
                actions = (
                    lambda: WorkRouteDb(missing).known_cards(),
                    lambda: WorkRouteDb(missing).insert_cards([card()]),
                    lambda: WorkRouteDb(path, timeout=0.1).insert_cards([card()]),
                    lambda: WorkRouteDb(no_table).known_cards(),
                )
                for action in actions:
                    with self.assertRaises(WorkRouteError) as caught:
                        action()
                    message = caught.exception.message
                    self.assertNotIn(str(path), message)
                    self.assertNotIn(str(missing), message)
                    self.assertNotIn(str(no_table), message)
                    self.assertNotIn(folder, message)
                    self.assertNotIn("sqlite", message.lower())
                    self.assertNotIn("SELECT", message)
                    self.assertNotIn("INSERT", message)
            finally:
                blocker.execute("ROLLBACK")
                blocker.close()

    def test_an_empty_batch_never_opens_the_database(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "work-route.sqlite3"
            self.assertEqual(WorkRouteDb(path).insert_cards([]), [])
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
