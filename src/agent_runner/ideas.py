"""Checking the model's answer of a capture task: ideas found in a text the user dictated or typed.

The text is the only source. The answer must pass idea-output.schema.json (one retry through AnswerReview,
as for search tasks); then each idea is checked on its own:

- a section stays only when its quote is really in the text, compared without case, punctuation and spacing.
  A section without such a quote becomes None and is shown as not stated;
- an idea with no supported section at all is rejected;
- a project must be one of the task's projects; any other name is dropped;
- a link that is not in the user's text is removed, the rest of the sentence stays;
- a correction ("heard" → "meant") is kept only when the heard words are in the text;
- an idea written in Ukrainian for a Russian message, or the other way round, costs the one retry. A second such
  answer is accepted: a note in the wrong language is better than no idea;
- texts are neutralized like the answers of search tasks, and ideas beyond `max_items` are rejected.

Reasons are fixed texts that never repeat the user's words: the text is private.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re
from typing import Any
import unicodedata

from jsonschema import Draft202012Validator

from .answer import UNTITLED, answer_problems
from .domain import Correction, Idea, IdeaProject, RejectedItem, RejectReason
from .language import main_language
from .sanitize import clean_inline, clean_prose, clean_title
from .schemas import IDEA_OUTPUT_SCHEMA, load_schema

TITLE_LEN = 70
SECTION_LEN = 1200
STEP_LEN = 300
QUESTION_LEN = 300
CORRECTION_LEN = 100
# A shorter quote ("і", "так") is found in almost any text and proves nothing.
MIN_QUOTE_CHARS = 8

SECTIONS = ("summary", "problem", "solution", "hypothesis", "benefit", "risks")

_URL = re.compile(r"(?:https?://|www\.)[^\s<>()\[\]\"'«»]+", re.IGNORECASE)
_APOSTROPHES = re.compile(r"['’ʼ`´]")
_NOT_WORD = re.compile(r"[\W_]+")


@dataclass(frozen=True, slots=True)
class CheckedIdeas:
    ideas: tuple[Idea, ...]
    rejected: tuple[RejectedItem, ...]
    proposed: int


def idea_schema(projects: Sequence[IdeaProject]) -> dict[str, Any]:
    """The answer schema for the model: project names are narrowed to the task's own list."""
    schema = load_schema(IDEA_OUTPUT_SCHEMA)
    names = schema["properties"]["ideas"]["items"]["properties"]["projects"]
    if projects:
        names["items"] = {"enum": [project.name for project in projects]}
    else:
        names["maxItems"] = 0
    return schema


class IdeaChecker:
    """Has the two methods AnswerReview needs: `problems` for the whole answer, `check` for its ideas."""

    def __init__(self, *, text: str, projects: Sequence[IdeaProject], max_items: int) -> None:
        self._text = _words(text)
        self._language = main_language(text)
        self._language_asked = False
        self._links = {_link_key(url) for url in _URL.findall(text)}
        self._projects = {project.name.casefold(): project for project in projects}
        self._max_items = max_items
        # Not the narrowed schema: an unknown project is dropped, it does not cost the whole answer.
        self._validator = Draft202012Validator(load_schema(IDEA_OUTPUT_SCHEMA))

    def problems(self, text: str) -> tuple[tuple[str, ...], Any]:
        problems, data = answer_problems(text, self._validator)
        if problems or self._language is None or self._language_asked:
            return problems, data
        wrong = [f"/ideas/{index}: written in {found}, but the message is in {self._language}; write `title`, every "
                 f"`text` and `questions` in {self._language} and keep every `quote` as it is"
                 for index, idea in enumerate(data["ideas"])
                 if (found := main_language(_written(idea))) not in (None, self._language)]
        self._language_asked = bool(wrong)
        return tuple(wrong), data

    def check(self, data: Mapping[str, Any]) -> CheckedIdeas:
        ideas: list[Idea] = []
        rejected: list[RejectedItem] = []
        for raw in data["ideas"]:
            idea = self._idea(raw)
            title = idea.title if idea is not None else clean_title(raw["title"], TITLE_LEN) or UNTITLED
            if idea is None:
                rejected.append(RejectedItem(title, RejectReason.NO_EVIDENCE, "no section rests on the text"))
            elif len(ideas) >= self._max_items:
                rejected.append(RejectedItem(title, RejectReason.LIMIT, "more ideas than max_items"))
            else:
                ideas.append(idea)
        return CheckedIdeas(ideas=tuple(ideas), rejected=tuple(rejected), proposed=len(data["ideas"]))

    def _idea(self, raw: Mapping[str, Any]) -> Idea | None:
        sections = {name: self._section(raw[name], SECTION_LEN) for name in SECTIONS}
        steps = tuple(step for step in (self._section(raw_step, STEP_LEN) for raw_step in raw["next_steps"]) if step)
        if not steps and not any(sections.values()):
            return None
        title = clean_title(self._own_links(raw["title"]), TITLE_LEN)
        if not title:
            title = UNTITLED
        projects: list[IdeaProject] = []
        for name in raw["projects"]:
            project = self._projects.get(" ".join(name.split()).casefold())
            if project is not None and project not in projects:
                projects.append(project)
        questions = tuple(q for q in (clean_inline(self._own_links(q), QUESTION_LEN) for q in raw["questions"]) if q)
        return Idea(
            title=title, next_steps=steps, projects=tuple(projects), questions=questions,
            corrections=self._corrections(raw["corrections"]), **sections,
        )

    def _section(self, raw: Mapping[str, str] | None, max_len: int) -> str | None:
        if raw is None or not self._quoted(raw["quote"]):
            return None
        return clean_prose(self._own_links(raw["text"]), max_len) or None

    def _quoted(self, quote: str) -> bool:
        words = _words(quote)
        if len(words) < MIN_QUOTE_CHARS and words != self._text:
            return False
        return _contains(self._text, words)

    def _corrections(self, raw: Sequence[Mapping[str, str]]) -> tuple[Correction, ...]:
        kept: list[Correction] = []
        for entry in raw:
            if not _contains(self._text, _words(entry["heard"])):
                continue
            heard = clean_inline(entry["heard"], CORRECTION_LEN)
            meant = clean_inline(self._own_links(entry["meant"]), CORRECTION_LEN)
            correction = Correction(heard=heard, meant=meant)
            if heard and meant and heard != meant and correction not in kept:
                kept.append(correction)
        return tuple(kept)

    def _own_links(self, text: str) -> str:
        """Drop every link the user did not give; the model has no other source for one."""
        return _URL.sub(lambda match: match[0] if _link_key(match[0]) in self._links else "", text)


def _written(raw: Mapping[str, Any]) -> str:
    """The model's own words in one idea; quotes and garbled words belong to the user."""
    sections = [raw[name] for name in SECTIONS if raw[name] is not None] + raw["next_steps"]
    return "\n".join([raw["title"], *(section["text"] for section in sections), *raw["questions"]])


def _words(text: str) -> str:
    """The words of a text in one spelling, for finding a quote: case, punctuation and spacing are ignored."""
    text = unicodedata.normalize("NFC", text).casefold().replace("ё", "е")
    return _NOT_WORD.sub(" ", _APOSTROPHES.sub("", text)).strip()


def _contains(text: str, words: str) -> bool:
    return bool(words) and f" {words} " in f" {text} "


def _link_key(url: str) -> str:
    return url.rstrip(".,;:!?…").casefold()
