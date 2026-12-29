"""Which saved postings are checked and what is written. The tables are those Work Route 1.7.0 creates."""

import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agent_runner.errors import WorkRouteError
from agent_runner.page_fetch import Page
from agent_runner.posting_check import PostingCheck
from agent_runner.posting_service import MAX_BATCH, CheckStore, PostingService
from agent_runner.server import _postings_database
from tests.helpers import make_sandbox
from tests.test_posting_check import page, posting

SCHEMA = """
CREATE TABLE positions(id TEXT PRIMARY KEY NOT NULL, data TEXT NOT NULL);
CREATE TABLE check_requests(position_id TEXT PRIMARY KEY NOT NULL, requested_at TEXT NOT NULL);
CREATE TABLE checks(id INTEGER PRIMARY KEY AUTOINCREMENT, position_id TEXT NOT NULL, first_at TEXT NOT NULL, checked_at TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE posting_texts(position_id TEXT NOT NULL, url TEXT NOT NULL, saved_at TEXT NOT NULL, text TEXT NOT NULL, PRIMARY KEY(position_id, url));
CREATE TABLE kept(position_id TEXT PRIMARY KEY NOT NULL);
"""
NOW = datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix="agent-runner-test-")
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "work-route.sqlite3"
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)
        self.now = NOW
        self.ticks = 0.0
        self.pages = {}
        self.opened = []
        self.service = PostingService(lambda: self.path, clock=lambda: self.now, fetcher=lambda: self, monotonic=lambda: self.ticks)

    def get(self, url):  # stands for the page fetcher
        self.opened.append(url)
        return self.pages.get(url) or page(posting(validThrough="2027-06-01"))

    def card(self, ident, status="Новые", **changes):
        data = {"id": ident, "title": "Gardener", "company": f"Company {ident}", "url": f"https://jobs.example.org/{ident}", "status": status} | changes
        self.db.execute("INSERT OR REPLACE INTO positions VALUES (?, ?)", (ident, json.dumps(data)))

    def request(self, *idents, at="2026-12-29T14:59:00Z"):
        for ident in idents:
            self.db.execute("INSERT OR REPLACE INTO check_requests VALUES (?, ?)", (ident, at))

    def later(self, **delta):
        self.now += timedelta(**delta)
        self.ticks += timedelta(**delta).total_seconds()

    def rows(self, sql="SELECT position_id, data FROM checks ORDER BY id"):
        return self.db.execute(sql).fetchall()

    def verdicts(self):
        return [(ident, json.loads(data)["verdict"]) for ident, data in self.rows()]

    def test_new_cards_before_an_application_are_checked_once_a_day(self):
        self.card("1")
        self.card("2", status="Подходит")
        self.card("3", status="Созвон")
        self.card("4", url="")
        self.assertEqual(sorted(self.service.step()), ["1", "2"])
        self.later(hours=23)
        self.assertEqual(self.service.step(), [])
        self.later(hours=1, seconds=1)
        self.assertEqual(sorted(self.service.step()), ["1", "2"])
        self.assertEqual(len(self.rows()), 2)  # the same result only moves the time
        self.assertEqual(self.rows("SELECT DISTINCT first_at, checked_at FROM checks"), [("2026-12-29T15:00:00Z", "2026-12-30T15:00:01Z")])

    def test_cards_are_looked_for_every_ten_minutes_and_requests_at_once(self):
        self.assertEqual(self.service.step(), [])
        self.card("1")
        self.later(seconds=5)
        self.assertEqual(self.service.step(), [])
        self.request("1")
        self.assertEqual(self.service.step(), ["1"])
        self.assertEqual(self.rows("SELECT * FROM check_requests"), [])
        self.card("2")
        self.later(minutes=10)
        self.assertEqual(self.service.step(), ["2"])

    def test_a_request_covers_any_status_and_a_missing_link(self):
        self.card("1", status="Созвон")
        self.card("2", url="")
        self.request("1", "2", "deleted")
        self.assertEqual(sorted(self.service.step()), ["1", "2"])
        self.assertEqual(self.rows("SELECT * FROM check_requests"), [])
        data = {ident: json.loads(data) for ident, data in self.rows()}
        self.assertEqual((data["2"]["verdict"], data["2"]["problem"], data["2"]["url"]), ("unknown", "no_link", ""))

    def test_only_a_request_for_a_deleted_card(self):
        self.request("deleted")
        self.assertEqual(self.service.step(), [])
        self.assertEqual(self.rows("SELECT * FROM check_requests"), [])

    def test_a_new_request_during_the_check_is_not_lost(self):
        self.card("1")
        self.request("1")
        store = CheckStore(self.path)
        work = store.requested()
        self.request("1", at="2026-12-29T15:00:30Z")
        self.assertEqual(store.save(work, {"1": PostingCheck("open", "x", 200)}, NOW), ["1"])
        self.assertEqual(len(self.rows("SELECT * FROM check_requests")), 1)

    def test_a_closed_card_is_only_checked_again_on_request(self):
        self.card("1")
        self.pages["https://jobs.example.org/1"] = Page("https://jobs.example.org/1", 404)
        self.service.step()
        self.later(days=30)
        self.assertEqual(self.service.step(), [])
        self.request("1")
        self.pages.clear()
        self.assertEqual(self.service.step(), ["1"])
        self.assertEqual(self.verdicts(), [("1", "closed"), ("1", "open")])

    def test_a_refusing_site_is_asked_again_after_a_week(self):
        self.card("1")
        self.pages["https://jobs.example.org/1"] = Page("https://jobs.example.org/1", 403)
        self.assertEqual(self.service.step(), ["1"])
        self.later(days=6)
        self.assertEqual(self.service.step(), [])
        self.later(days=1)
        self.assertEqual(self.service.step(), ["1"])

    def test_a_day_without_internet_keeps_the_good_results(self):
        self.card("1")
        self.service.step()
        self.later(days=2)
        self.pages["https://jobs.example.org/1"] = Page("https://jobs.example.org/1", problem="unreachable")
        self.assertEqual(self.service.step(), [])
        self.assertEqual(self.verdicts(), [("1", "open")])
        opened = len(self.opened)
        self.later(minutes=11)
        self.service.step()
        self.assertEqual(len(self.opened), opened)  # not tried again within the hour
        self.later(hours=1)
        self.pages.clear()
        self.assertEqual(self.service.step(), ["1"])
        self.pages["https://jobs.example.org/1"] = Page("https://jobs.example.org/1", problem="unreachable")
        self.request("1")
        self.assertEqual(self.service.step(), ["1"])  # the user asked and gets the answer
        self.assertEqual(self.verdicts()[-1], ("1", "unknown"))

    def test_a_changed_link_is_checked_at_once_and_an_old_result_is_not_written(self):
        self.card("1")
        self.service.step()
        self.card("1", url="https://jobs.example.org/new")
        self.later(minutes=10)
        self.assertEqual(self.service.step(), ["1"])
        store = CheckStore(self.path)
        self.request("1")
        work = store.requested()
        self.card("1", url="https://jobs.example.org/newer")
        self.assertEqual(store.save(work, {"1": PostingCheck("open", "x", 200)}, NOW), [])
        self.assertEqual(len(self.rows("SELECT * FROM check_requests")), 1)

    def test_the_result_names_the_link_of_the_card_and_what_changed(self):
        self.card("1")
        link = "https://jobs.example.org/1"
        moved = page(posting(datePosted="2026-12-01"))
        self.pages[link] = Page("https://jobs.example.org/after-redirect", 200, moved.text)
        self.service.step()
        first = json.loads(self.rows()[0][1])
        self.assertEqual((first["url"], first["rules"], first["facts"]["posted"]), (link, 1, "2026-12-01"))
        self.assertNotIn("age_days", first["facts"])
        self.assertNotIn("text", first)
        for days in (1, 1):  # a renewed posting stays marked
            self.later(days=days, seconds=1)
            self.pages[link] = page(posting(datePosted="2026-12-28"))
            self.service.step()
        rows = [json.loads(data)["facts"].get("renewed") for _, data in self.rows()]
        self.assertEqual(rows, [None, True])

    def test_the_text_is_kept_once_per_link(self):
        self.card("1")
        link = "https://jobs.example.org/1"
        self.pages[link] = page(posting(description="<p>First <b>text</b></p>"))
        self.service.step()
        self.later(days=1, seconds=1)
        self.pages[link] = page(posting(description="Second"))
        self.service.step()
        self.assertEqual(self.rows("SELECT position_id, url, text FROM posting_texts"), [("1", link, "First text")])
        self.card("2")
        self.pages["https://jobs.example.org/2"] = Page("https://jobs.example.org/2", 404)
        self.card("3")
        self.pages["https://jobs.example.org/3"] = page(posting(description="ї" * 30000))
        self.later(minutes=10)
        self.service.step()
        texts = dict(self.rows("SELECT position_id, text FROM posting_texts"))
        self.assertEqual(sorted(texts), ["1", "3"])
        self.assertEqual(len(texts["3"].encode()), 20 * 1024)

    def test_positions_and_kept_are_never_written(self):
        self.card("1")
        self.card("2", status="Созвон")
        self.db.execute("INSERT INTO kept VALUES ('1')")
        self.db.execute("INSERT INTO positions VALUES ('bad', 'not json')")
        before = self.rows("SELECT * FROM positions ORDER BY id"), self.rows("SELECT * FROM kept")
        self.request("2")
        self.service.step()
        self.later(minutes=10)
        self.service.step()
        self.assertEqual((self.rows("SELECT * FROM positions ORDER BY id"), self.rows("SELECT * FROM kept")), before)

    def test_a_repeat_is_found_among_all_cards(self):
        self.card("1", company="Same", status="Созвон")
        self.card("2", company="Same")
        self.service.step()
        self.assertTrue(json.loads(self.rows()[0][1])["facts"]["repeated"])

    def test_batches_are_limited_and_the_longest_unchecked_come_first(self):
        for number in range(MAX_BATCH + 5):
            self.card(str(number))
        first = self.service.step()
        self.assertEqual(len(first), MAX_BATCH)
        self.later(minutes=10)
        self.assertEqual(len(self.service.step()), 5)
        self.later(hours=24)
        self.assertEqual(sorted(self.service.step()), sorted(first))

    def test_the_order_follows_the_last_check(self):
        with patch("agent_runner.posting_service.MAX_BATCH", 1):
            self.card("1")
            self.card("2")
            self.assertEqual(self.service.step(), ["2"])  # never checked: the newest card first
            self.later(minutes=10)
            self.assertEqual(self.service.step(), ["1"])
            self.later(minutes=10)
            self.request("2")
            self.service.step()
            self.later(hours=30)
            self.assertEqual(self.service.step(), ["1"])

    def test_messages_are_not_repeated(self):
        with contextlib.redirect_stderr(io.StringIO()) as log:
            for text, again in (("trouble", False), ("trouble", False), ("checked 1", True), ("checked 1", True), ("trouble", False)):
                self.service._tell(text, again=again)
        self.assertEqual([line.split(": ")[1] for line in log.getvalue().splitlines()], ["trouble", "checked 1", "checked 1", "trouble"])

    def test_an_older_database_or_none_is_a_clear_error(self):
        self.db.execute("DROP TABLE kept")
        with self.assertRaisesRegex(WorkRouteError, "1.7.0"):
            CheckStore(self.path).requested()
        self.path = self.path.with_name("none.sqlite3")
        with self.assertRaises(WorkRouteError):
            CheckStore(self.path).due(NOW)
        self.assertFalse(self.path.exists())

    def test_switched_off_nothing_is_read(self):
        self.card("1")
        service = PostingService(lambda: None, fetcher=lambda: self)
        self.assertEqual((service.step(), self.opened), ([], []))

    def test_the_thread_survives_trouble_and_tells_it_once(self):
        def broken():
            raise ValueError("secret text")
        service = PostingService(broken)
        told = []
        service._tell = lambda text, again=False: told.append(text)
        service._stop.wait = lambda seconds: service._stop.set()
        service._loop()
        self.assertEqual(told, ["posting check failed: ValueError"])


class SwitchTests(unittest.TestCase):
    def test_off_by_default(self):
        paths = make_sandbox(self).paths
        base = "knowledge_service:\n  command: [/opt/ks]\nsearch_server:\n  command: /opt/s\nworkroute:\n  db: /data/wr.sqlite3\n"
        paths.runner_file.write_text(base, encoding="utf-8")
        self.assertIsNone(_postings_database(paths))
        paths.runner_file.write_text(base + "  check_postings: true\n", encoding="utf-8")
        self.assertEqual(_postings_database(paths), Path("/data/wr.sqlite3"))


if __name__ == "__main__":
    unittest.main()
