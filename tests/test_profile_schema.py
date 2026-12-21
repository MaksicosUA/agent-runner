"""A5c-P1: the Work Route user profile contract (profile.schema.json) and its example.

Only files in the two repositories are read; the real ~/.local/share/com.max.workroute/profile.json is never touched.
"""

import copy
import json
import os
from pathlib import Path
import unittest

from jsonschema import Draft202012Validator

from agent_runner.schemas import PROFILE_SCHEMA, load_schema

from tests.helpers import EXAMPLES, PROJECT_ROOT

SCHEMA_FILE = PROJECT_ROOT / "src" / "agent_runner" / "schemas" / PROFILE_SCHEMA
EXAMPLE_FILE = EXAMPLES / "profile.example.json"
WORKROUTE_ROOT = Path(
    os.environ.get("PKAMS_TEST_WORKROUTE_ROOT", Path(__file__).resolve().parents[3] / "work-route")
)

MINIMAL = {
    "schema_version": 1,
    "updated_at": "2026-12-22T10:15:00Z",
    "headline": "Python Developer",
    "target_roles": ["Python Developer"],
    "summary": "",
    "skills": [],
    "languages": [],
    "location": {"country": "Ukraine"},
    "formats": ["remote"],
    "levels": ["junior"],
}


def _example() -> dict:
    return json.loads(EXAMPLE_FILE.read_text(encoding="utf-8"))


class ProfileSchemaTests(unittest.TestCase):
    def setUp(self):
        self.validator = Draft202012Validator(load_schema(PROFILE_SCHEMA))

    def errors(self, document) -> list[str]:
        return [error.message for error in self.validator.iter_errors(document)]

    def test_schema_is_valid_draft_2020_12(self):
        Draft202012Validator.check_schema(load_schema(PROFILE_SCHEMA))
        self.assertEqual(load_schema(PROFILE_SCHEMA)["$id"], "urn:work-route:profile:1")

    def test_example_is_valid(self):
        self.assertEqual(self.errors(_example()), [])

    def test_minimal_document_is_valid(self):
        self.assertEqual(self.errors(MINIMAL), [])

    def test_optional_nulls_are_valid(self):
        document = {
            **MINIMAL,
            "experience_years": None,
            "salary_floor": None,
            "location": {"country": "Ukraine", "city": None},
        }
        self.assertEqual(self.errors(document), [])

    def test_broken_documents_are_rejected(self):
        def with_skill(**changes):
            document = _example()
            document["skills"][0].update(changes)
            return document

        def changed(path: tuple, value):
            document = _example()
            target = document
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            return document

        missing_headline = _example()
        del missing_headline["headline"]
        cases = {
            "schema_version 2": changed(("schema_version",), 2),
            "missing headline": missing_headline,
            "unknown top-level key": {**_example(), "email": "x"},
            "unknown key in a skill": with_skill(note="x"),
            "skill level expert": with_skill(level="expert"),
            "skill name with a pipe": with_skill(name="a|b"),
            "skill name of spaces": with_skill(name="   "),
            "nine target roles": changed(("target_roles",), [f"Role {i}" for i in range(9)]),
            "duplicate target roles": changed(("target_roles",), ["Dev", "Dev"]),
            "format freelance": changed(("formats",), ["freelance"]),
            "empty formats": changed(("formats",), []),
            "lowercase country code": changed(("location", "country_code"), "pl"),
            "lowercase currency": changed(("salary_floor", "currency"), "usd"),
            "experience 1.3 years": changed(("experience_years",), 1.3),
            "file name with a folder": changed(("source", "file_name"), "cv/me.pdf"),
            "date without time": changed(("updated_at",), "2026-12-22"),
            "language level fluent": changed(("languages", 0, "level"), "fluent"),
        }
        for name, document in cases.items():
            with self.subTest(case=name):
                self.assertFalse(self.validator.is_valid(document), name)

    def test_the_example_is_not_changed_by_the_cases(self):
        before = copy.deepcopy(_example())
        self.test_broken_documents_are_rejected()
        self.assertEqual(_example(), before)


@unittest.skipUnless(
    (WORKROUTE_ROOT / "docs" / "profile").is_dir(), "work-route repository not found next to PK & AMS"
)
class WorkRouteCopyTests(unittest.TestCase):
    def test_copies_are_byte_identical(self):
        for ours, theirs in (
            (SCHEMA_FILE, WORKROUTE_ROOT / "docs" / "profile" / "profile.schema.json"),
            (EXAMPLE_FILE, WORKROUTE_ROOT / "docs" / "profile" / "profile.example.json"),
        ):
            with self.subTest(file=ours.name):
                self.assertEqual(ours.read_bytes(), theirs.read_bytes())


if __name__ == "__main__":
    unittest.main()
