"""A note stays in the language of the message."""

import json
import unittest

from agent_runner.answer import AnswerReview, RetryRequest
from agent_runner.ideas import IdeaChecker
from agent_runner.language import main_language

RUSSIAN = "Идея для гарден хелпер: напоминать про полив, когда земля высохла, чтобы цветы были живы."
UKRAINIAN = "Ідея для гарден хелпер: нагадувати про полив, коли ґрунт сухий, щоб квіти були живі."

GERMAN = (
    "Eine Idee für den Garden Helper: Ich will eine Erinnerung, wenn "
    "die Erde trocken ist, damit die Blumen nicht sterben.")
ENGLISH = (
    "An idea for the garden helper: remind me to water the plants "
    "when the soil is dry, so that they stay alive.")


def raw(title: str, text: str, quote: str, question: str = "") -> dict:
    return {
        "title": title, "summary": {"text": text, "quote": quote}, "problem": None, "solution": None,
        "hypothesis": None, "benefit": None, "risks": None, "next_steps": [], "projects": [],
        "questions": [question] if question else [], "corrections": [{"heard": "гарден хелпер", "meant": "Garden Helper"}],
    }


IN_RUSSIAN = raw("Напоминания о поливе", "Напоминать, когда высохла земля, чтобы цветы выжили.", "напоминать про полив")
IN_UKRAINIAN = raw("Нагадування про полив", "Нагадувати, коли ґрунт сухий, щоб квіти не в’яли від спеки.", "напоминать про полив")


class MainLanguageTests(unittest.TestCase):
    def test_by_letters(self):
        cases = {
            RUSSIAN: "Russian", RUSSIAN.upper(): "Russian", UKRAINIAN: "Ukrainian", UKRAINIAN.upper(): "Ukrainian",
            "": None, "Garden helper": None, "Полив": None, "Ты": None,
            "ыыы ііі": None,                     # an even mix
            "ыыыыыыыыы іі": "Russian", "іііііііії ы": "Ukrainian",
            GERMAN: "German", GERMAN.upper(): "German", ENGLISH: "English",
            "Kup nowy czujnik i sprawdź, czy ziemia jest sucha": None,      # any other language
            "Наш backend service и API gateway: добавить webhook, чтобы бот был быстрым": "Russian",
            "The die is cast and we can deploy to the server": "English",  # "die" is a word in both
        }
        for text, expected in cases.items():
            with self.subTest(text[:30]):
                self.assertEqual(main_language(text), expected)


class IdeaLanguageTests(unittest.TestCase):
    def review(self, message: str) -> AnswerReview:
        return AnswerReview(IdeaChecker(text=message, projects=(), max_items=5))

    def submit(self, review: AnswerReview, *ideas: dict):
        return review.submit(json.dumps({"ideas": list(ideas)}, ensure_ascii=False))

    def test_the_wrong_language_is_asked_again_once_and_names_both(self):
        review = self.review(RUSSIAN)
        retry = self.submit(review, IN_RUSSIAN, IN_UKRAINIAN)
        self.assertIsInstance(retry, RetryRequest)
        self.assertEqual(len(retry.problems), 1)
        self.assertIn("/ideas/1: written in Ukrainian, but the message is in Russian", retry.message)
        self.assertNotIn("квіти", retry.message)
        self.assertEqual(self.submit(review, IN_RUSSIAN).ideas[0].title, "Напоминания о поливе")

    def test_a_second_answer_in_the_wrong_language_still_saves_the_idea(self):
        review = self.review(RUSSIAN)
        self.assertIsInstance(self.submit(review, IN_UKRAINIAN), RetryRequest)
        self.assertEqual(self.submit(review, IN_UKRAINIAN).ideas[0].title, "Нагадування про полив")

    def test_a_ukrainian_message_works_the_same_way(self):
        good = raw("Нагадування про полив", "Нагадувати, коли ґрунт сухий, щоб квіти не в’яли від спеки.", "нагадувати про полив")
        bad = raw("Напоминания о поливе", "Напоминать, когда высохла земля, чтобы цветы выжили.", "нагадувати про полив")
        self.assertEqual(len(self.submit(self.review(UKRAINIAN), good).ideas), 1)
        self.assertIsInstance(self.submit(self.review(UKRAINIAN), bad), RetryRequest)

    def test_the_users_own_words_in_a_quote_do_not_count(self):
        short = raw("Полив", "Полив", UKRAINIAN)
        self.assertEqual(len(self.submit(self.review(UKRAINIAN), short).ideas), 1)
        quoted = raw("Напоминания о поливе", "Напоминать, когда высохла земля, чтобы цветы выжили.", UKRAINIAN)
        mixed = RUSSIAN * 6 + " " + UKRAINIAN
        self.assertEqual(len(self.submit(self.review(mixed), quoted).ideas), 1)

    def test_questions_count(self):
        mixed = raw("Полив", "Полив", "напоминать про полив", "Який датчик підійде і де його купити?")
        self.assertIsInstance(self.submit(self.review(RUSSIAN), mixed), RetryRequest)

    def test_german_and_english_messages(self):
        german = raw("Erinnerung ans Gießen", "Eine Erinnerung, wenn die Erde trocken ist, damit die Blumen leben.", "Ich will eine Erinnerung")
        english = raw("Watering reminder", "A reminder when the soil is dry, so that the plants stay alive and well.", "remind me to water the plants")
        self.assertEqual(len(self.submit(self.review(GERMAN), german).ideas), 1)
        self.assertEqual(len(self.submit(self.review(ENGLISH), english).ideas), 1)
        retry = self.submit(self.review(GERMAN), IN_UKRAINIAN)
        self.assertIn("written in Ukrainian, but the message is in German", retry.message)
        self.assertIn("written in German, but the message is in English", self.submit(self.review(ENGLISH), german).message)

    def test_no_language_no_check(self):
        message = "Garden helper: remind me about watering"
        idea = raw("Нагадування про полив", "Нагадувати, коли ґрунт сухий, щоб квіти не в’яли від спеки.", "remind me about watering")
        self.assertEqual(len(self.submit(self.review(message), idea).ideas), 1)


if __name__ == "__main__":
    unittest.main()
