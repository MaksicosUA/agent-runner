"""The agent loop: the model talks, the runner holds the tools, the budgets and the URL ledger.

One run, step by step:

1. Each turn the model gets the history and the tools it may still use. A tool is offered while its call
   budget lasts; on the last allowed turn, after the budgets are spent, or for the retry, no tools are
   offered and one closing note asks for the answer. Without tools an `openai-compatible` server also gets
   the answer schema as `response_format`.
2. Tool calls are answered one by one, each with a tool message, so every call id gets its result:
   - arguments are rebuilt to the task's bounds (bounds.py); `web_extract` accepts only ledger URLs;
   - `web_search` calls are paced: two of them start at least `search.min_interval_seconds` apart;
   - a call over budget, to a tool not offered, with broken or cut-off arguments, or failing in
     seekrelay-mcp gets an error message `<code>: <text>` and the run goes on;
   - every URL a tool returned is recorded in the ledger, which later vouches for the answer's sources.
3. A turn without tool calls is the answer. AnswerReview checks it; the first invalid answer gets one
   retry without tools, the second raises OutputInvalid.

The loop reports its model turns, its tool calls and the answer review as steps to `progress` (progress.py):
step names, times and counts only, never text.

Hard limits fail the run with BudgetExceeded and nothing is written: turns, total tokens, and run time.
Every model and tool call is bounded by the time left, because a provider may ask to wait without limit
(the anthropic SDK obeys Retry-After). A model refusal raises ModelError `model_refused`; an answer turn cut off
by the output limit or the server context raises `model_output_truncated` instead of spending the retry.

The assistant message of each turn carries `ModelTurn.replay` unchanged (Anthropic thinking blocks).
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, TypeVar

from .answer import AnswerChecker, AnswerReview, CheckedAnswer, window_days_for
from .bounds import ArgumentError, extract_arguments, search_arguments
from .domain import ChatMessage, SkillsProfile, Task, ToolCall, ToolName, ToolSpec
from .errors import BudgetExceeded, ModelError, SearchUnavailable, ToolCallError
from .interfaces import Clock, ModelClient, SearchTools
from .ledger import UrlLedger
from .progress import RunProgress
from .schemas import AGENT_OUTPUT_SCHEMA, load_schema

CLOSING_NOTE = (
    "Tool use is over for this run. Answer now: return only the JSON object that matches the answer schema, "
    "using only sources that the tools returned."
)
NO_RESULTS = "No results."
T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class AgentRun:
    """A finished loop. `queries` are the search texts as sent; `ledger` lists every URL the tools returned."""

    answer: CheckedAnswer
    ledger: UrlLedger
    searches: int
    extracts: int
    turns: int
    tokens_in: int
    tokens_out: int
    queries: tuple[str, ...]
    tool_errors: tuple[str, ...]
    served_models: tuple[str, ...]
    searches_ok: int


class _Deadline:
    def __init__(self, clock: Clock, seconds: float) -> None:
        self._clock = clock
        self._end = clock.monotonic() + seconds

    def left(self) -> float:
        left = self._end - self._clock.monotonic()
        if left <= 0:
            raise BudgetExceeded("the run exceeded its time limit")
        return left

    async def bound(self, call: Awaitable[T]) -> T:
        try:
            left = self.left()
        except BudgetExceeded:
            close = getattr(call, "close", None)  # the coroutine was created but will never run
            if close is not None:
                close()
            raise
        try:
            return await asyncio.wait_for(call, left)
        except TimeoutError:
            raise BudgetExceeded("the run exceeded its time limit") from None


class AgentLoop:
    """One run of one task. Call `run()` once."""

    def __init__(
        self,
        *,
        model: ModelClient,
        tools: SearchTools,
        task: Task,
        profile: SkillsProfile,
        clock: Clock,
        max_output_tokens: int,
        day: date | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        progress: RunProgress | None = None,
    ) -> None:
        self._model = model
        self._tools = tools
        self._task = task
        self._limits = task.limits
        self._clock = clock
        self._sleep = sleep
        self.progress = progress or RunProgress(clock)
        self._waited = 0.0
        self._max_output_tokens = max_output_tokens
        self._schema = load_schema(AGENT_OUTPUT_SCHEMA)
        self.ledger = UrlLedger()
        self._review = AnswerReview(AnswerChecker(
            profile=profile, ledger=self.ledger, max_items=task.limits.max_items, day=day,
            window_days=window_days_for(task.search.time_range),
            free_gaps=task.output.sink == "workroute", jobs_only=task.output.sink == "workroute",
        ))
        self._specs = [spec for spec in tools.tool_specs() if spec.name in task.tools]
        self.searches = 0
        self.searches_ok = 0
        self._last_search: float | None = None
        self.extracts = 0
        self.turns = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.queries: list[str] = []
        self.tool_errors: list[str] = []
        self.served_models: list[str] = []

    async def run(self, messages: Sequence[ChatMessage]) -> AgentRun:
        deadline = _Deadline(self._clock, self._limits.max_runtime_seconds)
        history = list(messages)
        closing = False
        while True:
            if self.turns >= self._limits.max_turns:
                raise BudgetExceeded("the run reached its turn limit without a valid answer")
            offer = [] if closing or self.turns == self._limits.max_turns - 1 else self._available()
            if not offer and not closing:
                closing = True
                history.append(ChatMessage(role="user", content=CLOSING_NOTE))

            self.progress.begin("model", turn=self.turns + 1)
            turn = await deadline.bound(self._model.complete(
                history, tools=offer, output_schema=self._schema, max_output_tokens=self._max_output_tokens,
            ))
            self.progress.end(tokens_in=turn.tokens_in, tokens_out=turn.tokens_out,
                              tool_calls=len(turn.tool_calls))
            self.turns += 1
            self.tokens_in += turn.tokens_in
            self.tokens_out += turn.tokens_out
            if turn.served_model and turn.served_model not in self.served_models:
                self.served_models.append(turn.served_model)
            if self.tokens_in + self.tokens_out > self._limits.max_total_tokens:
                raise BudgetExceeded("the run exceeded its token limit")
            history.append(ChatMessage(
                role="assistant", content=turn.text or "", tool_calls=turn.tool_calls, replay=turn.replay,
            ))
            if turn.stop_reason == "refusal":
                raise ModelError("the model refused the task", code="model_refused")
            if turn.stop_reason == "max_tokens" and not turn.tool_calls:
                # A cut answer is incomplete JSON or empty (reasoning used the room): a retry hits the same limit.
                raise ModelError(
                    "the model's answer was cut off by its output limit or the server's context size; "
                    "raise max_output_tokens in models.yaml or the context of the model server",
                    code="model_output_truncated",
                )

            if turn.tool_calls:
                offered = {spec.name for spec in offer}
                cut_off = turn.stop_reason == "max_tokens"
                for call in turn.tool_calls:
                    step = _tool_step(call.name)
                    self._waited = 0.0
                    self.progress.begin(step, turn=self.turns)
                    content, is_error = await self._answer(call, offered, cut_off, deadline)
                    waited = {"waited_s": round(self._waited, 1)} if step == "search" and self._waited > 0 else {}
                    self.progress.end(error=self.tool_errors[-1] if is_error else None, **waited)
                    history.append(ChatMessage(role="tool", content=content, tool_call_id=call.id, is_error=is_error))
                continue

            if self.searches > 0 and self.searches_ok == 0:
                raise SearchUnavailable("no web_search call succeeded in this run")
            self.progress.begin("review", turn=self.turns)
            outcome = self._review.submit(turn.text or "")
            if isinstance(outcome, CheckedAnswer):
                self.progress.end(items=len(outcome.items))
                return AgentRun(
                    answer=outcome, ledger=self.ledger, searches=self.searches, extracts=self.extracts,
                    turns=self.turns, tokens_in=self.tokens_in, tokens_out=self.tokens_out,
                    queries=tuple(self.queries), tool_errors=tuple(self.tool_errors),
                    served_models=tuple(self.served_models), searches_ok=self.searches_ok,
                )
            self.progress.end(error="invalid_answer")
            history.append(ChatMessage(role="user", content=outcome.message))
            closing = True

    def _available(self) -> list[ToolSpec]:
        left = {
            ToolName.WEB_SEARCH: self.searches < self._limits.max_searches,
            ToolName.WEB_EXTRACT: self.extracts < self._limits.max_extracts,
        }
        return [spec for spec in self._specs if left.get(spec.name, False)]

    async def _answer(self, call: ToolCall, offered: set[str], cut_off: bool, deadline: _Deadline) -> tuple[str, bool]:
        if cut_off:
            return self._error("invalid_arguments", "the call was cut off by the output limit; make it again")
        if call.name not in offered:
            return self._error("unknown_tool", "this tool is not available now; use an offered tool or answer")
        if call.invalid_arguments:
            return self._error("invalid_arguments", "arguments must be a JSON object")
        try:
            if call.name == ToolName.WEB_SEARCH:
                return await self._search(call.arguments, deadline)
            return await self._extract(call.arguments, deadline)
        except ArgumentError as error:
            return self._error("invalid_arguments", str(error))
        except ToolCallError as error:
            return self._error(error.code, error.message)

    async def _search(self, arguments: Mapping[str, Any], deadline: _Deadline) -> tuple[str, bool]:
        if self.searches >= self._limits.max_searches:
            return self._error("budget_exhausted", "no web_search calls are left; answer now")
        bounded = search_arguments(arguments, self._task.search)
        self._waited = await self._pace(deadline)
        self._last_search = self._clock.monotonic()
        self.searches += 1
        self.queries.append(bounded["query"])
        result = await deadline.bound(self._tools.web_search(bounded))
        self.searches_ok += 1
        self.ledger.record_search(result)
        return result.llm_text or NO_RESULTS, False

    async def _pace(self, deadline: _Deadline) -> float:
        """Wait so that two `web_search` calls start at least `min_interval_seconds` apart; returns the seconds
        it slept, so that the step can report the wait."""
        interval = self._task.search.min_interval_seconds
        if interval <= 0 or self._last_search is None:
            return 0.0
        wait = self._last_search + interval - self._clock.monotonic()
        if wait <= 0:
            return 0.0
        if wait >= deadline.left():
            raise BudgetExceeded("the run exceeded its time limit")
        await deadline.bound(self._sleep(wait))
        return wait

    async def _extract(self, arguments: Mapping[str, Any], deadline: _Deadline) -> tuple[str, bool]:
        if self.extracts >= self._limits.max_extracts:
            return self._error("budget_exhausted", "no web_extract calls are left; answer now")
        bounded = extract_arguments(arguments, self.ledger)
        self.extracts += 1
        result = await deadline.bound(self._tools.web_extract(bounded))
        self.ledger.record_extract(result)
        return result.llm_text or NO_RESULTS, False

    def _error(self, code: str, message: str) -> tuple[str, bool]:
        self.tool_errors.append(code)
        return f"{code}: {message}", True


def _tool_step(name: str) -> str:
    """The timeline step of one tool call."""
    if name == ToolName.WEB_SEARCH:
        return "search"
    if name == ToolName.WEB_EXTRACT:
        return "extract"
    return "tool"
