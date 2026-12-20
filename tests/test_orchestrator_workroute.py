"""A5-2b: a task with `output.sink: workroute` writes Work Route cards instead of Vault notes."""

import asyncio
from dataclasses import replace
from datetime import date
import json
from pathlib import Path
import sqlite3
from types import MappingProxyType
import unittest

from agent_runner.config import RunnerConfig, load_config
from agent_runner.domain import AgentItem, DigestSpec, RetentionSpec, Source
from agent_runner.errors import ConfigError
from agent_runner.orchestrator import Orchestrator, RunRequest
from agent_runner.workroute import card_from_item

from .fakes import FakeModel, FakeSearchTools, FakeVault, ManualClock, answer_json, calls, fixed, search_call, text
from .helpers import make_sandbox

DAY = date(2026, 12, 10)
DB_NAME = "work-route.sqlite3"
URL = "https://example.org/1-1"
TITLE = "Junior Python Developer"


# --- the Work Route database, as the app creates it --------------------------------------------------


def make_db(folder) -> Path:
    path = Path(folder) / DB_NAME
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            "PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;"
            "CREATE TABLE IF NOT EXISTS positions(id TEXT PRIMARY KEY NOT NULL, data TEXT NOT NULL);"
        )
    finally:
        connection.close()
    return path


def put_raw(path: Path, card_id: str, data: str) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute("INSERT OR REPLACE INTO positions(id, data) VALUES (?, ?)", (card_id, data))
        connection.commit()
    finally:
        connection.close()


def put(path: Path, card: dict) -> None:
    put_raw(path, card["id"], json.dumps(card, ensure_ascii=False))


def cards(path: Path) -> dict[str, dict]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute("SELECT id, data FROM positions").fetchall()
    finally:
        connection.close()
    return {card_id: json.loads(data) for card_id, data in rows}


# --- answers and seed cards --------------------------------------------------------------------------


def jobs_answer(*urls, title: str = TITLE, company: str = "Acme") -> str:
    item = {
        "title": title,
        "summary": "A remote vacancy for a junior Python developer at a small product team.",
        "relevance": "It builds on the Python skill from the profile.",
        "skills_match": ["python"],
        "skills_gap": [],
        "facts": {"company": company, "kind": "vacancy", "format": "remote", "salary": "1500 USD"},
        "sources": [{"url": url, "title": "Vacancy"} for url in urls],
        "tags": ["jobs"],
    }
    return json.dumps({"items": [item], "run_notes": ""})


def item_for(url: str, *, title: str = TITLE, company: str | None = "Acme") -> AgentItem:
    facts = {"kind": "vacancy", "format": "remote", "salary": "1500 USD"}
    if company is not None:
        facts["company"] = company
    return AgentItem(
        title=title,
        summary="A remote vacancy for a junior Python developer at a small product team.",
        relevance="It builds on the Python skill from the profile.",
        skills_match=("python",),
        skills_gap=(),
        facts=facts,
        sources=(Source(url=url, title="Vacancy"),),
        tags=("jobs",),
    )


def seed_card(title: str, *, company: str | None = "Acme", url: str) -> dict:
    """A valid card, as `card_from_item` would render one of the agent's items.

    Every card needs its own URL: `card_id` is derived from the first source, so two cards that share a URL
    would be one row.
    """
    return card_from_item(item_for(url, title=title, company=company), run_id="r-seed", day=DAY)


class WorkRouteSinkTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.paths = self.sandbox.paths
        self.vault = FakeVault()
        self.tools = FakeSearchTools()
        self.clock = ManualClock()
        self.db = make_db(self.sandbox.base)
        config = load_config(self.paths)
        jobs = replace(
            config.tasks["jobs"],
            output=replace(config.tasks["jobs"].output, sink="workroute", digest=DigestSpec(enabled=False)),
            retention=RetentionSpec(days=None),
            enabled=True,
        )
        tasks = dict(config.tasks)
        tasks["jobs"] = jobs
        self.config = RunnerConfig(tasks=MappingProxyType(tasks), models=config.models)

    # --- helpers ------------------------------------------------------------------------------------

    def orchestrator(self, model, *, with_db: bool = True) -> Orchestrator:
        return Orchestrator(
            paths=self.paths, config=self.config, vault=self.vault, tools_factory=fixed(self.tools),
            model_factory=fixed(model), clock=self.clock, workroute_db=self.db if with_db else None,
        )

    def run_task(self, agent, *, task: str = "jobs", **request) -> dict:
        request.setdefault("dry_run", False)
        return asyncio.run(self.orchestrator(agent).execute(RunRequest(task=task, **request)))

    def agent(self, *urls) -> FakeModel:
        return FakeModel(calls(search_call()), text(jobs_answer(*urls)))

    def user_message(self, model: FakeModel) -> str:
        return next(message.content for message in model.calls[0].messages if message.role == "user")

    def dedupe_entries(self) -> list[dict]:
        if not self.paths.dedupe_log.exists():
            return []
        lines = self.paths.dedupe_log.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    # --- 1. a write run ------------------------------------------------------------------------------

    def test_a_write_run_inserts_cards(self):
        record = self.run_task(self.agent(URL))
        self.assertEqual(record["status"], "succeeded")
        rows = cards(self.db)
        self.assertEqual(len(rows), 1)
        card = next(iter(rows.values()))
        self.assertEqual(card["company"], "Acme")
        self.assertEqual(card["status"], "Новые")
        self.assertIn(record["run_id"], card["notes"])
        self.assertEqual(record["positions"], [{"id": card["id"], "title": TITLE, "company": "Acme"}])
        self.assertEqual(record["summary"]["cards_created"], 1)
        self.assertEqual(record["summary"]["notes_created"], 0)
        self.assertEqual(record["notes"], [])
        self.assertEqual(self.vault.created, [])
        entries = self.dedupe_entries()
        self.assertTrue(entries)
        self.assertEqual({entry["task"] for entry in entries}, {"jobs"})

    # --- 2. a dry run --------------------------------------------------------------------------------

    def test_a_dry_run_writes_nothing(self):
        record = self.run_task(self.agent(URL), dry_run=True)
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual(cards(self.db), {})
        drafts = record["detail"]["cards"]
        self.assertEqual(len(drafts), 1)
        self.assertTrue(drafts[0]["id"].startswith("af-"))
        self.assertEqual(record["detail"]["accepted"][0]["card"], drafts[0]["id"])
        self.assertEqual(record["positions"], [])
        self.assertFalse(self.paths.dedupe_log.exists())

    # --- 3. the cards already there go into the prompt -------------------------------------------------

    def test_known_cards_go_into_the_prompt(self):
        put(self.db, seed_card("Old Role", company="OldCo", url="https://example.org/old-1"))
        put(self.db, seed_card("Solo Role", company=None, url="https://example.org/old-2"))
        model = self.agent(URL)
        self.run_task(model)
        message = self.user_message(model)
        self.assertIn("- Old Role — OldCo", message)
        self.assertIn("- Solo Role", message)
        self.assertNotIn("Solo Role — не указано", message)

    # --- 4. only the newest cards are listed -----------------------------------------------------------

    def test_only_the_newest_cards_are_listed(self):
        for index in range(160):
            put(self.db, seed_card(f"Role {index:03d}", company=None, url=f"https://example.org/role-{index:03d}"))
        model = self.agent(URL)
        self.run_task(model)
        message = self.user_message(model)
        self.assertIn("Role 159", message)
        self.assertIn("Role 010", message)
        self.assertNotIn("Role 009", message)

    # --- 5. a card with the same id --------------------------------------------------------------------

    def test_a_card_with_the_same_id_is_a_duplicate(self):
        put(self.db, seed_card("Another vacancy", url=URL))
        record = self.run_task(self.agent(URL))
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual(record["summary"]["cards_created"], 0)
        rows = cards(self.db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(next(iter(rows.values()))["title"], "Another vacancy")
        rejected = record["detail"]["rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["reason"], "duplicate")
        self.assertEqual(rejected[0]["detail"], "already in Work Route")

    # --- 6. the same company and title, another URL ----------------------------------------------------

    def test_the_same_company_and_title_is_a_duplicate(self):
        put(self.db, seed_card("Junior  Python developer", company="ACME", url="https://example.org/acme-1"))
        record = self.run_task(self.agent(URL))
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual(record["summary"]["cards_created"], 0)
        self.assertEqual(len(cards(self.db)), 1)
        rejected = record["detail"]["rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["reason"], "duplicate")
        self.assertEqual(rejected[0]["detail"], "already in Work Route")

    # --- 7. the same title, another company ------------------------------------------------------------

    def test_the_same_title_with_another_company_is_new(self):
        put(self.db, seed_card(TITLE, company="OtherCo", url="https://example.org/other-1"))
        record = self.run_task(self.agent(URL))
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual(record["summary"]["cards_created"], 1)
        self.assertEqual(len(cards(self.db)), 2)
        self.assertEqual(record["detail"]["rejected"], [])

    def test_the_placeholder_company_never_makes_a_duplicate(self):
        put(self.db, seed_card(TITLE, company="не указано", url="https://example.org/other-1"))
        model = FakeModel(calls(search_call()), text(jobs_answer(URL, company="не указано")))
        record = self.run_task(model)
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual(record["summary"]["cards_created"], 1)
        self.assertEqual(len(cards(self.db)), 2)

    # --- 8. the database is part of the configuration --------------------------------------------------

    def test_a_workroute_task_needs_a_database(self):
        orchestrator = self.orchestrator(FakeModel(), with_db=False)
        with self.assertRaises(ConfigError):
            asyncio.run(orchestrator.execute(RunRequest(task="jobs")))
        journals = list(self.paths.runs_dir.glob("*.json")) if self.paths.runs_dir.is_dir() else []
        self.assertEqual(journals, [])

    # --- 9. a missing database fails the run -----------------------------------------------------------

    def test_a_missing_database_fails_the_run(self):
        self.db.unlink()
        record = self.run_task(self.agent(URL))
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["error"], "workroute_unavailable")
        self.assertEqual(self.vault.created, [])
        self.assertFalse(self.paths.dedupe_log.exists())

    # --- 10. an unreadable row is skipped --------------------------------------------------------------

    def test_an_unreadable_card_is_skipped_with_a_warning(self):
        put_raw(self.db, "broken", "not json")
        record = self.run_task(self.agent(URL))
        self.assertEqual(record["status"], "succeeded")
        self.assertTrue(any("unreadable cards" in warning for warning in record["detail"]["warnings"]))
        self.assertEqual(record["summary"]["cards_created"], 1)

    # --- 11. a vault task is untouched ----------------------------------------------------------------

    def test_a_vault_task_is_unchanged(self):
        model = FakeModel(calls(search_call()), text(answer_json(URL)))
        record = self.run_task(model, task="tech-radar")
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual(len(self.vault.created), 2)
        self.assertTrue(record["digest_path"])
        self.assertEqual(record["positions"], [])
        self.assertEqual(record["summary"]["cards_created"], 0)
        self.assertEqual(cards(self.db), {})

    # --- 12. the record names the new fields ----------------------------------------------------------

    def test_the_record_names_positions_and_cards(self):
        record = self.run_task(self.agent(URL))
        self.assertIn("positions", record)
        self.assertIn("cards", record["detail"])
        self.assertIn("positions", record["detail"]["untrusted"])
        self.assertIn("cards", record["detail"]["untrusted"])

    # --- 13. the journal holds the record -------------------------------------------------------------

    def test_the_journal_holds_the_record(self):
        record = self.run_task(self.agent(URL))
        path = self.paths.runs_dir / f"{record['run_id']}.json"
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), record)


if __name__ == "__main__":
    unittest.main()
