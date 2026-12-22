"""A7-2: the checks of a capture answer. The user's text is the only source, so every section needs a quote."""

import copy
import json
import unittest

from jsonschema import Draft202012Validator

from agent_runner.answer import AnswerReview, RetryRequest
from agent_runner.domain import Correction, IdeaProject, RejectReason
from agent_runner.errors import OutputInvalid
from agent_runner.ideas import CheckedIdeas, IdeaChecker, idea_schema

GARDEN = IdeaProject("02_projects/Garden Helper/Garden Helper.md", "Garden Helper", "watering", ("гарден хелпер",))
SHELF = IdeaProject("02_projects/Book Shelf/Book Shelf.md", "Book Shelf")
TEXT = (
    "Так, раз два. Ідея для гарден хелпер: нагадувати про полив, коли ґрунт сухий. Зараз я забуваю, і квіти "
    "в’януть. Ще прочитати https://example.org/soil про датчики. Спершу купити один датчик і перевірити."
)


def section(text: str, quote: str) -> dict:
    return {"text": text, "quote": quote}


def idea(**changes) -> dict:
    base = {
        "title": "Нагадування про полив за вологістю",
        "summary": section("Нагадувати про полив, коли ґрунт сухий.", "нагадувати про полив, коли ґрунт сухий"),
        "problem": section("Полив забувається, і квіти в’януть.", "Зараз я забуваю, і квіти в'януть."),
        "solution": None, "hypothesis": None, "benefit": None, "risks": None,
        "next_steps": [section("Купити один датчик і перевірити.", "Спершу купити один датчик")],
        "projects": ["Garden Helper"], "questions": ["Який датчик підійде?"],
        "corrections": [{"heard": "гарден хелпер", "meant": "Garden Helper"}],
    }
    return base | changes


class IdeaCheckTests(unittest.TestCase):
    def checker(self, text: str = TEXT, projects=(GARDEN, SHELF), max_items: int = 5) -> IdeaChecker:
        return IdeaChecker(text=text, projects=projects, max_items=max_items)

    def check(self, *ideas, **options) -> CheckedIdeas:
        checker = self.checker(**options)
        problems, data = checker.problems(json.dumps({"ideas": list(ideas)}, ensure_ascii=False))
        self.assertEqual(problems, ())
        return checker.check(data)

    def one(self, raw: dict, **options):
        result = self.check(raw, **options)
        self.assertEqual(result.rejected, ())
        return result.ideas[0]

    def test_a_supported_idea_is_kept_whole(self):
        found = self.one(idea())
        self.assertEqual(found.title, "Нагадування про полив за вологістю")
        self.assertEqual(found.summary, "Нагадувати про полив, коли ґрунт сухий.")
        self.assertEqual(found.problem, "Полив забувається, і квіти в’януть.")
        self.assertIsNone(found.solution)
        self.assertEqual(found.next_steps, ("Купити один датчик і перевірити.",))
        self.assertEqual(found.projects, (GARDEN,))
        self.assertEqual(found.questions, ("Який датчик підійде?",))
        self.assertEqual(found.corrections, (Correction("гарден хелпер", "Garden Helper"),))

    def test_quotes_ignore_case_punctuation_spacing_apostrophes_and_yo(self):
        for text, quote in (
            ("Квіти в’януть без води", "КВІТИ,  в'януть — без\nводи!"),
            ("Ещё одна большая мысль", "еще одна большая"),
            ("Перша частина. Друга частина", "перша частина друга"),
        ):
            with self.subTest(quote=quote):
                self.assertIsNotNone(self.one(idea(summary=section("Суть.", quote)), text=text + " " + TEXT).summary)

    def test_a_section_without_a_real_quote_becomes_unstated(self):
        for name, quote in (
            ("invented", "економить п’ятдесят відсотків води"),
            ("part of a word", "агадувати про полив, коли ґрунт сух"),
            ("too short", "Ідея"),
            ("punctuation only", "... !!! ..."),
            ("words from two places", "нагадувати про полив і квіти в’януть"),
        ):
            with self.subTest(name=name):
                found = self.one(idea(benefit=section("Економія води.", quote)))
                self.assertIsNone(found.benefit)
                self.assertIsNotNone(found.summary)

    def test_a_short_text_may_be_quoted_whole(self):
        raw = idea(summary=section("Бот.", "Бот"), problem=None, next_steps=[], corrections=[])
        self.assertEqual(self.one(raw, text="Бот!").summary, "Бот.")

    def test_an_unsupported_step_is_dropped_and_the_others_stay(self):
        steps = [section("Зробити застосунок.", "зробити мобільний застосунок"), idea()["next_steps"][0]]
        self.assertEqual(self.one(idea(next_steps=steps)).next_steps, ("Купити один датчик і перевірити.",))

    def test_an_idea_with_no_support_is_rejected_without_the_users_words(self):
        lost = section("Вигадка.", "цього користувач не казав ніколи")
        result = self.check(idea(summary=lost, problem=None, next_steps=[lost]), idea())
        self.assertEqual(len(result.ideas), 1)
        self.assertEqual(result.proposed, 2)
        self.assertEqual(result.rejected[0].reason, RejectReason.NO_EVIDENCE)
        self.assertEqual(result.rejected[0].detail, "no section rests on the text")

    def test_only_listed_projects_stay_and_each_once(self):
        found = self.one(idea(projects=["garden  helper", "Secret Project", "Garden Helper"]))
        self.assertEqual(found.projects, (GARDEN,))
        self.assertEqual(self.one(idea(), projects=()).projects, ())

    def test_only_the_users_links_stay(self):
        raw = idea(summary=section(
            "Див. https://example.org/soil. і https://evil.example/x?y=1, також www.evil.example",
            "нагадувати про полив"))
        summary = self.one(raw).summary
        self.assertIn("https://example.org/soil", summary)
        self.assertNotIn("evil", summary)
        titled = self.one(idea(title="Датчики https://evil.example", questions=["Чи читали https://evil.example?"]))
        self.assertNotIn("evil", titled.title + "".join(titled.questions))

    def test_a_correction_needs_the_heard_words(self):
        found = self.one(idea(corrections=[
            {"heard": "бук шелф", "meant": "Book Shelf"}, {"heard": "гарден хелпер", "meant": "гарден хелпер"},
            {"heard": "гарден хелпер", "meant": "Garden Helper"}, {"heard": "гарден хелпер", "meant": "Garden Helper"},
        ]))
        self.assertEqual(found.corrections, (Correction("гарден хелпер", "Garden Helper"),))

    def test_hostile_markdown_is_inert(self):
        found = self.one(idea(
            title="[[Нотатка]] #тег <script>", summary=section("# Заголовок [[x]] {{date}} <img>", "нагадувати про полив"),
            questions=["![x](y)"]))
        self.assertNotIn("[[", found.title)
        self.assertNotIn("<", found.title)
        self.assertNotIn("[[", found.summary)
        self.assertTrue(found.summary.startswith("\\#"))
        self.assertNotIn("<", found.summary)
        self.assertNotIn("![", found.questions[0].replace("!\\[", ""))

    def test_an_empty_title_gets_a_placeholder(self):
        self.assertEqual(self.one(idea(title="[]")).title, "—")

    def test_ideas_beyond_the_limit_are_rejected(self):
        result = self.check(idea(), idea(title="Друга"), max_items=1)
        self.assertEqual([i.title for i in result.ideas], ["Нагадування про полив за вологістю"])
        self.assertEqual([(r.title, r.reason) for r in result.rejected], [("Друга", RejectReason.LIMIT)])


class IdeaAnswerTests(unittest.TestCase):
    def review(self) -> AnswerReview:
        return AnswerReview(IdeaChecker(text=TEXT, projects=(GARDEN,), max_items=5))

    def test_a_broken_answer_gets_one_retry_and_no_values_leak(self):
        review = self.review()
        first = review.submit(json.dumps({"ideas": [idea(summary="ТАЄМНИЙ текст")]}, ensure_ascii=False))
        self.assertIsInstance(first, RetryRequest)
        self.assertNotIn("ТАЄМНИЙ", first.message)
        self.assertIsInstance(review.submit(json.dumps({"ideas": [idea()]}, ensure_ascii=False)), CheckedIdeas)

    def test_the_second_broken_answer_fails(self):
        review = self.review()
        review.submit("not json")
        with self.assertRaises(OutputInvalid):
            review.submit('{"ideas": []}')

    def test_missing_and_extra_fields_are_refused(self):
        missing = idea()
        del missing["risks"]
        for raw in (missing, idea(path="../x"), idea(summary=None), idea(summary={"text": "без цитати"})):
            with self.subTest(keys=sorted(raw)):
                self.assertIsInstance(self.review().submit(json.dumps({"ideas": [raw]})), RetryRequest)


class IdeaSchemaTests(unittest.TestCase):
    def test_the_models_schema_names_only_the_tasks_projects(self):
        validator = Draft202012Validator(idea_schema((GARDEN, SHELF)))
        validator.check_schema(validator.schema)
        self.assertTrue(validator.is_valid({"ideas": [idea()]}))
        self.assertFalse(validator.is_valid({"ideas": [idea(projects=["Secret Project"])]}))

    def test_without_projects_the_list_must_be_empty(self):
        validator = Draft202012Validator(idea_schema(()))
        self.assertTrue(validator.is_valid({"ideas": [idea(projects=[])]}))
        self.assertFalse(validator.is_valid({"ideas": [idea()]}))

    def test_narrowing_does_not_touch_the_packaged_schema(self):
        before = copy.deepcopy(idea_schema((SHELF,)))
        idea_schema((GARDEN,))
        self.assertEqual(idea_schema((SHELF,)), before)
