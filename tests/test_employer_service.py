"""Requests of Work Route for an employer check: one at a time, under the runner lock, with the model at hand."""

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import unittest

from agent_runner.employer_service import EmployerService, EmployerSetup
from agent_runner.errors import ConfigError, ModelError, SearchServerError, WorkRouteError
from agent_runner.journal import runner_lock
from agent_runner.page_fetch import Page
from agent_runner.server import _employer_setup
from tests.fakes import FakeModel, HangingModel, fixed, text
from tests.helpers import make_sandbox
from tests.test_employer_check import BODY, JOB, JOBS, SITE, Tools, html

SCHEMA = """
CREATE TABLE positions(id TEXT PRIMARY KEY NOT NULL, data TEXT NOT NULL);
CREATE TABLE posting_texts(position_id TEXT NOT NULL, url TEXT NOT NULL, saved_at TEXT NOT NULL, text TEXT NOT NULL, PRIMARY KEY(position_id, url));
CREATE TABLE employer_requests(position_id TEXT PRIMARY KEY NOT NULL, requested_at TEXT NOT NULL);
CREATE TABLE employer_checks(id INTEGER PRIMARY KEY AUTOINCREMENT, position_id TEXT NOT NULL, checked_at TEXT NOT NULL, data TEXT NOT NULL);
"""
PICK = json.dumps({"site": 1, "careers": [], "complaints": []})
PAGES = {
    SITE: html('<a href="/careers">Careers</a>'),
    JOBS: html('<a href="/careers/42">Greenhouse Gardener</a>'),
    JOB: html(BODY),
}


class EmployerServiceTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.path = self.sandbox.base / "work-route.sqlite3"
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)
        self.model = FakeModel(text(PICK), text(PICK), text(PICK))
        self.tools = Tools(SITE)
        self.down = set()
        self.on = True
        self.service = self.make()

    def make(self, **options):
        return EmployerService(self.sandbox.paths, self.setup_check, probe=lambda url: url not in self.down, fetcher=lambda: self,
                               clock=lambda: datetime(2026, 12, 30, 9, 0, tzinfo=timezone.utc), search_pause=0, **options)

    def setup_check(self):
        if not self.on:
            return None
        return EmployerSetup(self.path, lambda: fixed(self.model)(None), lambda: fixed(self.tools)(None), {"search": "S", "model": "M"})

    def get(self, url, *, json=False):  # stands for the page fetcher
        return Page(url, 200, PAGES[url]) if url in PAGES else Page(url, 404)

    def card(self, ident="1", at="2026-12-30T08:59:00Z", **changes):
        data = {"id": ident, "title": "Greenhouse Gardener", "company": "Greenleaf", "url": "https://jobs.example.org/42", "requirements": BODY} | changes
        self.db.execute("INSERT OR REPLACE INTO positions VALUES (?, ?)", (ident, json.dumps(data)))
        if at:
            self.db.execute("INSERT OR REPLACE INTO employer_requests VALUES (?, ?)", (ident, at))

    def rows(self, table):
        return self.db.execute(f"SELECT * FROM {table}").fetchall()

    def test_a_request_is_answered_with_proofs(self):
        self.card()
        before = self.rows("positions")
        self.assertEqual(self.service.step(), "confirmed")
        [(_, ident, at, data)] = self.rows("employer_checks")
        data = json.loads(data)
        self.assertEqual((ident, at, data["outcome"], data["company"], data["url"]),
                         ("1", "2026-12-30T09:00:00Z", "confirmed", "Greenleaf", "https://jobs.example.org/42"))
        self.assertEqual([(proof["code"], proof["url"]) for proof in data["proofs"]], [("site", SITE), ("job", JOB)])
        self.assertEqual((self.rows("employer_requests"), self.rows("positions")), ([], before))
        self.assertIsNone(self.service.step())

    def test_the_saved_text_is_used_before_the_card(self):
        self.card(requirements="Something the user wrote")
        self.db.execute("INSERT INTO posting_texts VALUES ('1', 'https://jobs.example.org/42', 't', ?)", (BODY,))
        self.assertEqual(self.service.step(), "confirmed")

    def test_the_oldest_request_first_and_one_per_step(self):
        self.card("1", at="2026-12-30T08:59:00Z")
        self.card("2", at="2026-12-30T08:00:00Z")
        self.service.step()
        self.assertEqual([row[1] for row in self.rows("employer_checks")], ["2"])
        self.assertEqual([row[0] for row in self.rows("employer_requests")], ["1"])

    def test_it_waits_while_the_model_or_the_search_is_down(self):
        self.card()
        for down in ({"M"}, {"S"}):
            self.down = down
            self.assertIsNone(self.service.step())
        self.assertEqual((len(self.rows("employer_requests")), self.tools.queries), (1, []))
        self.down = set()
        self.assertEqual(self.service.step(), "confirmed")

    def test_it_waits_while_a_run_uses_the_model_and_gives_the_lock_back(self):
        self.card()
        with runner_lock(self.sandbox.paths):
            self.assertIsNone(self.service.step())
        self.assertEqual(len(self.rows("employer_requests")), 1)
        self.assertEqual(self.service.step(), "confirmed")
        with runner_lock(self.sandbox.paths):
            pass

    def test_trouble_in_the_middle_is_an_answer_too(self):
        for model, tools in ((FakeModel(ModelError("down", code="model_unreachable")), Tools(SITE)), (HangingModel(), Tools(SITE)),
                             (FakeModel(), Tools(fail=True))):
            with self.subTest(type(model).__name__):
                self.card()
                self.model, self.tools = model, tools
                self.assertEqual(self.make(max_seconds=0.2).step(), "unavailable")
                self.assertEqual(self.rows("employer_requests"), [])

    def test_a_search_server_that_does_not_start(self):
        self.card()

        def broken():
            raise SearchServerError("the search server could not be started")
        self.setup_check = lambda: EmployerSetup(self.path, lambda: fixed(self.model)(None), broken, {})
        self.assertEqual(self.make().step(), "unavailable")

    def test_a_card_that_changed_meanwhile_keeps_its_request(self):
        self.card()
        original = self.get

        def get(url, *, json=False):
            db = sqlite3.connect(self.path)
            with db:
                db.execute("UPDATE positions SET data = replace(data, 'Greenleaf', 'Redwood')")
            db.close()
            return original(url)
        self.get = get
        self.service.step()
        self.assertEqual((self.rows("employer_checks"), len(self.rows("employer_requests"))), ([], 1))

    def test_a_deleted_card_and_a_new_request_during_the_check(self):
        self.db.execute("INSERT INTO employer_requests VALUES ('gone', 't')")
        self.assertIsNone(self.service.step())
        self.assertEqual(self.rows("employer_requests"), [])
        self.card(at="2026-12-30T08:59:00Z")
        original = self.get

        def get(url, *, json=False):
            db = sqlite3.connect(self.path)
            with db:
                db.execute("UPDATE employer_requests SET requested_at = 'later'")
            db.close()
            return original(url)
        self.get = get
        self.service.step()
        self.assertEqual((len(self.rows("employer_checks")), len(self.rows("employer_requests"))), (1, 1))

    def test_off_and_older_databases(self):
        self.card()
        self.on = False
        self.assertIsNone(self.service.step())
        self.on = True
        self.db.execute("DROP TABLE employer_checks")
        with self.assertRaisesRegex(WorkRouteError, "1.8.0"):
            self.service.step()

    def test_messages_never_name_a_company(self):
        self.card()
        told = []
        self.service._tell = lambda message, again=False: told.append(message)
        self.service.step()
        self.assertEqual(told, ["employer check: confirmed"])


class SetupTests(unittest.TestCase):
    def test_the_switch_is_a_model_profile(self):
        paths = make_sandbox(self).paths
        base = ("knowledge_service:\n  command: [/opt/ks]\nsearch_server:\n  command: /opt/s\n  ready_url: http://127.0.0.1:9/healthz\n"
                "workroute:\n  db: /data/wr.sqlite3\n")
        paths.runner_file.write_text(base, encoding="utf-8")
        self.assertIsNone(_employer_setup(paths))
        paths.runner_file.write_text(base + "  employer_model: local-qwen\n", encoding="utf-8")
        setup = _employer_setup(paths)
        self.assertEqual((setup.database, dict(setup.services)), (Path("/data/wr.sqlite3"), {"search": "http://127.0.0.1:9/healthz"}))
        paths.runner_file.write_text(base + "  employer_model: none-such\n", encoding="utf-8")
        with self.assertRaises(ConfigError):
            _employer_setup(paths)


if __name__ == "__main__":
    unittest.main()
