"""Stage 1 of the posting check on made-up pages. Every rule has a near miss that must not match."""

from datetime import datetime, timezone
import json
import unittest

from agent_runner.page_fetch import Page
from agent_runner.posting_check import SavedPosting, check_page, check_postings, job_postings, visible_text

NOW = datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc)
URL = "https://jobs.example.org/42"
FILLER = "<p>" + "We build garden tools and look for a person who likes plants. " * 6 + "</p>"


def posting(**changes) -> dict:
    return {"@context": "https://schema.org", "@type": "JobPosting", "title": "Gardener", "description": "<p>Water plants.</p>",
            "datePosted": "2026-12-15", "hiringOrganization": {"@type": "Organization", "name": "Example Ltd"}} | changes


def page(*blocks: object, body: str = FILLER, status: int = 200, heading: str = "Gardener at Example") -> Page:
    scripts = "".join(f'<script type="application/ld+json">{json.dumps(block)}</script>' for block in blocks)
    return Page(URL, status, f"<html><head><title>{heading}</title>{scripts}</head><body>{body}</body></html>")


def check(source: Page, title: str = "Gardener", company: str = "Example"):
    return check_page(source, title=title, company=company, now=NOW)


class ClosedTests(unittest.TestCase):
    def test_a_missing_page_is_closed(self):
        for status in (404, 410):
            result = check(Page(URL, status))
            self.assertEqual((result.verdict, result.reasons[0].code), ("closed", "C1"))

    def test_valid_through(self):
        cases = {
            "2026-12-27": "closed", "2026-12-27T00:00:00": "closed", "2026-12-29T14:59:00+00:00": "closed",
            "2026-12-29T14:59:00": "closed",
            "2026-12-29": "open", "2026-12-28": "closed", "2026-12-29T00:00:00": "open", "2026-12-29T15:01:00Z": "open",
            "2027-01-10": "open", "soon": "open", "": "open",
        }
        for value, expected in cases.items():
            with self.subTest(value):
                self.assertEqual(check(page(posting(validThrough=value))).verdict, expected)

    def test_the_visible_text_says_closed(self):
        for text in ("This job is no longer active.", "This position has been filled", "No longer accepting applications",
                     "We are no longer reviewing new applications.", "Applications are closed.",
                     "Ця вакансія закрита.", "Вакансія неактивна", "Вакансия закрыта", "Вакансия уже не активна",
                     "Diese Stelle ist nicht mehr verfügbar."):
            with self.subTest(text):
                result = check(page(body=f"<div><b>{text}</b></div>{FILLER}"))
                self.assertEqual((result.verdict, result.reasons[0].code), ("closed", "C3"))
                self.assertIn(text.rstrip("."), result.reasons[0].quote)

    def test_near_misses_stay_open(self):
        closing = "This job is no longer active."
        for name, body in {
            "script": f"<script>var t = '{closing}'</script>", "template": f"<template>{closing}</template>",
            "hidden": f"<div hidden><p>{closing}</p></div>", "style": f'<div style="display: none"><p>{closing}</p></div>',
            "condition": "<p>Tell us if this job is closed.</p>", "condition uk": "<p>Повідомте, якщо вакансія закрита.</p>",
            "other words": "<p>The position is filled with tasks. We closed a funding round.</p>",
            "comment": f"<!-- {closing} -->",
        }.items():
            with self.subTest(name):
                self.assertEqual(check(page(body=body + FILLER)).verdict, "open")

    def test_text_after_a_hidden_block_is_read_again(self):
        body = f"<div hidden><p>x<br>y</p></div><p>This job is no longer active.</p>{FILLER}"
        self.assertEqual(check(page(body=body)).verdict, "closed")

    def test_words_about_another_job_do_not_beat_a_valid_date(self):
        result = check(page(posting(validThrough="2027-01-10"), body=f"<p>This job is no longer active.</p>{FILLER}"))
        self.assertEqual(result.verdict, "open")
        self.assertIn("no longer active", result.facts["closing_words"])

    def test_only_the_posting_of_the_card_counts(self):
        mine, other = posting(validThrough="2027-01-10"), posting(title="Cook", validThrough="2026-01-01")
        self.assertEqual(check(page(other, mine)).verdict, "open")
        self.assertEqual(check(page([other, {"@graph": [mine]}]), title="Cook").verdict, "closed")
        self.assertEqual(check(page(other, mine), title="Driver").facts, {})  # a list of jobs


class DoubtTests(unittest.TestCase):
    def verdict(self, text: str):
        return check(page(posting(description=f"<p>{text}</p>", validThrough="2027-01-10")))

    def test_rules_quote_the_sentence(self):
        for code, texts in {
            "D1": ["You will need to pay for your training.", "A registration fee of 50 EUR applies.",
                   "Потрібно сплатити реєстраційний внесок.", "Нужно оплатить обучение.", "Es gilt Vorkasse."],
            "D2": ["Deposit the check and send the money to our partner.", "Buy gift cards and send us the code."],
            "D3": ["Reshipping packages from your home.", "Работа: пересылать посылки клиентам."],
        }.items():
            for text in texts:
                with self.subTest(text):
                    result = self.verdict(text)
                    self.assertEqual(result.verdict, "doubtful")
                    self.assertIn(code, [reason.code for reason in result.reasons])
                    self.assertEqual(result.reasons[0].quote, text)

    def test_near_misses(self):
        for text in ("There is no registration fee.", "We never ask you to pay a training fee.", "Навчання безкоштовне, без внесків.",
                     "We pay you every two weeks.", "You will build payment systems and money transfer tools.",
                     "You ship packages of code to production.", "Мы оплачиваем обучение.", "Компанія сплачує податки."):
            with self.subTest(text):
                self.assertEqual(self.verdict(text).verdict, "open")

    def test_a_closed_page_is_closed_even_with_doubts(self):
        self.assertEqual(check(page(posting(description="Registration fee.", validThrough="2026-01-01"))).verdict, "closed")


class UnknownAndFactsTests(unittest.TestCase):
    def test_what_cannot_be_read_is_unknown_and_never_a_doubt(self):
        for source, problem in ((Page(URL, 403), "refused"), (Page(URL, 429), "refused"), (Page(URL, 500), "http_error"),
                                (Page(URL, problem="robots"), "robots"), (Page(URL), "unreachable"),
                                (page(body="<p>Please log in</p>"), "unreadable")):
            result = check(source)
            self.assertEqual((result.verdict, result.problem, result.reasons), ("unknown", problem, ()))

    def test_facts_never_change_the_verdict(self):
        result = check(page(posting(datePosted="2025-01-01", hiringOrganization={"name": "Other GmbH"})))
        self.assertEqual(result.verdict, "open")
        self.assertEqual(result.facts, {"posted": "2025-01-01", "age_days": 727, "employer": "Other GmbH", "employer_differs": True})
        self.assertNotIn("employer_differs", check(page(posting())).facts)

    def test_a_list_of_jobs_or_another_page_is_unknown(self):
        for heading, body in (("Jobs: Python", FILLER), ("Jobs", "<p>This job is no longer active.</p>" + FILLER), ("", FILLER)):
            result = check(page(body=body, heading=heading), title="Middle Python Engineer")
            self.assertEqual((result.verdict, result.problem), ("unknown", "another_page"))
        self.assertEqual(check(page(heading="Jobs", body="<h1 class='t'>Middle <b>Python</b> Engineer</h1>" + FILLER), title="Middle Python Engineer").verdict, "open")
        self.assertEqual(check(page(heading="Python Engineer, Example"), title="Middle Python Engineer").verdict, "open")

    def test_broken_pages_do_not_raise(self):
        for text in ("<" * 5000, "<script type='application/ld+json'>{", '<script type="application/ld+json">' + "[" * 100000 + "</script>",
                     "<div " * 200, "\0" * 300, "<![CDATA[ x"):
            check(Page(URL, 200, text))
        self.assertEqual(job_postings('<script type="application/ld+json">[1, null, "x", {"@type": 5}]</script>'), [])

    def test_quotes_are_short_and_clean(self):
        result = check(page(body="<p>" + "word " * 300 + "this job is no longer active\u202e\u0007 " + "word " * 300 + "</p>"))
        quote = result.reasons[0].quote
        self.assertLessEqual(len(quote), 200)
        self.assertIn("no longer active", quote)
        self.assertNotIn("\u202e", quote)

    def test_visible_text_keeps_a_sentence_across_inline_tags(self):
        self.assertEqual(visible_text("<p>This <b>job</b> is</p><p>next</p>"), "This job is\nnext")


class ManyCardsTests(unittest.TestCase):
    def test_every_card_gets_a_result_and_repeats_are_marked(self):
        cards = [SavedPosting("1", "Gardener", "Example", URL), SavedPosting("2", "Cook", "Example", "https://b.example.org/1"),
                 SavedPosting("3", "gardener", "Example Ltd", "https://c.example.org/9"), SavedPosting("4", "Gardener", "не указано", ""),
                 SavedPosting("5", "Gardener", "не указано", "https://d.example.org/1"), SavedPosting("6", "Driver", "", "https://d.example.org/2"),
                 SavedPosting("7", "Driver", "не указано", "https://d.example.org/2")]
        result = check_postings(cards, fetch=lambda url: page(posting()) if "b." not in url else Page(url, 404), now=NOW)
        self.assertEqual({key: value.verdict for key, value in result.items()},
                         {"1": "open", "2": "closed", "3": "open", "4": "unknown", "5": "open", "6": "open", "7": "open"})
        self.assertEqual([key for key, value in result.items() if value.facts.get("repeated")], ["1", "3", "6", "7"])


class StrangePageTests(unittest.TestCase):
    def test_one_failure_does_not_cost_the_others_their_result(self):
        def fetch(url):
            if url.endswith("bad"):
                raise RuntimeError
            return page(posting())
        cards = [SavedPosting("1", "Gardener", "A", URL + "bad"), SavedPosting("2", "Gardener", "B", URL)]
        result = check_postings(cards, fetch=fetch, now=NOW)
        self.assertEqual([(check.verdict, check.problem) for check in result.values()], [("unknown", "check_failed"), ("open", None)])


if __name__ == "__main__":
    unittest.main()
