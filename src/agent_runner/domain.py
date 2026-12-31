"""Immutable value objects shared by the runner stages.

Field names follow task.schema.json, agent-output.schema.json and docs/runner-api-contract.md, so that
loaders and renderers map one to one. Nothing here does I/O or validation beyond types.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal


class ToolName(StrEnum):
    WEB_SEARCH = "web_search"
    WEB_EXTRACT = "web_extract"


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunReason(StrEnum):
    MANUAL = "manual"
    MCP_DEBUG = "mcp_debug"
    SCHEDULE = "schedule"
    CATCH_UP = "catch_up"


class RejectReason(StrEnum):
    """Why a proposed item was not written (journal `rejected[].reason`)."""

    UNKNOWN_SOURCE = "unknown_source"
    DUPLICATE = "duplicate"
    SCHEMA = "schema"
    SKILL_NOT_IN_PROFILE = "skill_not_in_profile"
    WEAK_SOURCE = "weak_source"
    NOT_A_JOB = "not_a_job"  # Work Route cards: a page about a person or a list of jobs
    STALE = "stale"
    LIMIT = "limit"
    NO_EVIDENCE = "no_evidence"  # capture tasks: nothing in the idea rests on the user's text


# --- Task file (task.schema.json) -------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SearchBounds:
    """Bounds the runner imposes on every web_search call. The model may narrow them, never widen."""

    time_range: Literal["day", "week", "month", "year"] | None = None
    topic: Literal["general", "news"] | None = None
    depth: Literal["basic", "advanced"] | None = None
    language: str | None = None
    country: str | None = None
    max_results: int | None = None
    include_domains: tuple[str, ...] = ()
    exclude_domains: tuple[str, ...] = ()
    min_interval_seconds: int = 0


@dataclass(frozen=True, slots=True)
class Limits:
    max_items: int
    max_searches: int
    min_items: int = 0
    max_extracts: int = 0
    max_turns: int = 20
    max_runtime_seconds: int = 900
    max_total_tokens: int = 200_000


@dataclass(frozen=True, slots=True)
class DigestSpec:
    enabled: bool
    folder: str = "08_daily/agent-feeds"


@dataclass(frozen=True, slots=True)
class OutputSpec:
    note_type: Literal["research", "inbox", "knowledge", "idea"]
    status: str
    folder: str
    tags: tuple[str, ...] = ()
    projects: tuple[str, ...] = ()
    digest: DigestSpec = DigestSpec(enabled=False)
    sink: Literal["vault", "workroute"] = "vault"


@dataclass(frozen=True, slots=True)
class DedupeSpec:
    keys: tuple[str, ...]
    window_days: int


@dataclass(frozen=True, slots=True)
class RetentionSpec:
    days: int | None
    archive_folder: str | None = None


@dataclass(frozen=True, slots=True)
class ContextSpec:
    profile: str | None
    history_days: int
    notes: tuple[str, ...] = ()
    profile_source: Literal["vault", "workroute"] = "vault"


@dataclass(frozen=True, slots=True)
class Task:
    """A validated task file. `prompt` is kept as written; it is resolved and confined separately."""

    id: str
    title: str
    enabled: bool
    schedule: str
    timezone: str
    model: str
    prompt: str
    context: ContextSpec
    tools: frozenset[ToolName]
    search: SearchBounds
    limits: Limits
    output: OutputSpec
    dedupe: DedupeSpec
    retention: RetentionSpec
    source_path: Path


# --- Capture task file (capture-task.schema.json) -----------------------------------------------------


@dataclass(frozen=True, slots=True)
class IdeaProject:
    """A project an idea may belong to. `note` is the Vault-relative path of its note, `name` the file name."""

    note: str
    name: str
    about: str | None = None
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CaptureLimits:
    max_items: int = 5
    max_runtime_seconds: int = 600
    max_total_tokens: int = 60_000


@dataclass(frozen=True, slots=True)
class CaptureTask:
    """A validated task file with `kind: capture`. It is never scheduled and has no tools."""

    id: str
    title: str
    enabled: bool
    timezone: str
    model: str
    prompt: str
    projects: tuple[IdeaProject, ...]
    limits: CaptureLimits
    note_type: str
    status: str
    folder: str
    tags: tuple[str, ...]
    source_path: Path


# --- models.yaml ------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ModelProfile:
    """One entry of models.yaml. Holds the name of the key variable, never the key itself."""

    name: str
    provider: Literal["openai-compatible", "anthropic"]
    model: str
    base_url: str | None = None
    structured_output: Literal["json_schema", "json_object"] | None = None
    max_output_tokens: int | None = None
    api_key_env: str | None = None
    ready_url: str | None = None  # answers 2xx once the model is loaded; scheduled runs wait for it


# --- Skills profile note --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    level: str
    note_link: str | None = None
    aliases: tuple[str, ...] = ()  # other spellings, only in the Work Route profile


@dataclass(frozen=True, slots=True)
class SkillsProfile:
    skills: tuple[Skill, ...]
    goals: str
    search_constraints: str

    def skill_names(self) -> frozenset[str]:
        return frozenset(skill.name for skill in self.skills)


# --- Web tools (seekrelay-mcp) ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SearchHit:
    url: str
    canonical_url: str
    title: str
    snippet: str = ""
    published_at: str | None = None


@dataclass(frozen=True, slots=True)
class SearchResult:
    """`llm_text` goes to the model and is untrusted; `hits` feed the runner's URL ledger."""

    hits: tuple[SearchHit, ...]
    llm_text: str
    provider: str = ""
    executed_query: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ExtractedPage:
    url: str
    canonical_url: str
    chars: int = 0
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class ExtractResult:
    pages: tuple[ExtractedPage, ...]
    failed_urls: tuple[str, ...]
    llm_text: str
    provider: str = ""


# --- Model conversation -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    input_schema: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class ToolCall:
    """A tool call as the model sent it. `invalid_arguments` marks arguments that were not a JSON object;
    then `arguments` is empty and the loop answers with a tool error instead of calling the tool."""

    id: str
    name: str
    arguments: Mapping[str, Any]
    invalid_arguments: bool = False


@dataclass(frozen=True, slots=True)
class ChatMessage:
    """One conversation message in a provider-neutral form.

    `replay` is copied unchanged from `ModelTurn.replay` into the assistant message that records that turn:
    some providers (Anthropic thinking blocks) require their own content back, byte for byte. Only the
    adapter that produced it reads it. `is_error` marks a tool message that reports a failed call.
    """

    role: Literal["system", "user", "assistant", "tool"]
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    replay: tuple[Any, ...] = ()
    is_error: bool = False


@dataclass(frozen=True, slots=True)
class ModelTurn:
    """One model response: either tool calls or a final text answer, plus token usage.

    `stop_reason` is one of end_turn, tool_use, max_tokens, refusal, other. `served_model` is the model
    that actually answered when the provider reports it (a server-side fallback can change it).
    """

    text: str | None
    tool_calls: tuple[ToolCall, ...]
    tokens_in: int
    tokens_out: int
    stop_reason: str
    replay: tuple[Any, ...] = ()
    served_model: str | None = None


# --- Agent answer (agent-output.schema.json) --------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Source:
    """After checking, `url` is the URL a web tool returned and `canonical_url` is SeekRelay's form of it."""

    url: str
    title: str
    published_at: str | None = None
    canonical_url: str | None = None


@dataclass(frozen=True, slots=True)
class AgentItem:
    title: str
    summary: str
    relevance: str
    skills_match: tuple[str, ...]
    skills_gap: tuple[str, ...]
    facts: Mapping[str, str]
    sources: tuple[Source, ...]
    tags: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AgentOutput:
    items: tuple[AgentItem, ...]
    run_notes: str


@dataclass(frozen=True, slots=True)
class RejectedItem:
    title: str
    reason: RejectReason
    detail: str = ""


# --- Ideas of a capture task (idea-output.schema.json) ------------------------------------------------


@dataclass(frozen=True, slots=True)
class Correction:
    """Words speech recognition garbled: what the text says and what the model took it to mean."""

    heard: str
    meant: str


@dataclass(frozen=True, slots=True)
class Idea:
    """One checked idea, its texts ready for Markdown. A section is None when the user did not state it."""

    title: str
    summary: str | None = None
    problem: str | None = None
    solution: str | None = None
    hypothesis: str | None = None
    benefit: str | None = None
    risks: str | None = None
    next_steps: tuple[str, ...] = ()
    projects: tuple[IdeaProject, ...] = ()
    questions: tuple[str, ...] = ()
    corrections: tuple[Correction, ...] = ()


# --- Vault ------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VaultNote:
    """A note found by a filtered Vault query: enough for history titles, retention and archiving.

    knowledge-service search does not return `created` or `sources`; date bounds are applied by the query
    itself, and URLs for dedupe come from the runner's own dedupe log.
    """

    path: str
    title: str
    revision: str
    note_type: str
    status: str
    note_id: str | None = None

    @property
    def archived(self) -> bool:
        return self.path.startswith("09_archive/")


@dataclass(frozen=True, slots=True)
class NoteDraft:
    """A rendered note ready for `knowledge-service create --metadata`."""

    path: str
    note_type: str
    title: str
    author: str
    metadata: Mapping[str, Any]
    body: str


@dataclass(frozen=True, slots=True)
class CreatedNote:
    path: str
    note_id: str
    revision: str


@dataclass(frozen=True, slots=True)
class ArchiveOutcome:
    path: str
    archived: bool
    target: str | None = None
    blocked_reason: str | None = None


# --- Runs -------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RunSummary:
    searches: int = 0
    extracts: int = 0
    turns: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    duration_s: int = 0
    items_proposed: int = 0
    items_accepted: int = 0
    items_rejected: int = 0
    notes_created: int = 0
    notes_archived: int = 0
    archive_blocked: int = 0
    cards_created: int = 0


@dataclass(frozen=True, slots=True)
class RunRecord:
    run_id: str
    task: str
    status: RunStatus
    dry_run: bool
    reason: RunReason
    model: str
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    summary: RunSummary = field(default_factory=RunSummary)
    notes: tuple[str, ...] = ()
    digest_path: str | None = None
    error: str | None = None
