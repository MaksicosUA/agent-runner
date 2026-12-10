"""The URL ledger: every URL a web tool returned in this run.

An agent source is accepted only if the ledger holds it. The note then carries the URL exactly as the tool
returned it, never the model's spelling, plus SeekRelay's `canonical_url` for dedupe. So a lookup may be
lenient (scheme, host case, default port, fragment, trailing slash) without letting an unreturned URL
into the Vault: the worst a lenient match can do is pick another URL that a tool really returned.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
import re
from urllib.parse import urlsplit

from .domain import ExtractResult, SearchResult

MAX_URL_LENGTH = 2048
MAX_ENTRIES = 5000
_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:$|[T ])")
_DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    url: str
    canonical_url: str
    title: str = ""
    published_at: str | None = None  # YYYY-MM-DD or None


class UrlLedger:
    def __init__(self) -> None:
        self._entries: list[LedgerEntry] = []
        self._index: dict[str, LedgerEntry] = {}

    def record_search(self, result: SearchResult) -> None:
        for hit in result.hits:
            self._record(hit.url, hit.canonical_url, hit.title, hit.published_at)

    def record_extract(self, result: ExtractResult) -> None:
        # Only pages that were fetched; failed URLs prove nothing.
        for page in result.pages:
            self._record(page.url, page.canonical_url, "", None)

    def lookup(self, url: str) -> LedgerEntry | None:
        key = match_key(url)
        return None if key is None else self._index.get(key)

    def __len__(self) -> int:
        return len(self._entries)

    def __iter__(self) -> Iterator[LedgerEntry]:
        return iter(self._entries)

    def _record(self, url: object, canonical: object, title: object, published_at: object) -> None:
        if len(self._entries) >= MAX_ENTRIES or not isinstance(url, str) or match_key(url) is None:
            return
        if not isinstance(canonical, str) or match_key(canonical) is None:
            canonical = url
        entry = LedgerEntry(
            url=url, canonical_url=canonical, title=title if isinstance(title, str) else "",
            published_at=iso_date(published_at),
        )
        keys = {match_key(url), match_key(canonical)}
        if all(key in self._index for key in keys):
            return  # seen before; the first record wins
        self._entries.append(entry)
        for key in keys:
            if key is not None:
                self._index.setdefault(key, entry)


def match_key(url: str) -> str | None:
    """A lookup key, or None for anything that is not a plain public http(s) URL."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH:
        return None
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").rstrip(".")
    if scheme not in _DEFAULT_PORTS or not host or parts.username is not None or parts.password is not None:
        return None
    netloc = host if port is None or port == _DEFAULT_PORTS[scheme] else f"{host}:{port}"
    path = parts.path.rstrip("/") or "/"
    query = f"?{parts.query}" if parts.query else ""
    return f"{netloc}{path}{query}"


def iso_date(value: object) -> str | None:
    """YYYY-MM-DD from a date or an ISO date-time string; None for anything else, including invalid dates."""
    if not isinstance(value, str):
        return None
    match = _DATE.match(value)
    if match is None:
        return None
    try:
        return date.fromisoformat(match.group(1)).isoformat()
    except ValueError:
        return None
