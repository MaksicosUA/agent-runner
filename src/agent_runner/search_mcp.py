"""SearchTools over seekrelay-mcp: the runner is the MCP host, the server runs as a STDIO subprocess.

The server is trusted to follow docs/seekrelay-mcp-contract.md, its data is not: the model gets the text
`content`, the runner reads only `structuredContent`, field by field, and drops entries that do not fit.

- Only `web_search` and `web_extract` are offered, and only those the task allows and the server lists.
- A tool error (`isError`) becomes ToolCallError with the contract code; the run goes on.
- A failed start, a dead server or a protocol error becomes SearchServerError; the run fails, because a
  run without working search would look successful with zero items.
- The child gets only the MCP SDK's safe variables (HOME, PATH, …) plus the SeekRelay settings
  (SEEKRELAY_*, SEARXNG_*, TAVILY_*, EXA_*, BRAVE_*), never the model keys.
"""

import os
import re
import sys
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

import anyio
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from .domain import ExtractedPage, ExtractResult, SearchHit, SearchResult, ToolName, ToolSpec
from .errors import RunnerError, SearchServerError, ToolCallError

TOOL_ERROR_CODES = frozenset({
    "query_rejected", "rate_limited", "invalid_arguments", "provider_rejected",
    "search_unavailable", "not_configured", "internal_error",
})
PASS_THROUGH = re.compile(r"^(SEEKRELAY_|SEARXNG_|TAVILY_|EXA_|BRAVE_)[A-Z0-9_]*$")
MAX_TEXT_CHARS = 64 * 1024
MAX_HITS = 20
MAX_PAGES = 20
MAX_FIELD_CHARS = 4096
DEFAULT_CALL_TIMEOUT = 75.0
DEFAULT_START_TIMEOUT = 30.0


@dataclass(frozen=True, slots=True)
class SearchServer:
    """How to start seekrelay-mcp. `env` adds variables to the filtered environment."""

    command: str = "seekrelay-mcp"
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    cwd: Path | None = None


def server_environment(environ: Mapping[str, str], extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {key: value for key, value in environ.items() if PASS_THROUGH.match(key)}
    env.update(extra or {})
    return env


class SeekRelayTools:
    """Use `connect()`; one instance per run."""

    def __init__(self, session: ClientSession, specs: Sequence[ToolSpec], call_timeout: float) -> None:
        self._session = session
        self._specs = tuple(specs)
        self._call_timeout = call_timeout

    @classmethod
    @asynccontextmanager
    async def connect(
        cls,
        server: SearchServer,
        *,
        allowed: Collection[str],
        environ: Mapping[str, str] | None = None,
        errlog: TextIO = sys.stderr,
        call_timeout: float = DEFAULT_CALL_TIMEOUT,
        start_timeout: float = DEFAULT_START_TIMEOUT,
    ) -> AsyncIterator["SeekRelayTools"]:
        params = StdioServerParameters(
            command=server.command,
            args=list(server.args),
            env=server_environment(os.environ if environ is None else environ, server.env),
            cwd=server.cwd,
        )
        started = False
        try:
            async with stdio_client(params, errlog=errlog) as (receive, send):
                async with ClientSession(receive, send, read_timeout_seconds=call_timeout) as session:
                    with anyio.fail_after(start_timeout):
                        await session.initialize()
                        listed = await session.list_tools()
                    specs = [
                        ToolSpec(name=tool.name, description=tool.description or "", input_schema=dict(tool.input_schema))
                        for tool in listed.tools
                        if tool.name in {ToolName.WEB_SEARCH, ToolName.WEB_EXTRACT} and tool.name in allowed
                    ]
                    if not any(spec.name == ToolName.WEB_SEARCH for spec in specs):
                        raise SearchServerError("the search server does not offer web_search")
                    started = True
                    yield cls(session, specs, call_timeout)
        except BaseException as error:
            # The SDK's task groups wrap everything, the caller's own errors included; unwrap them.
            leaves = _leaves(error)
            chosen = next((leaf for leaf in leaves if isinstance(leaf, SearchServerError)), None)
            if chosen is None and started:
                chosen = leaves[0] if len(leaves) == 1 else next(
                    (leaf for leaf in leaves if isinstance(leaf, RunnerError)), None)
            if chosen is not None and chosen is not error:
                raise chosen from None
            if started or chosen is not None or not _failure(error):
                raise
            raise SearchServerError("the search server could not be started") from None

    def tool_specs(self) -> Sequence[ToolSpec]:
        return self._specs

    async def web_search(self, arguments: Mapping[str, Any]) -> SearchResult:
        text, data = await self._call(ToolName.WEB_SEARCH, arguments)
        hits: list[SearchHit] = []
        results = data.get("results")
        for raw in results[:MAX_HITS] if isinstance(results, list) else []:
            if not isinstance(raw, dict) or not _text(raw.get("url")):
                continue
            url = raw["url"]
            hits.append(SearchHit(
                url=url,
                canonical_url=raw["canonical_url"] if _text(raw.get("canonical_url")) else url,
                title=raw["title"] if _text(raw.get("title")) else "",
                snippet=raw["snippet"] if _text(raw.get("snippet")) else "",
                published_at=raw["published_at"] if _text(raw.get("published_at")) else None,
            ))
        query = data.get("query")
        return SearchResult(
            hits=tuple(hits),
            llm_text=text,
            provider=data["provider"] if _text(data.get("provider")) else "",
            executed_query=query if isinstance(query, dict) else {},
        )

    async def web_extract(self, arguments: Mapping[str, Any]) -> ExtractResult:
        text, data = await self._call(ToolName.WEB_EXTRACT, arguments)
        pages: list[ExtractedPage] = []
        raw_pages = data.get("pages")
        for raw in raw_pages[:MAX_PAGES] if isinstance(raw_pages, list) else []:
            if not isinstance(raw, dict) or not _text(raw.get("url")):
                continue
            chars = raw.get("chars")
            pages.append(ExtractedPage(
                url=raw["url"],
                canonical_url=raw["canonical_url"] if _text(raw.get("canonical_url")) else raw["url"],
                chars=chars if isinstance(chars, int) and not isinstance(chars, bool) and chars >= 0 else 0,
                truncated=raw.get("truncated") is True,
            ))
        failed_raw = data.get("failed")
        failed = tuple(
            item["url"] for item in (failed_raw[:MAX_PAGES] if isinstance(failed_raw, list) else [])
            if isinstance(item, dict) and _text(item.get("url"))
        )
        return ExtractResult(
            pages=tuple(pages),
            failed_urls=failed,
            llm_text=text,
            provider=data["provider"] if _text(data.get("provider")) else "",
        )

    async def _call(self, name: str, arguments: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        if not any(spec.name == name for spec in self._specs):
            raise ToolCallError(f"{name} is not available", code="not_configured")
        try:
            result = await self._session.call_tool(name, dict(arguments), read_timeout_seconds=self._call_timeout)
        except Exception:
            raise SearchServerError("the search server stopped answering") from None
        text = "".join(
            block.text for block in result.content if getattr(block, "type", None) == "text" and isinstance(block.text, str)
        )[:MAX_TEXT_CHARS]
        if result.is_error:
            code, _, message = text.partition(": ")
            if code not in TOOL_ERROR_CODES:
                # The SDK's own input-schema errors have no code; the contract treats them as invalid_arguments.
                code, message = "invalid_arguments", "the search server rejected the arguments"
            raise ToolCallError(" ".join(message.split())[:300] or code, code=code)
        if not isinstance(result.structured_content, dict):
            raise ToolCallError("the search tool returned no structured result", code="internal_error")
        return text, result.structured_content


def _text(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= MAX_FIELD_CHARS


def _leaves(error: BaseException) -> list[BaseException]:
    if isinstance(error, BaseExceptionGroup):
        return [leaf for inner in error.exceptions for leaf in _leaves(inner)]
    return [error]


def _failure(error: BaseException) -> bool:
    """True for start-up failures (spawn, handshake, timeout), also inside exception groups. Cancellation
    and KeyboardInterrupt are not failures and pass through."""
    if isinstance(error, BaseExceptionGroup):
        return all(_failure(inner) for inner in error.exceptions)
    return isinstance(error, Exception)
