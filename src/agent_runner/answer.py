"""Checking the agent's final answer.

Two levels:

1. The answer as a whole must be JSON that passes agent-output.schema.json. If it does not, the model gets
   one retry with a list of problems (`AnswerReview`); a second failure raises OutputInvalid and nothing is
   written.
2. Each item is then checked on its own and rejected with a reason, without a retry:
   - every source URL must be in the run's URL ledger (`unknown_source`), and the note gets the URL the tool
     returned, with its canonical form for dedupe;
   - the first source must be a primary one: a bare homepage, a GitHub awesome list or a listicle title
     rejects the item (`weak_source`);
   - with `jobs_only` (sink `workroute`) the first source must not be a page about a person or a list of jobs
     (`not_a_job`, rules in link_kind.py);
   - when the run date and the search window are known, an item whose every source is dated before the
     window plus one grace day is rejected (`stale`);
   - every skill must be a profile skill (`skill_not_in_profile`); names are replaced by the profile's
     spelling. With `free_gaps` (sink `workroute`) `skills_gap` may also hold names outside the profile,
     cleaned like titles and kept as plain text; `skills_match` stays strict;
   - skills are normalized: a skill with level основний or робочий is dropped from skills_gap, and a skill
     left in skills_gap is dropped from skills_match;
   - a `facts.license` value that is not a license name (Proprietary, Open-weight, free, …) is dropped and
     the item stays;
   - texts are neutralized; an item whose title or summary is empty after that is rejected (`schema`);
   - items beyond `max_items` are rejected (`limit`).

Problem lists name JSON paths and schema rules, never values. Rejection details are fixed texts. Titles of
rejected items are neutralized like accepted ones, because the digest lists them.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
import json
import re
from typing import Any
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator

from .domain import AgentItem, RejectedItem, RejectReason, SkillsProfile, Source
from .errors import OutputInvalid
from .ledger import UrlLedger, iso_date
from .link_kind import LinkKind, link_kind
from .profile import find_skill
from .sanitize import clean_inline, clean_prose, clean_title
from .schemas import AGENT_OUTPUT_SCHEMA, load_schema

MAX_ANSWER_CHARS = 256 * 1024
MAX_PROBLEMS = 12
MAX_ATTEMPTS = 2

NOT_GAP_LEVELS = frozenset({"основний", "робочий"})

# Values the model puts into facts.license that are not license names; the fact is dropped.
NOT_LICENSES = frozenset({
    "proprietary", "open weight", "open weights", "open source", "free", "freeware", "unknown",
    "n/a", "none", "closed", "closed source", "commercial",
})
# search.time_range → window in days for the stale check.
WINDOW_DAYS = {"day": 1, "week": 7, "month": 31, "year": 366}
# Extra day for time zones and search engines that date pages in UTC.
STALE_GRACE_DAYS = 1
_LISTICLE = (
    re.compile(r"\b(?:top|best)\s+\d{1,3}\b"),
    re.compile(r"\bbest\s+(?!practices?\b)(?:\w+\s+){0,3}?(?:llms?|models|tools|frameworks|libraries|apps|alternatives)\b"),
    re.compile(r"\b(?:alternatives\s+to|list\s+of|roundup)\b"),
    re.compile(r"\b(?:release|model)s?\s+tracker\b"),
)

NOT_A_JOB_DETAIL = {
    LinkKind.PERSON: "the first source is a page about a person who looks for work",
    LinkKind.JOB_LIST: "the first source is a list of jobs, not one job",
}

TITLE_LEN = 120
SUMMARY_LEN = 1200
RELEVANCE_LEN = 800
FACT_LEN = 200
SOURCE_TITLE_LEN = 200
RUN_NOTES_LEN = 1000
# agent-output.schema.json $defs.skills maxLength: a free gap name is cleaned to the same bound.
FREE_GAP_LEN = 60
UNTITLED = "—"

_FENCE = re.compile(r"^```[a-zA-Z]*\s*\n(?P<body>.*)\n```$", re.DOTALL)
# Schema keywords whose standard messages only repeat schema text, never the instance.
_SAFE_MESSAGES = frozenset({"required"})
# Path segments that are schema property names; anything else in a path (a fact key) came from the model.
_SAFE_SEGMENT = re.compile(r"^[a-z_]{1,32}$")


def window_days_for(time_range: str | None) -> int | None:
    """The stale-check window in days for a `search.time_range`; None when the task sets no range."""
    return None if time_range is None else WINDOW_DAYS.get(time_range)


@dataclass(frozen=True, slots=True)
class CheckedAnswer:
    items: tuple[AgentItem, ...]
    rejected: tuple[RejectedItem, ...]
    run_notes: str
    proposed: int


@dataclass(frozen=True, slots=True)
class RetryRequest:
    """The answer was invalid; `message` goes back to the model as the next user turn."""

    problems: tuple[str, ...]
    message: str


class AnswerChecker:
    def __init__(
        self, *, profile: SkillsProfile, ledger: UrlLedger, max_items: int,
        day: date | None = None, window_days: int | None = None, free_gaps: bool = False,
        jobs_only: bool = False,
    ) -> None:
        self._profile = profile
        self._ledger = ledger
        self._max_items = max_items
        self._day = day
        self._window_days = window_days
        self._free_gaps = free_gaps
        self._jobs_only = jobs_only
        self._validator = Draft202012Validator(load_schema(AGENT_OUTPUT_SCHEMA))

    def problems(self, text: str) -> tuple[tuple[str, ...], Any]:
        """Parse and validate the whole answer. Returns (problems, parsed JSON)."""
        return answer_problems(text, self._validator)

    def check(self, data: Mapping[str, Any]) -> CheckedAnswer:
        """Item-level checks of an answer that passed the schema."""
        accepted: list[AgentItem] = []
        rejected: list[RejectedItem] = []
        raw_items = data["items"]
        for raw in raw_items:
            title = clean_title(raw["title"], TITLE_LEN) or UNTITLED
            item, reason, detail = self._item(raw, title)
            if item is None:
                rejected.append(RejectedItem(title=title, reason=reason, detail=detail))
            elif len(accepted) >= self._max_items:
                rejected.append(RejectedItem(title=title, reason=RejectReason.LIMIT, detail="more items than max_items"))
            else:
                accepted.append(item)
        return CheckedAnswer(
            items=tuple(accepted), rejected=tuple(rejected),
            run_notes=clean_prose(data["run_notes"], RUN_NOTES_LEN), proposed=len(raw_items),
        )

    def _item(self, raw: Mapping[str, Any], title: str) -> tuple[AgentItem | None, RejectReason, str]:
        sources: list[Source] = []
        seen: set[str] = set()
        weak = False
        kind = LinkKind.UNKNOWN
        for source in raw["sources"]:
            entry = self._ledger.lookup(source["url"])
            if entry is None:
                return None, RejectReason.UNKNOWN_SOURCE, "a source URL was not returned by a web tool in this run"
            if entry.canonical_url in seen:
                continue
            seen.add(entry.canonical_url)
            source_title = clean_title(source["title"], SOURCE_TITLE_LEN) or clean_title(entry.title, SOURCE_TITLE_LEN)
            if not sources:
                weak = _is_weak_source(entry.url, entry.title, source["title"])
                kind = link_kind(entry.url, entry.title, source["title"])
            sources.append(Source(
                url=entry.url, canonical_url=entry.canonical_url, title=source_title or entry.url,
                published_at=entry.published_at or iso_date(source.get("published_at")),
            ))
        if weak:
            return None, RejectReason.WEAK_SOURCE, "the first source is a bare homepage or a listicle"
        if self._jobs_only and kind is not LinkKind.UNKNOWN:
            return None, RejectReason.NOT_A_JOB, NOT_A_JOB_DETAIL[kind]
        if self._day is not None and self._window_days is not None:
            cutoff = self._day - timedelta(days=self._window_days + STALE_GRACE_DAYS)
            dates = [source.published_at for source in sources]
            if dates and all(d is not None and date.fromisoformat(d) < cutoff for d in dates):
                return None, RejectReason.STALE, "every source date is older than the search window"

        levels: dict[str, str] = {}
        skills: dict[str, tuple[str, ...]] = {}
        for field in ("skills_match", "skills_gap"):
            names: list[str] = []
            free_seen: set[str] = set()
            for name in raw[field]:
                skill = find_skill(self._profile, name)
                if skill is None:
                    # A vacancy may ask for what the user does not have: with free gaps the name stays as text.
                    if not (self._free_gaps and field == "skills_gap"):
                        return None, RejectReason.SKILL_NOT_IN_PROFILE, f"a {field} entry is not a profile skill"
                    free = clean_title(name, FREE_GAP_LEN)
                    if free and free.casefold() not in free_seen:
                        free_seen.add(free.casefold())
                        names.append(free)
                    continue
                levels[skill.name] = skill.level
                if skill.name not in names:
                    names.append(skill.name)
            skills[field] = tuple(names)

        # Normalize: high-level skills are not gaps; gap skills are not matches. A free gap name has no level.
        normalized_gap = tuple(
            name for name in skills["skills_gap"]
            if name not in levels or " ".join(levels[name].split()).casefold() not in NOT_GAP_LEVELS
        )
        normalized_match = tuple(
            name for name in skills["skills_match"]
            if name not in normalized_gap
        )
        skills["skills_gap"] = normalized_gap
        skills["skills_match"] = normalized_match

        summary = clean_prose(raw["summary"], SUMMARY_LEN)
        relevance = clean_prose(raw["relevance"], RELEVANCE_LEN)
        if title == UNTITLED or not summary or not relevance:
            return None, RejectReason.SCHEMA, "a text field is empty after neutralization"
        facts: dict[str, str] = {}
        for key, value in raw["facts"].items():
            value = clean_inline(value, FACT_LEN)
            if not value or (key == "license" and not _license_name(value)):
                continue
            facts[key] = value
        item = AgentItem(
            title=title, summary=summary, relevance=relevance,
            skills_match=skills["skills_match"], skills_gap=skills["skills_gap"],
            facts=facts, sources=tuple(sources), tags=tuple(raw["tags"]),
        )
        return item, RejectReason.SCHEMA, ""


class AnswerReview:
    """One answer plus at most one retry. Use one instance per run."""

    def __init__(self, checker: AnswerChecker) -> None:
        self._checker = checker
        self.attempts = 0

    def submit(self, text: str) -> CheckedAnswer | RetryRequest:
        """Return the checked answer, or a retry request after the first invalid answer.

        Raises OutputInvalid after the second invalid answer, or if called again after that.
        """
        if self.attempts >= MAX_ATTEMPTS:
            raise OutputInvalid("no attempts left for the agent answer")
        self.attempts += 1
        problems, data = self._checker.problems(text)
        if not problems:
            return self._checker.check(data)
        if self.attempts >= MAX_ATTEMPTS:
            raise OutputInvalid("the agent answer failed validation after the retry", problems=problems)
        return RetryRequest(problems=problems, message=retry_message(problems))


def answer_problems(text: str, validator: Draft202012Validator) -> tuple[tuple[str, ...], Any]:
    """Parse one model answer strictly and check it against a schema: (problems, parsed JSON)."""
    if not isinstance(text, str) or not text.strip():
        return ("the answer is empty; return the JSON object",), None
    if len(text) > MAX_ANSWER_CHARS:
        return ("the answer is too long",), None
    text = text.strip()
    fenced = _FENCE.match(text)
    if fenced is not None:
        text = fenced.group("body")
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_no_constant)
    except _DuplicateKey:
        return ("the answer repeats a key in one object",), None
    except json.JSONDecodeError as error:
        return (f"the answer is not valid JSON (line {error.lineno}, column {error.colno})",), None
    except (ValueError, RecursionError):
        return ("the answer is not valid JSON",), None
    errors = sorted(validator.iter_errors(data), key=_path_order)
    return tuple(_describe(error) for error in errors[:MAX_PROBLEMS]), data


def retry_message(problems: tuple[str, ...]) -> str:
    lines = ["Your answer did not pass validation:"]
    lines += [f"- {problem}" for problem in problems]
    lines.append("Return the complete corrected answer as one JSON object that matches the schema, nothing else.")
    return "\n".join(lines)


# --- helpers ----------------------------------------------------------------------------------------


class _DuplicateKey(ValueError):
    pass


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey
        result[key] = value
    return result


def _no_constant(name: str) -> Any:
    raise ValueError("NaN and Infinity are not JSON")


def _path_order(error) -> list[tuple[int, int | str]]:
    # Array indexes and property names never share a position in valid JSON, but keep the key total anyway.
    return [(0, part) if isinstance(part, int) else (1, part) for part in error.absolute_path]


def _describe(error) -> str:
    path = "".join(
        f"/{part}" if isinstance(part, int) or _SAFE_SEGMENT.match(part) else "/…" for part in error.absolute_path
    ) or "/"
    if error.validator in _SAFE_MESSAGES:
        return f"{path}: {error.message}"
    if error.validator == "additionalProperties":
        return f"{path}: properties outside the schema are not allowed"
    if error.validator in ("type", "enum", "const", "pattern", "minLength", "maxLength", "minItems", "maxItems",
                           "maxProperties", "uniqueItems"):
        return f"{path}: violates {error.validator} {json.dumps(error.validator_value, ensure_ascii=False)}"
    return f"{path}: violates {error.validator}"


def _license_name(value: str) -> bool:
    """True when the value names a license rather than describing the licence situation."""
    normalized = " ".join(value.casefold().replace("-", " ").replace("_", " ").split())
    return normalized not in NOT_LICENSES


def _is_weak_source(url: str, *titles: str) -> bool:
    """True for a bare homepage, a GitHub awesome list or a listicle title."""
    parts = urlsplit(url)
    if parts.path in ("", "/") and not parts.query:
        return True
    if any(segment.casefold().startswith("awesome-") for segment in parts.path.split("/")):
        return True
    path = re.sub(r"[-_/.]", " ", parts.path).casefold()
    text = " ".join([title.casefold() for title in titles] + [path])
    return any(pattern.search(text) is not None for pattern in _LISTICLE)
