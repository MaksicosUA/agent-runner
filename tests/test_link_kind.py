"""A page about a person or a list of jobs never becomes a card; a single job always may."""

import json
import unittest

from agent_runner.answer import AnswerChecker
from agent_runner.agent_loop import AgentLoop
from agent_runner.domain import RejectReason, SearchHit, SearchResult
from agent_runner.ledger import UrlLedger
from agent_runner.link_kind import LinkKind, link_kind
from tests.fakes import FakeModel, FakeSearchTools, ManualClock, example_task
from tests.test_free_gaps import PROFILE, item, workroute_task

PERSON = (
    "https://jobs.example/resumes/1234567/",
    "https://jobs.example/resumes/1234567/?puid=12",
    "https://market.example/freelancer/43-Garden-Automation-Planner-roses",
    "https://board.example/en/candidates/backend-developer-42",
    "https://board.example/cv/42",
)
JOB_LISTS = (
    "https://board.example/vacancies/?category=Gardening&remote",
    "https://board.example/vacancies/?remote&category=Gardening",
    "https://board.example/vacancies/?category=Gardening&exp=5-9",
    "https://board.example/vacancies/?search=%D0%AE%D1%80%D0%B8%D1%81%D1%82&city=remote",
    "https://board.example/jobs/",
    "https://board.example/remote-gardening-jobs/",
    "https://board.example/remote-gardening-jobs-in-europe/",
    "https://board.example/jobs/remote-rose-garden-planner-jobs",
)
SINGLE_JOBS = (
    "https://board.example/jobs/100200-garden-planner-greenhouses/",
    "https://board.example/companies/acme/vacancies/100300/",
    "https://board.example/companies/acme/jobs/garden-applied-planner",
    "https://board.example/company123/vacancy456",
    "https://acme.example/careers?gh_jid=4012345",  # one job inside the company's list page
    "https://acme.example/jobs/?id=77",
    "https://acme.example/careers#backend-developer",
    "https://board.example/jobs/garden-planner-remote-in-town-worker-jobs",  # the company is called "Worker Jobs"
    "https://board.example/jobs/candidates/77",  # below the jobs part of the site
    "https://market.example/projekte/42-Garden-Automation",
    "https://board.example/jobs/resume-parser-engineer",
    "https://board.example/resume-parser-engineer-42",
)


class LinkKindTests(unittest.TestCase):
    def test_addresses(self):
        for kind, urls in ((LinkKind.PERSON, PERSON), (LinkKind.JOB_LIST, JOB_LISTS), (LinkKind.UNKNOWN, SINGLE_JOBS)):
            for url in urls:
                with self.subTest(url=url):
                    self.assertEqual(kind, link_kind(url))

    def test_a_title_can_tell_a_person_when_the_address_does_not(self):
        url = "https://board.example/p/42"
        for title in ("Резюме «Python developer», дистанційно", "Іван шукає роботу", "Lebenslauf Python-Entwickler"):
            with self.subTest(title=title):
                self.assertEqual(LinkKind.PERSON, link_kind(url, title))
        for title in ("Python developer", "Acme шукає розробника", "Розробник парсера резюме", "CV Engineer"):
            with self.subTest(title=title):
                self.assertEqual(LinkKind.UNKNOWN, link_kind(url, title))


def ledger(*urls: str, title: str = "Page") -> UrlLedger:
    log = UrlLedger()
    log.record_search(SearchResult(
        hits=tuple(SearchHit(url=url, canonical_url=url, title=title, published_at=None) for url in urls),
        llm_text="UNTRUSTED results",
    ))
    return log


def check(*urls: str, jobs_only: bool = True, title: str = "Page"):
    checker = AnswerChecker(profile=PROFILE, ledger=ledger(*urls, title=title), max_items=9, jobs_only=jobs_only)
    return checker.check({"items": [item(sources=[{"url": url, "title": "Vacancy"}]) for url in urls], "run_notes": ""})


class AnswerTests(unittest.TestCase):
    def test_people_and_lists_are_rejected_and_the_job_next_to_them_stays(self):
        checked = check(PERSON[2], JOB_LISTS[0], SINGLE_JOBS[0])
        self.assertEqual([SINGLE_JOBS[0]], [one.sources[0].url for one in checked.items])
        self.assertEqual([RejectReason.NOT_A_JOB] * 2, [one.reason for one in checked.rejected])
        self.assertIn("person", checked.rejected[0].detail)
        self.assertIn("list of jobs", checked.rejected[1].detail)

    def test_the_title_the_search_returned_counts(self):
        checked = check("https://board.example/p/42", title="Резюме «Python developer»")
        self.assertEqual([RejectReason.NOT_A_JOB], [one.reason for one in checked.rejected])

    def test_other_tasks_are_not_affected(self):
        checked = check(PERSON[0], JOB_LISTS[0], jobs_only=False)
        self.assertEqual(2, len(checked.items))

    def test_the_loop_turns_the_rule_on_for_work_route_only(self):
        for task, kept in ((workroute_task(), 0), (example_task(), 1)):
            with self.subTest(sink=task.output.sink):
                loop = AgentLoop(model=FakeModel([]), tools=FakeSearchTools(), task=task, profile=PROFILE,
                                 clock=ManualClock(), max_output_tokens=1000)
                loop.ledger.record_search(SearchResult(
                    hits=(SearchHit(url=PERSON[0], canonical_url=PERSON[0], title="Page", published_at=None),),
                    llm_text="UNTRUSTED results",
                ))
                raw = json.dumps({"items": [item(sources=[{"url": PERSON[0], "title": "x"}])], "run_notes": ""})
                self.assertEqual(kept, len(loop._review.submit(raw).items))


if __name__ == "__main__":
    unittest.main()
