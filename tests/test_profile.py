"""A3-6: skills profile loading, personal-data check and skill note links."""

import unittest

from agent_runner.domain import Skill, SkillsProfile
from agent_runner.errors import ProfileError, VaultError
from agent_runner.profile import (
    EMPTY_PROFILE,
    check_personal_data,
    find_skill,
    load_profile,
    parse_profile,
    resolve_skill_links,
)

from tests.helpers import FIXTURES, PROFILE_PATH


def body(rows: str = "| Python | senior | |", extra: str = "") -> str:
    return (
        "# Профіль навичок\n\n## Навички\n\n| Навичка | Рівень | Нотатка |\n| --- | --- | --- |\n"
        f"{rows}\n\n## Цілі\n\nАгентні системи.\n\n## Обмеження пошуку\n\nВіддалено.\n{extra}"
    )


class FakeVault:
    def __init__(self, text: str | None = None, error: str | None = None) -> None:
        self.text, self.error, self.calls = text, error, []

    def read_note(self, path: str) -> str:
        self.calls.append(path)
        if self.error:
            raise VaultError("refused", code=self.error)
        return self.text


class ParseTests(unittest.TestCase):
    def test_fixture_profile(self):
        text = (FIXTURES / "vault" / PROFILE_PATH).read_text(encoding="utf-8").split("---\n", 2)[2]
        profile = parse_profile(text)
        self.assertEqual([s.name for s in profile.skills], ["Python", "RAG", "MCP", "PostgreSQL", "Docker", "Kubernetes"])
        self.assertEqual(profile.skills[0], Skill("Python", "senior", None))
        self.assertTrue(profile.goals.startswith("Поглибити агентні системи"))
        self.assertTrue(profile.search_constraints.startswith("Віддалена робота"))

    def test_note_links(self):
        profile = parse_profile(body(
            "| Python | senior | [[KnowLedgeVault/05_knowledge/Python]] |\n"
            "| RAG | middle | [[05_knowledge/RAG\\|retrieval]] |"
        ))
        self.assertEqual([s.note_link for s in profile.skills], ["KnowLedgeVault/05_knowledge/Python", "05_knowledge/RAG"])

    def test_names_are_normalized(self):
        profile = parse_profile(body("|  Machine   learning | middle | |"))
        self.assertEqual(profile.skills[0].name, "Machine learning")

    def test_invalid_tables(self):
        cases = {
            "no section": "# Профіль\n\nтекст\n",
            "no table": "## Навички\n\nPython, RAG\n",
            "wrong header": "## Навички\n\n| Skill | Level | Note |\n| --- | --- | --- |\n| Python | senior | |\n",
            "no delimiter": "## Навички\n\n| Навичка | Рівень | Нотатка |\n| Python | senior | |\n",
            "empty": "## Навички\n\n| Навичка | Рівень | Нотатка |\n| --- | --- | --- |\n",
            "two cells": body("| Python | senior |"),
            "bad name": body("| [[Python]] | senior | |"),
            "long name": body(f"| {'x' * 61} | senior | |"),
            "duplicate": body("| Python | senior | |\n| python | junior | |"),
            "bad note cell": body("| Python | senior | see notes |"),
            "fragment link": body("| Python | senior | [[Python#Async]] |"),
            "repeated section": body() + "\n## Навички\n",
        }
        for name, text in cases.items():
            with self.subTest(name):
                with self.assertRaises(ProfileError) as ctx:
                    parse_profile(text)
                self.assertNotIn("Python", str(ctx.exception))

    def test_headings_inside_code_fences_do_not_count(self):
        profile = parse_profile(body() + "\n```\n## Навички\n```\n")
        self.assertEqual(len(profile.skills), 1)

    def test_find_skill(self):
        profile = parse_profile(body("| Machine learning | middle | |"))
        self.assertEqual(find_skill(profile, " machine  LEARNING ").name, "Machine learning")
        self.assertIsNone(find_skill(profile, "Machine"))


class PersonalDataTests(unittest.TestCase):
    def test_clean_profile_passes(self):
        check_personal_data((FIXTURES / "vault" / PROFILE_PATH).read_text(encoding="utf-8"))
        check_personal_data(body("| Python 3.12 | senior | [[KnowLedgeVault/05_knowledge/Python]] |"))
        check_personal_data("Досвід з 2018 року, ES2022, ISO 27001, Node.js, ASP.NET, C#, 2026-12-06.")

    def test_contact_data_is_refused_without_echo(self):
        cases = {
            "email": "пишіть на someone.name+cv@example.com",
            "link": "портфоліо https://someone.dev/cv",
            "handle": "телеграм @someone_cv",
            "phone": "+380 67 123 45 67",
            "number": "ІПН 1234567890",
            "iban": "UA21 3223 1300 0002 6007 2335 6600 1",
        }
        for kind, text in cases.items():
            with self.subTest(kind):
                with self.assertRaises(ProfileError) as ctx:
                    check_personal_data(text)
                self.assertEqual(ctx.exception.code, "profile_personal_data")
                self.assertIn(kind, str(ctx.exception))
                self.assertNotIn(text, str(ctx.exception))

    def test_national_phone(self):
        with self.assertRaises(ProfileError):
            check_personal_data("тел. (067) 123-45-67")


class LoadTests(unittest.TestCase):
    def test_load(self):
        vault = FakeVault(body())
        profile = load_profile(vault, PROFILE_PATH)
        self.assertEqual(vault.calls, [PROFILE_PATH])
        self.assertEqual(profile.skills[0].name, "Python")

    def test_no_profile(self):
        self.assertIs(load_profile(FakeVault(error="not_found"), None), EMPTY_PROFILE)

    def test_unreadable_profile(self):
        with self.assertRaises(ProfileError) as ctx:
            load_profile(FakeVault(error="not_found"), PROFILE_PATH)
        self.assertEqual(ctx.exception.code, "profile_unavailable")
        self.assertIn("not_found", str(ctx.exception))

    def test_personal_data_stops_loading(self):
        with self.assertRaises(ProfileError) as ctx:
            load_profile(FakeVault(body(extra="\nКонтакт: someone@example.com\n")), PROFILE_PATH)
        self.assertEqual(ctx.exception.code, "profile_personal_data")


class SkillLinkTests(unittest.TestCase):
    PREFIX = ("KnowLedgeVault",)
    NOTES = {
        "05_knowledge/skills/Python.md": "registered",
        "05_knowledge/skills/RAG.md": "draft",
        "05_knowledge/skills/Broken.md": "invalid",
        "05_knowledge/a/Docker.md": "registered",
        "05_knowledge/b/Docker.md": "registered",
        "09_archive/old/MCP.md": "archived",
    }

    def resolve(self, *links: str | None) -> tuple[list[str | None], tuple[str, ...]]:
        profile = SkillsProfile(
            skills=tuple(Skill(f"S{n}", "middle", link) for n, link in enumerate(links)), goals="", search_constraints="",
        )
        resolved, unlinked = resolve_skill_links(profile, self.NOTES, self.PREFIX)
        return [s.note_link for s in resolved.skills], unlinked

    def test_forms_that_resolve_are_made_canonical(self):
        links, unlinked = self.resolve(
            "KnowLedgeVault/05_knowledge/skills/Python", "05_knowledge/skills/RAG.md", "python", "MCP",
        )
        self.assertEqual(links, [
            "KnowLedgeVault/05_knowledge/skills/Python", "KnowLedgeVault/05_knowledge/skills/RAG",
            "KnowLedgeVault/05_knowledge/skills/Python", "KnowLedgeVault/09_archive/old/MCP",
        ])
        self.assertEqual(unlinked, ())

    def test_missing_ambiguous_invalid_and_unsafe_targets_are_dropped(self):
        links, unlinked = self.resolve(
            None, "Missing", "Docker", "Broken", "/05_knowledge/skills/Python", "../skills/Python",
            "05_knowledge/../05_knowledge/skills/Python", "KnowLedgeVault/05_knowledge/skills/python",
        )
        self.assertEqual(links, [None] * 8)
        self.assertEqual(unlinked, ("S1", "S2", "S3", "S4", "S5", "S6", "S7"))

    def test_without_prefix(self):
        profile = SkillsProfile((Skill("Python", "senior", "python"),), "", "")
        resolved, _ = resolve_skill_links(profile, self.NOTES, ())
        self.assertEqual(resolved.skills[0].note_link, "05_knowledge/skills/Python")


if __name__ == "__main__":
    unittest.main()
