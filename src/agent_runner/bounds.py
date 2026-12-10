"""Rewriting the agent's web tool arguments to the task's bounds.

The model may narrow the task's search bounds, never widen them. Every call is rebuilt from scratch: only
known fields are copied, each one checked, so nothing the model adds reaches seekrelay-mcp unchecked.

- `web_search`: `topic`, `language` and `country` are fixed by the task when it sets them; `time_range`,
  `max_results` and `depth` (basic < advanced) can only shrink; `include_domains` is cut to the task's list (a
  subdomain of an allowed domain stays allowed) and falls back to the whole list when nothing is left;
  the task's `exclude_domains` are always added.
- `web_extract`: only URLs that a web tool returned in this run (the URL ledger) can be fetched, as the
  tool returned them. A page can therefore never make the agent fetch an address of its own choosing.

Errors are ArgumentError with a fixed message for the model, never the value it sent.
"""

import re
from collections.abc import Mapping
from typing import Any

from .domain import SearchBounds
from .ledger import UrlLedger

MAX_QUERY_CHARS = 400
MAX_RESULTS = 20
DEFAULT_RESULTS = 5
MAX_DOMAINS = 20
MAX_EXTRACT_URLS = 5
MIN_PAGE_CHARS = 500
MAX_PAGE_CHARS = 8000
DEFAULT_PAGE_CHARS = 4000

_TIME_ORDER = ("day", "week", "month", "year")
_TOPICS = frozenset({"general", "news"})
_DEPTHS = frozenset({"basic", "advanced"})
_CODE = re.compile(r"^[a-z]{2}$")
_DOMAIN = re.compile(r"^(?=.{3,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


class ArgumentError(ValueError):
    """The call cannot be made; the message is shown to the model as `invalid_arguments: <message>`."""


def search_arguments(arguments: Mapping[str, Any], bounds: SearchBounds) -> dict[str, Any]:
    query = arguments.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ArgumentError("query must be a non-empty string")
    query = " ".join(query.split())
    if len(query) > MAX_QUERY_CHARS:
        raise ArgumentError(f"query must be at most {MAX_QUERY_CHARS} characters")
    result: dict[str, Any] = {"query": query}

    ceiling = bounds.max_results or MAX_RESULTS
    asked = _int(arguments.get("max_results"))
    result["max_results"] = max(1, min(asked if asked is not None else min(DEFAULT_RESULTS, ceiling), ceiling))

    asked_range = arguments.get("time_range")
    asked_range = asked_range if asked_range in _TIME_ORDER else None
    if bounds.time_range is not None:
        if asked_range is None or _TIME_ORDER.index(asked_range) > _TIME_ORDER.index(bounds.time_range):
            asked_range = bounds.time_range
    if asked_range is not None:
        result["time_range"] = asked_range

    topic = bounds.topic or _choice(arguments.get("topic"), _TOPICS)
    if topic is not None:
        result["topic"] = topic

    depth = _choice(arguments.get("depth"), _DEPTHS)
    if bounds.depth == "basic" or depth is None:
        depth = bounds.depth
    if depth is not None:
        result["depth"] = depth

    for key in ("language", "country"):
        value = getattr(bounds, key) or _code(arguments.get(key))
        if value is not None:
            result[key] = value

    asked_include = _domains(arguments.get("include_domains"))
    if bounds.include_domains:
        allowed = [d for d in asked_include if any(_within(d, b) for b in bounds.include_domains)]
        include = allowed or list(bounds.include_domains)
    else:
        include = asked_include
    if include:
        result["include_domains"] = include[:MAX_DOMAINS]

    exclude = list(dict.fromkeys([*bounds.exclude_domains, *_domains(arguments.get("exclude_domains"))]))
    if exclude:
        result["exclude_domains"] = exclude[:MAX_DOMAINS]
    return result


def extract_arguments(arguments: Mapping[str, Any], ledger: UrlLedger) -> dict[str, Any]:
    urls = arguments.get("urls")
    if isinstance(urls, str):
        urls = [urls]
    if not isinstance(urls, list) or not urls:
        raise ArgumentError("urls must be a non-empty list of URLs returned by web_search")
    if len(urls) > MAX_EXTRACT_URLS:
        raise ArgumentError(f"at most {MAX_EXTRACT_URLS} urls per call")
    known: list[str] = []
    for url in urls:
        entry = ledger.lookup(url) if isinstance(url, str) else None
        if entry is None:
            raise ArgumentError("only URLs returned by web_search in this run can be fetched")
        if entry.url not in known:
            known.append(entry.url)
    chars = _int(arguments.get("max_chars_per_page"))
    chars = DEFAULT_PAGE_CHARS if chars is None else max(MIN_PAGE_CHARS, min(chars, MAX_PAGE_CHARS))
    return {"urls": known, "max_chars_per_page": chars}


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _choice(value: Any, allowed: frozenset[str]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def _code(value: Any) -> str | None:
    if isinstance(value, str) and _CODE.match(value.strip().lower()):
        return value.strip().lower()
    return None


def _domains(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value[: MAX_DOMAINS * 2]:
        if not isinstance(item, str):
            continue
        domain = item.strip().lower().rstrip(".")
        if domain.startswith("*."):
            domain = domain[2:]
        if _DOMAIN.match(domain) and domain not in result:
            result.append(domain)
    return result


def _within(domain: str, allowed: str) -> bool:
    return domain == allowed or domain.endswith("." + allowed)
