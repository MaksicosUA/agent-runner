"""Fakes for the runner's boundaries: a scripted model, scripted search tools and a manual clock.

They record what the runner sends, so tests can check the conversation, the offered tools and the
rewritten tool arguments. Nothing here touches the network.
"""

import asyncio
import json
from collections.abc import Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from agent_runner.config import load_task
from agent_runner.domain import (
    ArchiveOutcome, ChatMessage, CreatedNote, ExtractedPage, ExtractResult, ModelTurn, NoteDraft, SearchHit,
    SearchResult, Skill, SkillsProfile, Task, ToolCall, ToolSpec, VaultNote,
)
from agent_runner.errors import ToolCallError, VaultError

EXAMPLE_TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks" / "tech-radar.yaml"
PROFILE = SkillsProfile(skills=(Skill("Python", "advanced"), Skill("RAG", "middle")), goals="", search_constraints="")
SEARCH_SPEC = ToolSpec("web_search", "Search the public web.", {"type": "object"})
EXTRACT_SPEC = ToolSpec("web_extract", "Fetch pages.", {"type": "object"})


def example_task() -> Task:
    return load_task(EXAMPLE_TASK)


class ManualClock:
    def __init__(self) -> None:
        self.now_s = 1000.0

    def now(self) -> datetime:
        return datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)

    def monotonic(self) -> float:
        return self.now_s


@dataclass
class ModelCall:
    messages: list[ChatMessage]
    tools: list[str]
    output_schema: Mapping[str, Any] | None
    max_output_tokens: int


Step = ModelTurn | Callable[[ModelCall], ModelTurn] | BaseException


class FakeModel:
    """Answers each `complete()` with the next step: a ModelTurn, a function of the call, or an exception."""

    def __init__(self, *steps: Step, clock: ManualClock | None = None, seconds_per_turn: float = 0.0) -> None:
        self.steps = list(steps)
        self.calls: list[ModelCall] = []
        self.clock = clock
        self.seconds_per_turn = seconds_per_turn

    async def complete(self, messages, *, tools, output_schema, max_output_tokens) -> ModelTurn:
        call = ModelCall(list(messages), [spec.name for spec in tools], output_schema, max_output_tokens)
        self.calls.append(call)
        if self.clock is not None:
            self.clock.now_s += self.seconds_per_turn
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step(call) if callable(step) else step


class HangingModel:
    async def complete(self, messages, *, tools, output_schema, max_output_tokens) -> ModelTurn:
        await asyncio.sleep(3600)
        raise AssertionError("not reached")


def calls(*tool_calls: ToolCall, stop: str = "tool_use", tokens: int = 100, replay: tuple = ()) -> ModelTurn:
    return ModelTurn(text=None, tool_calls=tuple(tool_calls), tokens_in=tokens, tokens_out=10, stop_reason=stop, replay=replay)


def text(content: str, *, tokens: int = 100, stop: str = "end_turn", served: str | None = None) -> ModelTurn:
    return ModelTurn(text=content, tool_calls=(), tokens_in=tokens, tokens_out=10, stop_reason=stop, served_model=served)


def search_call(query: str = "agent frameworks", call_id: str = "c1", **arguments: Any) -> ToolCall:
    return ToolCall(id=call_id, name="web_search", arguments={"query": query, **arguments})


def answer_json(*urls: str, title: str = "LangGraph Platform 1.0", skills: Sequence[str] = ("python",)) -> str:
    item = {
        "title": title,
        "summary": "A platform for running agent graphs in production.",
        "relevance": "It builds on the Python and RAG skills from the profile.",
        "skills_match": list(skills),
        "skills_gap": [],
        "facts": {"kind": "framework"},
        "sources": [{"url": url, "title": "Release notes"} for url in urls],
        "tags": ["agents"],
    }
    return json.dumps({"items": [item], "run_notes": ""})


@dataclass
class FakeSearchTools:
    """Returns hits `https://example.org/<n>` numbered across calls; records rewritten arguments."""

    specs: tuple[ToolSpec, ...] = (SEARCH_SPEC, EXTRACT_SPEC)
    errors: list[ToolCallError | None] = field(default_factory=list)
    searches: list[dict[str, Any]] = field(default_factory=list)
    extracts: list[dict[str, Any]] = field(default_factory=list)
    hang: bool = False

    def tool_specs(self) -> Sequence[ToolSpec]:
        return self.specs

    async def web_search(self, arguments: Mapping[str, Any]) -> SearchResult:
        self.searches.append(dict(arguments))
        if self.hang:
            await asyncio.sleep(3600)
        if self.errors:
            error = self.errors.pop(0)
            if error is not None:
                raise error
        n = len(self.searches)
        hits = tuple(
            SearchHit(url=f"https://example.org/{n}-{i}", canonical_url=f"https://example.org/{n}-{i}",
                      title=f"Hit {n}-{i}", published_at="2026-12-05")
            for i in (1, 2)
        )
        return SearchResult(hits=hits, llm_text=f"UNTRUSTED results for search {n}", provider="fake")

    async def web_extract(self, arguments: Mapping[str, Any]) -> ExtractResult:
        self.extracts.append(dict(arguments))
        pages = tuple(ExtractedPage(url=url, canonical_url=url) for url in arguments["urls"])
        return ExtractResult(pages=pages, failed_urls=(), llm_text="UNTRUSTED page text", provider="fake")


# --- orchestration (A3-10) --------------------------------------------------------------------------

PROFILE_PATH = "05_knowledge/profile/Профіль навичок.md"
PROFILE_BODY = (
    "# Профіль навичок\n\n## Навички\n\n| Навичка | Рівень | Нотатка |\n| --- | --- | --- |\n"
    "| Python | senior | |\n| RAG | middle | |\n\n## Цілі\n\nGOAL-MARKER агентні системи.\n"
)


def fixed(value: Any) -> Callable[[Any], Any]:
    """A model or tools factory that always yields `value` as an async context manager."""
    @asynccontextmanager
    async def factory(_: Any):
        yield value
    return factory


@dataclass
class StoredNote:
    note: VaultNote
    created: date
    tags: tuple[str, ...]


class FakeVault:
    """An in-memory VaultGateway. Records creates and archives; `fail_create` maps a create index to an error,
    `block` maps a path to the code its archive is refused with."""

    def __init__(self, *, profile_body: str = PROFILE_BODY, notes: Sequence[StoredNote] = (), today: date = date(2026, 12, 10)):
        self.bodies = {PROFILE_PATH: profile_body}
        self.notes = list(notes)
        self.today = today
        self.created: list[tuple[NoteDraft, tuple[str, ...]]] = []
        self.archived: list[tuple[str, str, bool]] = []
        self.block: dict[str, str] = {}
        self.fail_create: dict[int, VaultError] = {}
        self.queries: list[dict[str, Any]] = []

    @property
    def obsidian_prefix(self) -> tuple[str, ...]:
        return ("KnowLedgeVault",)

    def read_note(self, path: str) -> str:
        if path not in self.bodies:
            raise VaultError("missing", code="not_found")
        return self.bodies[path]

    def find_notes(self, *, tag, created_from=None, created_to=None, include_archived=True):
        self.queries.append({"tag": tag, "created_from": created_from, "created_to": created_to,
                             "include_archived": include_archived})
        return [
            stored.note for stored in self.notes
            if tag in stored.tags
            and (created_from is None or stored.created >= created_from)
            and (created_to is None or stored.created <= created_to)
            and (include_archived or not stored.note.archived)
        ]

    def existing_basenames(self) -> frozenset[str]:
        return frozenset(Path(path).stem for path in self.list_notes())

    def list_notes(self) -> dict[str, str]:
        return {PROFILE_PATH: "draft", **{stored.note.path: "registered" for stored in self.notes}}

    def create_note(self, draft: NoteDraft, *, scopes):
        index = len(self.created)
        if index in self.fail_create:
            raise self.fail_create[index]
        self.created.append((draft, tuple(scopes)))
        note = VaultNote(path=draft.path, title=draft.title, revision=f"rev-{index}", note_type=draft.note_type,
                         status=draft.metadata.get("status", ""))
        self.notes.append(StoredNote(note, self.today, tuple(draft.metadata.get("tags", ()))))
        return CreatedNote(path=draft.path, note_id=f"id-{index}", revision=f"rev-{index}")

    def archive_note(self, path, *, expected_revision, target, scopes, dry_run=False):
        if path in self.block:
            return ArchiveOutcome(path=path, archived=False, target=target, blocked_reason=self.block[path])
        self.archived.append((path, target, dry_run))
        return ArchiveOutcome(path=path, archived=not dry_run, target=target)
