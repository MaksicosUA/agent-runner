"""Boundaries between the deterministic runner and the outside world.

Each boundary has a real adapter (model server, seekrelay-mcp over stdio, knowledge-service CLI) and a
fake for tests. Budgets, argument rewriting and the URL ledger live in the agent loop, not in adapters,
so swapping an adapter can never bypass them.
"""

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any, Protocol

from .domain import (
    ArchiveOutcome,
    ChatMessage,
    CreatedNote,
    ExtractResult,
    ModelTurn,
    NoteDraft,
    SearchResult,
    ToolSpec,
    VaultNote,
)


class Clock(Protocol):
    def now(self) -> datetime:
        """Current time, timezone-aware."""
        ...

    def monotonic(self) -> float:
        """Seconds from an arbitrary origin, for runtime budgets."""
        ...


class ModelClient(Protocol):
    """A chat model with tool calling. Raises ModelError on transport or protocol failure."""

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolSpec],
        output_schema: Mapping[str, Any] | None,
        max_output_tokens: int,
    ) -> ModelTurn: ...


class SearchTools(Protocol):
    """The agent's only tools. Arguments arrive already rewritten to the task's bounds.

    Raises ToolCallError with the seekrelay-mcp error code; the loop turns it into a tool message.
    """

    def tool_specs(self) -> Sequence[ToolSpec]:
        """Tools the server actually offers (web_extract may be absent)."""
        ...

    async def web_search(self, arguments: Mapping[str, Any]) -> SearchResult: ...

    async def web_extract(self, arguments: Mapping[str, Any]) -> ExtractResult: ...


class VaultGateway(Protocol):
    """Vault access through knowledge-service only. Writes are scoped-writer create and archive.

    All paths are POSIX paths relative to the Vault root. Raises VaultError on refusal or failure.
    """

    def read_note(self, path: str) -> str:
        """Markdown body of one valid note (without YAML)."""
        ...

    def find_notes(
        self, *, tag: str, created_from: date | None = None, created_to: date | None = None,
        include_archived: bool = True,
    ) -> Sequence[VaultNote]:
        """Notes carrying `tag`, created within the inclusive date bounds."""
        ...

    def existing_basenames(self) -> frozenset[str]:
        """File names (without .md) of every note in the Vault, for Vault-wide unique names."""
        ...

    def list_notes(self) -> Mapping[str, str]:
        """Every note in the Vault: Vault-relative path to knowledge-service note state."""
        ...

    @property
    def obsidian_prefix(self) -> tuple[str, ...]:
        """Path of the Vault inside the Obsidian root, the first segments of a canonical wikilink."""
        ...

    def create_note(self, draft: NoteDraft, *, scopes: Sequence[str]) -> CreatedNote: ...

    def archive_note(
        self, path: str, *, expected_revision: str, target: str, scopes: Sequence[str], dry_run: bool = False
    ) -> ArchiveOutcome: ...
