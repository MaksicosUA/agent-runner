"""The Work Route user profile (profile.json) as the source of a task's context.

Work Route owns the file and writes it whole; the runner only reads it, on every run, so an edit in the app
applies to the next run. The contract is schemas/profile.schema.json. The rules the schema cannot express are
checked here: a skill listed twice, and contact data in any string.

A missing or broken file stops the run with a code, as the Vault profile note does. There is no silent return
to the note: a run that looks for the wrong jobs is worse than no run. Errors name the place in the file and
the kind of problem, never a value.
"""

from collections.abc import Iterator
from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
from typing import Any
import unicodedata

from jsonschema import Draft202012Validator

from .domain import Skill, SkillsProfile
from .errors import ProfileError
from .profile import personal_data_kinds, skill_key
from .schemas import PROFILE_SCHEMA, load_schema

MAX_USER_PROFILE_BYTES = 64 * 1024  # the limit of Work Route itself
MAX_REPORTED_ERRORS = 5


@dataclass(frozen=True, slots=True)
class UserProfile:
    """What the model is told about the user besides the skills. The city stays out: no task needs it yet."""

    skills: SkillsProfile
    headline: str
    target_roles: tuple[str, ...]
    summary: str
    experience_years: float | None
    languages: tuple[tuple[str, str], ...]  # (name, level)
    country: str
    formats: tuple[str, ...]
    levels: tuple[str, ...]
    salary_floor: str | None  # "1000 USD per month"


def load_user_profile(path: Path) -> UserProfile:
    """Read and check profile.json. Raises ProfileError with the codes of the Vault profile note."""
    document = _parse(_read(path))
    _check_schema(document)
    # Every string of the file, the CV file name included, although only a part of them reaches the model.
    found = sorted({kind for text in _strings(document) for kind in personal_data_kinds(text)})
    if found:
        raise ProfileError(
            f"the Work Route profile contains personal data: {', '.join(found)}", code="profile_personal_data"
        )
    floor = document.get("salary_floor")
    return UserProfile(
        skills=SkillsProfile(skills=_skills(document["skills"]), goals="", search_constraints=""),
        headline=_line(document["headline"]),
        target_roles=tuple(_line(role) for role in document["target_roles"]),
        summary=_line(document["summary"]),
        experience_years=document.get("experience_years"),
        languages=tuple((_line(entry["name"]), entry["level"]) for entry in document["languages"]),
        country=_line(document["location"]["country"]),
        formats=tuple(document["formats"]),
        levels=tuple(document["levels"]),
        salary_floor=(
            f"{format_number(floor['amount'])} {floor['currency']} per {floor['period']}" if floor else None
        ),
    )


def format_number(value: float) -> str:
    return str(int(value)) if value == int(value) else str(value)


def _read(path: Path) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        raise ProfileError(
            "the Work Route profile does not exist; fill it in in the app", code="profile_unavailable"
        ) from None
    except OSError as error:
        raise ProfileError(
            f"cannot open the Work Route profile ({type(error).__name__})", code="profile_unavailable"
        ) from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ProfileError("the Work Route profile is not a regular file", code="profile_unavailable")
        with os.fdopen(fd, "rb", closefd=False) as file:
            data = file.read(MAX_USER_PROFILE_BYTES + 1)
    except OSError as error:
        raise ProfileError(
            f"cannot read the Work Route profile ({type(error).__name__})", code="profile_unavailable"
        ) from None
    finally:
        os.close(fd)
    if len(data) > MAX_USER_PROFILE_BYTES:
        raise ProfileError("the Work Route profile is larger than 64 KiB")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ProfileError("the Work Route profile is not valid UTF-8") from None


def _parse(text: str) -> Any:
    try:
        return json.loads(text, object_pairs_hook=_unique_keys, parse_constant=_no_constant)
    except (ValueError, RecursionError):  # the message of a JSON error may quote the text
        raise ProfileError("the Work Route profile is not valid JSON") from None


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("repeated key")
    return result


def _no_constant(name: str) -> None:
    raise ValueError("not a JSON number")


def _check_schema(document: Any) -> None:
    validator = Draft202012Validator(load_schema(PROFILE_SCHEMA))
    errors = sorted(validator.iter_errors(document), key=lambda e: [str(part) for part in e.absolute_path])
    if errors:
        # The place and the rule only: an unknown key may itself be a value pasted into the wrong place.
        parts = [f"/{'/'.join(str(p) for p in error.absolute_path)} ({error.validator})"
                 for error in errors[:MAX_REPORTED_ERRORS]]
        raise ProfileError("the Work Route profile does not match its schema: " + ", ".join(parts))


def _skills(entries: list[dict[str, Any]]) -> tuple[Skill, ...]:
    if not entries:
        raise ProfileError("the Work Route profile has no skills")
    skills: list[Skill] = []
    seen: set[str] = set()
    for number, entry in enumerate(entries, 1):
        name = _line(entry["name"])
        if skill_key(name) in seen:
            raise ProfileError(f"the Work Route profile: skill {number} is listed twice")
        seen.add(skill_key(name))
        skills.append(Skill(name=name, level=entry["level"], aliases=tuple(map(_line, entry.get("aliases", ())))))
    return tuple(skills)


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _line(text: str) -> str:
    """One line, so that no value can start a heading or a list of its own in the message."""
    return " ".join(unicodedata.normalize("NFC", text).split())
