"""One run of one task, from the Vault context to the run journal.

Steps (docs/specification.md, «Потік одного запуску»):

1. Context: the confined prompt, the skills profile (personal-data check, skill links resolved against the
   Vault), the task's extra context notes (the same personal-data check), the titles of the task's notes for
   `history_days` and `dedupe.window_days`, the dedupe log.
2. Agent: the model and seekrelay-mcp are opened for this run only; AgentLoop holds budgets and the ledger.
3. Dedupe against the log, the Vault titles and the run itself.
4. Write, unless dry run: each note through `knowledge-service create --scoped-writer`; the note's keys go to
   the dedupe log right after the note is published, so a later failure cannot make the next run repeat it.
5. Archive notes older than `retention.days`. A refused move leaves the note in place, is named in the
   digest and makes the run `partial`.
6. Digest note with links to the new notes, rejected items and archive results.
7. Journal: written as `running` at the start and replaced at the end, whatever happened.

A dry run does all of this except the writes: notes and digest are kept as drafts in the journal, archiving
runs as `archive --dry-run`, and the dedupe log is not touched.

With `output.sink: workroute` steps 1, 3 and 4 use the Work Route database instead of the Vault: the history
is the titles of the cards already there, dedupe also checks those cards, and the write is `INSERT OR IGNORE`
of the new cards. No note, digest or archive is written. The profile comes from the Vault note or, with
`context.profile_source: workroute`, from the app's own profile.json.

A capture task (`kind: capture`) has a pipeline of its own, `_capture`: a message of the user becomes idea
notes, without search, history, dedupe log, archive or digest (capture.py). Its journal names the message by id
and length and never holds its text; only a dry run keeps drafts.

The caller must hold the runner lock (journal.runner_lock) around `execute()` and `run_opened()`. The
server splits a run in two: `open_run()` journals it as `queued` and returns its id at once, `run_opened()`
runs it later; a cancel takes effect at the next step boundary.
"""

import asyncio
from collections.abc import Callable, Collection, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
import hashlib
from pathlib import Path, PurePosixPath
import time
from typing import Any
from zoneinfo import ZoneInfo

from .agent_loop import AgentLoop
from .capture import CaptureOutcome, CaptureRequest, ask, bare_idea, build_capture_messages
from .config import RunnerConfig
from .context import build_messages
from .dedupe import DedupeEntry, DedupeLog, dedupe_items, item_keys, key_hash, normalize_text
from .domain import (
    AgentItem, ArchiveOutcome, CaptureTask, ModelProfile, NoteDraft, RejectedItem, RejectReason, RunReason, RunStatus,
    RunSummary, Task, VaultNote,
)
from .errors import (
    ConfigError, InvalidRequest, ModelError, RunCancelled, RunnerError, TaskDisabled, UnknownModel, UnknownPrompt,
    UnknownTask, VaultError,
)
from .idea_render import render_idea
from .interfaces import Clock, ModelClient, SearchTools, VaultGateway
from .journal import RunJournal
from .models import make_model_client
from .paths import RunnerPaths
from .profile import load_context_notes, load_profile, resolve_skill_links
from .progress import RunProgress
from .prompts import list_prompt_variants, read_prompt
from .readiness import Probe, answers
from .render import NameRegistry, RunContext, RunStats, render_digest, render_note
from .search_mcp import SeekRelayTools
from .settings import SearchServerSettings
from .user_profile import UserProfile, load_user_profile
from .workroute import KnownCard, WorkRouteDb, card_from_item, card_id

DEFAULT_MAX_OUTPUT_TOKENS = 4096
MAX_ARCHIVE_PER_RUN = 50
MAX_JOURNAL_URLS = 500
MAX_WORKROUTE_HISTORY = 150
DIGEST_TYPE = "daily"
NO_COMPANY = "не указано"
ALREADY_IN_WORKROUTE = "already in Work Route"

ModelFactory = Callable[[ModelProfile], AbstractAsyncContextManager[ModelClient]]
ToolsFactory = Callable[[Task], AbstractAsyncContextManager[SearchTools]]


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def monotonic(self) -> float:
        return time.monotonic()


@dataclass(frozen=True, slots=True)
class RunRequest:
    task: str
    dry_run: bool = True
    reason: RunReason = RunReason.MANUAL
    model: str | None = None
    slot: datetime | None = None
    prompt: str | None = None  # a prompt variant name; None is the task's main prompt


def seekrelay_tools(settings: SearchServerSettings) -> ToolsFactory:
    """seekrelay-mcp started per run; the env file is read at that moment."""
    def factory(task: Task) -> AbstractAsyncContextManager[SearchTools]:
        return SeekRelayTools.connect(settings.server(), allowed=task.tools)
    return factory


def default_models(profile: ModelProfile) -> AbstractAsyncContextManager[ModelClient]:
    return make_model_client(profile)  # the adapters are async context managers that close their client


class Orchestrator:
    def __init__(
        self,
        *,
        paths: RunnerPaths,
        config: RunnerConfig,
        vault: VaultGateway,
        tools_factory: ToolsFactory,
        model_factory: ModelFactory = default_models,
        clock: Clock | None = None,
        workroute_db: Path | None = None,
        workroute_profile: Path | None = None,
        search_ready_url: str | None = None,
        probe: Probe = answers,
    ) -> None:
        self.paths = paths
        self.config = config
        self.vault = vault
        self.tools_factory = tools_factory
        self.model_factory = model_factory
        self.clock = clock or SystemClock()
        self.workroute_db = workroute_db
        self.workroute_profile = workroute_profile
        self.search_ready_url = search_ready_url
        self.probe = probe
        self.journal = RunJournal(paths.runs_dir)
        self.dedupe_log = DedupeLog(paths.dedupe_log)

    def prepare(self, request: RunRequest | CaptureRequest) -> tuple[Task | CaptureTask, ModelProfile]:
        """Check the request before anything is journaled."""
        if isinstance(request, CaptureRequest):
            request.check()
            task = self.config.captures.get(request.task)
        else:
            task = self.config.tasks.get(request.task)
        if task is None:
            raise UnknownTask("no such task")
        model_name = request.model or task.model
        profile = self.config.models.get(model_name)
        if profile is None:
            raise UnknownModel("no such model profile in models.yaml")
        if not task.enabled and not request.dry_run:
            raise TaskDisabled("the task is disabled; only a dry run is allowed")
        if isinstance(task, Task) and task.output.sink == "workroute" and self.workroute_db is None:
            raise ConfigError("the workroute sink needs workroute.db in runner.yaml")
        if isinstance(task, Task) and task.context.profile_source == "workroute" and self.workroute_profile is None:
            raise ConfigError("context.profile_source workroute needs workroute.profile in runner.yaml")
        if request.prompt is not None:
            if not request.dry_run:
                raise InvalidRequest("a prompt variant is only allowed for dry runs")
            if request.prompt not in list_prompt_variants(task, self.paths):
                raise UnknownPrompt("no such prompt variant")
        return task, profile

    def services(self, task: Task | CaptureTask) -> dict[str, str]:
        """What a run of this task needs and where to ask for it; only services with a `ready_url`."""
        wanted = {
            "search": self.search_ready_url if isinstance(task, Task) else None,
            "model": self.config.models[task.model].ready_url,
        }
        return {name: url for name, url in wanted.items() if url is not None}

    def housekeeping(self, *, keep: Collection[str] = ()) -> None:
        """Close journals of runs that died and drop old journals. Call under the runner lock.

        `keep` names runs this process still owns (the server's queue), which must not be closed.
        """
        now = self.clock.now()
        self.journal.close_unfinished(now, keep=keep)
        self.journal.prune(now)

    async def execute(self, request: RunRequest | CaptureRequest) -> dict[str, Any]:
        """Check, journal and run one request at once (CLI `run`, `tick` and `idea`)."""
        self.prepare(request)
        self.housekeeping()
        return await self.run_opened(self.open_run(request))

    def open_run(self, request: RunRequest | CaptureRequest) -> "RunState":
        """Check the request, reserve its run id and journal it as `queued` (the server answers with it)."""
        task, model_profile = self.prepare(request)
        local = self.clock.now().astimezone(ZoneInfo(task.timezone))
        run_id = self.journal.reserve(task.id, local)
        state = RunState(run_id=run_id, task=task, request=request, model_profile=model_profile, created_at=local,
                         prompt_variant=request.prompt)
        self.journal.write(state.record())
        return state

    def cancel_queued(self, state: "RunState") -> dict[str, Any]:
        """Close a run that never started."""
        state.status = RunStatus.CANCELLED
        state.error = "cancelled"
        state.finished_at = self.clock.now().astimezone(state.created_at.tzinfo)
        self.journal.write(state.record())
        return state.record()

    async def run_opened(self, state: "RunState", should_stop: Callable[[], bool] | None = None) -> dict[str, Any]:
        """Run a journaled request. `should_stop` is asked between writes; a True answer ends the run as
        `cancelled` at that step boundary, with the notes published so far listed. Cancelling the asyncio
        task stops it at the next model or tool call."""
        state.should_stop = should_stop or (lambda: False)
        state.started_at = self.clock.now().astimezone(state.created_at.tzinfo)
        state.status = RunStatus.RUNNING
        self.journal.write(state.record())
        state.started_mono = self.clock.monotonic()
        state.progress = RunProgress(self.clock, on_change=lambda: self._live(state))
        started = state.started_mono
        try:
            if isinstance(state.task, CaptureTask):
                await self._capture(state, state.task, state.request, state.model_profile)
            else:
                await self._pipeline(state, state.task, state.model_profile, state.created_at.date())
        except RunCancelled:
            state.status = RunStatus.CANCELLED
            state.error = "cancelled"
        except RunnerError as error:
            state.fail(error.code, error.message)
            if isinstance(error, ModelError) and (error.server_type or error.server_message):
                state.server_error = {"type": error.server_type, "message": error.server_message}
        except asyncio.CancelledError:
            state.status = RunStatus.CANCELLED
            state.error = "cancelled"
            self._finish(state, started)
            raise
        except Exception as error:  # the type only: messages of foreign exceptions may carry web or Vault text
            state.fail("internal_error", f"unexpected {type(error).__name__}")
        self._finish(state, started)
        return state.record()

    def _finish(self, state: "RunState", started: float) -> None:
        if state.progress is not None:
            # A step still open at the end never finished: name it with the run's own error code.
            state.progress.close(state.error or "failed")
        state.duration_s = max(0, round(self.clock.monotonic() - started))
        state.finished_at = self.clock.now().astimezone(state.created_at.tzinfo)
        self.journal.write(state.record())

    def _live(self, state: "RunState") -> None:
        """Rewrite the journal after every step, so `GET /runs/{id}` shows the run while it runs. A failed
        live update must never fail the run; the final write in `_finish` still raises."""
        if state.loop is not None:
            state.absorb(state.loop)
        try:
            self.journal.write(state.record())
        except RunnerError:
            pass

    # --- the pipeline -------------------------------------------------------------------------------

    async def _pipeline(self, state: "RunState", task: Task, model_profile: ModelProfile, day: date) -> None:
        workroute = task.output.sink == "workroute"
        p = state.progress
        p.begin("context")
        prompt = read_prompt(task, self.paths, state.request.prompt)
        state.prompt_sha256 = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        user: UserProfile | None = None
        if task.context.profile_source == "workroute":
            user = load_user_profile(self.workroute_profile)
            profile = user.skills
        else:
            profile = load_profile(self.vault, task.context.profile)
        context_notes = load_context_notes(self.vault, task.context.notes)
        notes = self.vault.list_notes()
        profile, unlinked = resolve_skill_links(profile, notes, self.vault.obsidian_prefix)
        state.unlinked_skills = len(unlinked)

        cards: list[KnownCard] = []
        if workroute:
            db = WorkRouteDb(self.workroute_db)
            cards = db.known_cards()
            if db.skipped:
                state.warn(f"the Work Route database has {db.skipped} unreadable cards; they were skipped")
            history_titles = [_card_line(card) for card in cards[:MAX_WORKROUTE_HISTORY]]
            window_titles: list[str] = []
        else:
            history = self._task_notes(task, day - timedelta(days=task.context.history_days))
            if task.dedupe.window_days == task.context.history_days:
                window = history
            else:
                window = self._task_notes(task, day - timedelta(days=task.dedupe.window_days))
            history_titles = [note.title for note in history]
            window_titles = [note.title for note in window]

        seen = self.dedupe_log.load(task.id, since=day - timedelta(days=task.dedupe.window_days))
        if self.dedupe_log.skipped:
            state.warn(f"the dedupe log has {self.dedupe_log.skipped} unreadable lines; they were skipped")

        messages = build_messages(
            task, prompt=prompt, profile=profile, history_titles=history_titles, day=day, notes=context_notes,
            user=user,
        )
        p.end()
        max_output = model_profile.max_output_tokens or DEFAULT_MAX_OUTPUT_TOKENS
        async with self.model_factory(model_profile) as model, self.tools_factory(task) as tools:
            loop = AgentLoop(model=model, tools=tools, task=task, profile=profile, clock=self.clock,
                             max_output_tokens=max_output, day=day, progress=p)
            state.loop = loop
            try:
                agent = await loop.run(messages)
            finally:
                state.absorb(loop)
        answer = agent.answer
        state.proposed = answer.proposed

        p.begin("dedupe")
        result = dedupe_items(
            answer.items, kinds=task.dedupe.keys, seen=seen, vault_titles=window_titles,
            task_id=task.id, run_id=state.run_id, day=day,
        )
        kept: Sequence[AgentItem] = result.kept
        after_dedupe = result.rejected
        if workroute:
            kept, known = _known_items(kept, cards)
            after_dedupe = (*result.rejected, *known)
        p.end(count=len(kept), rejected=len(after_dedupe))
        rejected = (*answer.rejected, *after_dedupe)
        state.rejected = list(rejected)
        state.accepted_count = len(kept)
        if len(kept) < task.limits.min_items:
            state.warn("fewer accepted items than min_items")

        ctx = RunContext(
            task=task, run_id=state.run_id, model=", ".join(agent.served_models) or model_profile.model,
            day=day, profile=profile,
        )
        p.begin("write")
        stems: list[str] = []
        names: NameRegistry | None = None
        if workroute:
            written = self._write_cards(state, task, ctx, kept)
        else:
            names = NameRegistry(PurePosixPath(path).stem for path in notes)
            stems = self._write_notes(state, task, ctx, names, kept)
            written = len(stems)
        p.end(count=written)
        if not workroute:
            p.begin("archive")
            archived = self._archive(state, task, day)
            p.end(count=state.archived, blocked=state.archive_blocked)
            if task.output.digest.enabled:
                p.begin("digest")
                digest = render_digest(
                    ctx, created=stems, rejected=rejected, archived=archived, run_notes=answer.run_notes,
                    names=names, unlinked_skills=unlinked,
                    stats=RunStats(
                        turns=state.turns, searches=state.searches, tokens_in=state.tokens_in,
                        tokens_out=state.tokens_out,
                        duration_s=max(0, round(self.clock.monotonic() - state.started_mono)),
                    ),
                )
                if state.dry_run:
                    state.drafts.append(digest)
                else:
                    state.checkpoint()
                    state.digest_path = self.vault.create_note(digest, scopes=(task.output.digest.folder,)).path
                p.end()
        state.status = RunStatus.PARTIAL if state.archive_blocked else RunStatus.SUCCEEDED

    async def _capture(
        self, state: "RunState", task: CaptureTask, request: CaptureRequest, model_profile: ModelProfile,
    ) -> None:
        p = state.progress
        p.begin("context")
        prompt = read_prompt(task, self.paths, request.prompt)
        state.prompt_sha256 = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        notes = self.vault.list_notes()
        projects = tuple(project for project in task.projects if project.note in notes)
        if len(projects) < len(task.projects):  # a link to a missing note would make the Vault refuse the idea
            state.warn(f"{len(task.projects) - len(projects)} project notes are missing in the Vault; not offered")
        local = request.received_at.astimezone(ZoneInfo(task.timezone))
        messages = build_capture_messages(task, request, prompt=prompt, projects=projects, local=local)
        p.end(count=len(projects))

        outcome = CaptureOutcome()
        try:
            async with self.model_factory(model_profile) as model:
                await ask(
                    model, messages, task=task, request=request, projects=projects, clock=self.clock,
                    max_output_tokens=model_profile.max_output_tokens or DEFAULT_MAX_OUTPUT_TOKENS,
                    progress=p, outcome=outcome,
                )
        finally:
            state.turns, state.tokens_in, state.tokens_out = outcome.turns, outcome.tokens_in, outcome.tokens_out
            state.served_models = [outcome.served_model] if outcome.served_model else []
        state.proposed = outcome.proposed
        # A title is made of the user's words, so a write run journals only the reason.
        state.rejected = [
            item if state.dry_run else RejectedItem("", item.reason, item.detail) for item in outcome.rejected
        ]
        ideas = outcome.ideas
        if outcome.problem is not None:
            state.warn(f"the model gave no usable answer ({outcome.problem}); the note holds the text alone")
            ideas = (bare_idea(request, local),)
        state.accepted_count = len(outcome.ideas)

        p.begin("write")
        names = NameRegistry(PurePosixPath(path).stem for path in notes)
        complete = True
        for idea in ideas:
            draft = render_idea(
                idea, task, names, source_text=request.text, source=request.source, received_at=local,
                run_id=state.run_id, model=outcome.served_model or model_profile.model,
                obsidian_prefix=self.vault.obsidian_prefix,
            )
            if state.dry_run:
                state.drafts.append(draft)
                state.accepted.append({"title": idea.title, "note": draft.path, "sources": []})
                continue
            state.checkpoint()
            try:
                created = self.vault.create_note(draft, scopes=(task.folder,))
            except VaultError as error:
                if not state.notes:
                    raise
                # The first note already holds the whole text. Failing now would make the caller send it again.
                state.warn(f"a further idea was not written: {error.code}")
                complete = False
                break
            state.notes.append(created.path)
            state.accepted.append({"title": idea.title, "note": created.path, "sources": []})
            self._live(state)  # a crash from here on must leave a journal that names the note
        p.end(count=len(state.notes) or len(state.drafts))
        state.status = RunStatus.SUCCEEDED if complete and outcome.problem is None else RunStatus.PARTIAL

    def _task_notes(self, task: Task, created_from: date) -> list[VaultNote]:
        notes = self.vault.find_notes(tag=f"agent-task/{task.id}", created_from=created_from)
        # Digests carry the task tag too, but they are not findings.
        found = [note for note in notes if note.note_type != DIGEST_TYPE]
        return sorted(found, key=lambda note: PurePosixPath(note.path).stem, reverse=True)

    def _write_notes(
        self, state: "RunState", task: Task, ctx: RunContext, names: NameRegistry, items: Sequence[AgentItem],
    ) -> list[str]:
        stems: list[str] = []
        for item in items:
            draft = render_note(item, ctx, names)
            stems.append(PurePosixPath(draft.path).stem)
            if state.dry_run:
                state.drafts.append(draft)
                state.accepted.append({"title": item.title, "note": draft.path, "sources": [s.url for s in item.sources]})
                continue
            state.checkpoint()
            created = self.vault.create_note(draft, scopes=(task.output.folder,))
            state.notes.append(created.path)
            state.accepted.append({"title": item.title, "note": created.path, "sources": [s.url for s in item.sources]})
            self.dedupe_log.append(_entries(item, task, state.run_id, ctx.day))
        return stems

    def _write_cards(self, state: "RunState", task: Task, ctx: RunContext, items: Sequence[AgentItem]) -> int:
        """Insert the new cards in one transaction. A card whose id appeared meanwhile is left untouched and
        the item is reported as a duplicate."""
        cards = [card_from_item(item, run_id=state.run_id, day=ctx.day) for item in items]
        if state.dry_run:
            state.card_drafts.extend(cards)
            for item, card in zip(items, cards):
                state.accepted.append(_card_accepted(item, card))
            return len(cards)
        state.checkpoint()
        inserted = set(WorkRouteDb(self.workroute_db).insert_cards(cards))
        for item, card in zip(items, cards):
            if card["id"] in inserted:
                state.positions.append({"id": card["id"], "title": card["title"], "company": card["company"]})
                state.accepted.append(_card_accepted(item, card))
                self.dedupe_log.append(_entries(item, task, state.run_id, ctx.day))
            else:
                state.rejected.append(RejectedItem(item.title, RejectReason.DUPLICATE, ALREADY_IN_WORKROUTE))
                state.accepted_count -= 1
        return len(state.positions)

    def _archive(self, state: "RunState", task: Task, day: date) -> list[ArchiveOutcome]:
        days = task.retention.days
        if days is None or task.retention.archive_folder is None:
            return []
        # Older than `days`: created on or before day - days - 1.
        old = self.vault.find_notes(
            tag=f"agent-task/{task.id}", created_to=day - timedelta(days=days + 1), include_archived=False,
        )
        outcomes: list[ArchiveOutcome] = []
        candidates = [
            note for note in old
            if not note.archived and note.note_type != DIGEST_TYPE and _within(note.path, task.output.folder)
        ]
        for note in sorted(candidates, key=lambda note: note.path)[:MAX_ARCHIVE_PER_RUN]:
            state.checkpoint()
            target = f"{task.retention.archive_folder}/{PurePosixPath(note.path).name}"
            try:
                outcome = self.vault.archive_note(
                    note.path, expected_revision=note.revision, target=target, scopes=(task.output.folder,),
                    dry_run=state.dry_run,
                )
            except VaultError as error:
                # One refused move must not undo a run whose notes are already published.
                outcome = ArchiveOutcome(path=note.path, archived=False, target=target, blocked_reason=error.code)
            outcomes.append(outcome)
            if outcome.archived:
                state.archived += 1
            elif outcome.blocked_reason:
                state.archive_blocked += 1
                state.warn(f"archiving was refused: {outcome.blocked_reason}")
        if len(candidates) > MAX_ARCHIVE_PER_RUN:
            state.warn("more notes are due for archiving than one run moves; the rest follow next run")
        return outcomes


# --- run state ----------------------------------------------------------------------------------------


@dataclass
class RunState:
    """A run in progress: the source of its journal record."""

    run_id: str
    task: Task | CaptureTask
    request: RunRequest | CaptureRequest
    model_profile: ModelProfile
    created_at: datetime
    status: RunStatus = RunStatus.QUEUED
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: str | None = None
    error_message: str | None = None
    server_error: dict[str, str | None] | None = None
    duration_s: int = 0
    started_mono: float = 0.0
    searches: int = 0
    extracts: int = 0
    turns: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    proposed: int = 0
    accepted_count: int = 0
    archived: int = 0
    archive_blocked: int = 0
    unlinked_skills: int = 0
    digest_path: str | None = None
    notes: list[str] = field(default_factory=list)
    positions: list[dict[str, str]] = field(default_factory=list)
    accepted: list[dict[str, Any]] = field(default_factory=list)
    rejected: list[RejectedItem] = field(default_factory=list)
    drafts: list[NoteDraft] = field(default_factory=list)
    card_drafts: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)
    urls_seen: list[str] = field(default_factory=list)
    tool_errors: list[str] = field(default_factory=list)
    served_models: list[str] = field(default_factory=list)
    prompt_variant: str | None = None
    prompt_sha256: str | None = None
    progress: RunProgress | None = None
    loop: AgentLoop | None = None
    should_stop: Callable[[], bool] = lambda: False

    @property
    def dry_run(self) -> bool:
        return self.request.dry_run

    def checkpoint(self) -> None:
        """A step boundary between writes: stop here if a cancel was requested."""
        if self.should_stop():
            raise RunCancelled("the run was cancelled")

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def fail(self, code: str, message: str) -> None:
        self.status = RunStatus.FAILED
        self.error = code
        self.error_message = message

    def progress_field(self) -> dict[str, Any] | None:
        """What the run is doing now, for a run that is running; None for every other status."""
        if self.status != RunStatus.RUNNING or self.progress is None:
            return None
        return self.progress.current() or {"step": "idle", "now_s": self.progress.now_s()}

    def absorb(self, loop: AgentLoop) -> None:
        self.searches, self.extracts, self.turns = loop.searches, loop.extracts, loop.turns
        self.tokens_in, self.tokens_out = loop.tokens_in, loop.tokens_out
        self.queries = list(loop.queries)
        self.urls_seen = [entry.url for entry in loop.ledger][:MAX_JOURNAL_URLS]
        self.tool_errors = list(loop.tool_errors)
        self.served_models = list(loop.served_models)

    def record(self) -> dict[str, Any]:
        summary = RunSummary(
            searches=self.searches, extracts=self.extracts, turns=self.turns,
            tokens_in=self.tokens_in, tokens_out=self.tokens_out, duration_s=self.duration_s,
            items_proposed=self.proposed, items_accepted=self.accepted_count,
            items_rejected=len(self.rejected), notes_created=len(self.notes),
            notes_archived=self.archived, archive_blocked=self.archive_blocked,
            cards_created=len(self.positions),
        )
        return {
            "run_id": self.run_id,
            "task": self.task.id,
            "status": self.status.value,
            "dry_run": self.dry_run,
            "reason": self.request.reason.value,
            "model": self.model_profile.name,
            "prompt": {"variant": self.prompt_variant, "sha256": self.prompt_sha256},
            "created_at": _iso(self.created_at),
            "started_at": _iso(self.started_at),
            "finished_at": _iso(self.finished_at),
            "summary": asdict(summary),
            "progress": self.progress_field(),
            "notes": list(self.notes),
            "positions": list(self.positions),
            "digest_path": self.digest_path,
            "error": self.error,
            "slot": _iso(self.request.slot),
            **({"message": self.request.public()} if isinstance(self.request, CaptureRequest) else {}),
            "detail": {
                "untrusted": ["queries", "urls_seen", "accepted", "rejected", "drafts", "server_error",
                              "positions", "cards"],
                "error_message": self.error_message,
                "server_error": self.server_error,
                "served_models": self.served_models,
                "queries": self.queries,
                "urls_seen": self.urls_seen,
                "accepted": self.accepted,
                "rejected": [
                    {"title": item.title, "reason": item.reason.value, "detail": item.detail} for item in self.rejected
                ],
                "warnings": self.warnings,
                "tool_errors": self.tool_errors,
                "timeline": self.progress.timeline() if self.progress is not None else [],
                "timeline_truncated": self.progress.truncated if self.progress is not None else False,
                "unlinked_skills": self.unlinked_skills,
                "drafts": [
                    {"path": draft.path, "type": draft.note_type, "title": draft.title,
                     "metadata": dict(draft.metadata), "body": draft.body}
                    for draft in self.drafts
                ],
                "cards": list(self.card_drafts),
            },
        }


def _entries(item: AgentItem, task: Task, run_id: str, day: date) -> list[DedupeEntry]:
    return [
        DedupeEntry(task=task.id, day=day, kind=kind, key_hash=key_hash(key), run_id=run_id)
        for kind, key in item_keys(item, task.dedupe.keys)
    ]


def _card_accepted(item: AgentItem, card: dict[str, str]) -> dict[str, Any]:
    return {"title": item.title, "card": card["id"], "sources": [s.url for s in item.sources]}


def _card_line(card: KnownCard) -> str:
    """A card as one line of the "already found" list: the company is left out when there is none."""
    if card.company and card.company != NO_COMPANY:
        return f"{card.title} — {card.company}"
    return card.title


def _company_key(company: str, title: str) -> str:
    return normalize_text(f"{company} {title}")


def _known_items(
    items: Sequence[AgentItem], cards: Sequence[KnownCard],
) -> tuple[list[AgentItem], list[RejectedItem]]:
    """Split the items into new ones and those already in the Work Route database.

    A card is the same when its id equals `card_id(item)`, or when the company and the title match after
    normalising. A title alone is not a duplicate: many vacancies share one.
    """
    ids = {card.id for card in cards if card.id}
    # «не указано» is the app's placeholder, not a company: it must not make two vacancies the same.
    companies = {_company_key(card.company, card.title) for card in cards if card.company not in ("", NO_COMPANY)}
    kept: list[AgentItem] = []
    known: list[RejectedItem] = []
    for item in items:
        company = str(item.facts.get("company", "")).strip()
        same_company = company not in ("", NO_COMPANY) and _company_key(company, item.title) in companies
        if card_id(item) in ids or same_company:
            known.append(RejectedItem(item.title, RejectReason.DUPLICATE, ALREADY_IN_WORKROUTE))
        else:
            kept.append(item)
    return kept, known


def _within(path: str, folder: str) -> bool:
    parts, base = PurePosixPath(path).parts, PurePosixPath(folder).parts
    return len(parts) > len(base) and parts[: len(base)] == base


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat(timespec="seconds")
