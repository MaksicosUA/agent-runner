"""A5-3a: a vacancy (sink `workroute`) may name skills the profile does not hold in `skills_gap`."""

import dataclasses
from datetime import date
import json
import unittest

from agent_runner.agent_loop import AgentLoop
from agent_runner.answer import AnswerChecker
from agent_runner.context import FREE_GAPS_RULE, STRICT_SKILLS_RULE, build_messages
from agent_runner.domain import RejectReason, SearchHit, SearchResult, Skill, SkillsProfile
from agent_runner.ledger import UrlLedger
from tests.fakes import FakeModel, FakeSearchTools, ManualClock, example_task

PROFILE = SkillsProfile(
    skills=(
        Skill("Python", "senior"),
        Skill("RAG", "middle"),
        Skill("Kubernetes", "базовий"),
        Skill("MCP", "основний"),
    ),
    goals="",
    search_constraints="",
)
URL = "https://jobs.example/1"
TODAY = date(2026, 12, 10)


def ledger() -> UrlLedger:
    """A ledger that vouches for the one URL the items cite."""
    log = UrlLedger()
    log.record_search(SearchResult(
        hits=(SearchHit(url=URL, canonical_url=URL, title="Acme is hiring", published_at=None),),
        llm_text="UNTRUSTED results",
    ))
    return log


def item(**overrides) -> dict:
    raw = {
        "title": "Backend engineer at Acme",
        "summary": "Acme is hiring a backend engineer to run its Kubernetes clusters in production.",
        "relevance": "The role builds on the Python skill from the profile.",
        "skills_match": ["Python"],
        "skills_gap": [],
        "facts": {"company": "Acme"},
        "sources": [{"url": URL, "title": "Acme is hiring"}],
        "tags": ["jobs"],
    }
    raw.update(overrides)
    return raw


def answer(*items) -> str:
    return json.dumps({"items": list(items), "run_notes": ""})


def checker(free_gaps: bool) -> AnswerChecker:
    return AnswerChecker(profile=PROFILE, ledger=ledger(), max_items=5, free_gaps=free_gaps)


def workroute_task():
    task = example_task()
    return dataclasses.replace(task, output=dataclasses.replace(task.output, sink="workroute"))


def system_message(task) -> str:
    return build_messages(task, prompt="Find open roles.", profile=PROFILE, history_titles=[], day=TODAY)[0].content


class FreeGapTests(unittest.TestCase):
    def test_strict_rejects_a_gap_skill_outside_the_profile(self):
        checked = checker(free_gaps=False).check(json.loads(answer(item(skills_gap=["Go"]))))
        self.assertEqual((), checked.items)
        self.assertEqual((RejectReason.SKILL_NOT_IN_PROFILE,), tuple(one.reason for one in checked.rejected))

    def test_free_gaps_keeps_unknown_names_and_uses_the_profile_spelling(self):
        checked = checker(free_gaps=True).check(
            json.loads(answer(item(skills_gap=["Go", "kubernetes", "Docker"])))
        )
        self.assertEqual(1, len(checked.items))
        self.assertEqual(("Go", "Kubernetes", "Docker"), checked.items[0].skills_gap)

    def test_free_gaps_leaves_skills_match_strict(self):
        checked = checker(free_gaps=True).check(json.loads(answer(item(skills_match=["Go"]))))
        self.assertEqual((), checked.items)
        self.assertEqual((RejectReason.SKILL_NOT_IN_PROFILE,), tuple(one.reason for one in checked.rejected))

    def test_free_gaps_dedupes_case_insensitively(self):
        checked = checker(free_gaps=True).check(json.loads(answer(item(skills_gap=["Go", "go", " GO "]))))
        self.assertEqual(1, len(checked.items))
        self.assertEqual(("Go",), checked.items[0].skills_gap)

    def test_free_gaps_cleans_names_like_titles(self):
        checked = checker(free_gaps=True).check(
            json.loads(answer(item(skills_gap=["[[Go]]", "`rm -rf`", "###"])))
        )
        self.assertEqual(1, len(checked.items))
        self.assertEqual(("Go", "rm -rf"), checked.items[0].skills_gap)

    def test_free_gaps_still_drops_high_level_gap_skills(self):
        checked = checker(free_gaps=True).check(json.loads(answer(item(skills_gap=["MCP", "Go"]))))
        self.assertEqual(1, len(checked.items))
        self.assertEqual(("Go",), checked.items[0].skills_gap)

    def test_free_gaps_still_drops_from_skills_match_what_is_left_in_the_gap(self):
        checked = checker(free_gaps=True).check(
            json.loads(answer(item(skills_match=["Python", "RAG"], skills_gap=["RAG", "Go"])))
        )
        self.assertEqual(1, len(checked.items))
        self.assertEqual(("Python",), checked.items[0].skills_match)
        self.assertEqual(("RAG", "Go"), checked.items[0].skills_gap)


class SkillsRuleTests(unittest.TestCase):
    def test_vault_task_gets_the_strict_skills_rule(self):
        system = system_message(example_task())
        self.assertIn(STRICT_SKILLS_RULE, system)
        self.assertNotIn(FREE_GAPS_RULE, system)
        self.assertNotIn("{skills_rule}", system)

    def test_workroute_task_gets_the_free_gaps_rule(self):
        system = system_message(workroute_task())
        self.assertIn(FREE_GAPS_RULE, system)
        self.assertNotIn(STRICT_SKILLS_RULE, system)


class LoopWiringTests(unittest.TestCase):
    def test_agent_loop_passes_the_sink_to_the_checker(self):
        vault_loop = AgentLoop(
            model=FakeModel(), tools=FakeSearchTools(), task=example_task(), profile=PROFILE,
            clock=ManualClock(), max_output_tokens=1000,
        )
        self.assertFalse(vault_loop._review._checker._free_gaps)

        free_loop = AgentLoop(
            model=FakeModel(), tools=FakeSearchTools(), task=workroute_task(), profile=PROFILE,
            clock=ManualClock(), max_output_tokens=1000,
        )
        self.assertTrue(free_loop._review._checker._free_gaps)


if __name__ == "__main__":
    unittest.main()
