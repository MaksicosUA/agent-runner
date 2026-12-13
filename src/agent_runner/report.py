"""A4-8: a report that compares prompt variants over finished runs.

Pure functions only. The report reads journal records and nothing else: no files, no network, no task
files, no prompts, no profile, no Vault. Titles of accepted items come from web pages, so they are data.
"""

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
import re
import statistics
from typing import Any

from .errors import InvalidRequest

DAY = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
FINISHED = frozenset({"succeeded", "partial", "failed", "cancelled"})
COMPLETED = ("succeeded", "partial")
STATUSES = ("succeeded", "partial", "failed", "cancelled")
MIN_ITEMS_WARNING = "fewer accepted items than min_items"
MAX_TITLES = 10


def parse_day(text: str, name: str) -> date:
    """`YYYY-MM-DD` and nothing else; anything else raises InvalidRequest naming `name`."""
    match = DAY.match(text) if isinstance(text, str) else None
    if match is None:
        raise InvalidRequest(f"{name} must be a date YYYY-MM-DD")
    try:
        return date(*(int(part) for part in match.groups()))
    except ValueError:
        raise InvalidRequest(f"{name} must be a date YYYY-MM-DD") from None


def build_report(
    records: Iterable[Mapping[str, Any]], *, now: datetime, task: str | None = None,
    since: date | None = None, until: date | None = None, write_runs: bool = False,
) -> dict[str, Any]:
    """Sum up finished runs per prompt text. `records` may come in any order; the report sorts them itself."""
    entries = [entry for entry in (_counted(record, task=task, since=since, until=until, write_runs=write_runs)
                                   for record in records) if entry is not None]
    entries.sort(key=lambda entry: (entry.created, entry.run_id))
    groups: dict[tuple[str, str | None, str | None], _Group] = {}
    for entry in entries:
        group = groups.setdefault(entry.key, _Group(task=entry.key[0], variant=entry.key[1], sha256=entry.key[2]))
        _add(group, entry)
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "filters": {"task": task, "since": since.isoformat() if since is not None else None,
                    "until": until.isoformat() if until is not None else None, "write_runs": write_runs},
        "untrusted": ["groups[].accepted_titles"],
        "groups": [_document(group) for group in sorted(groups.values(), key=_order)],
    }


# --- which runs count ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Counted:
    key: tuple[str, str | None, str | None]
    run_id: str
    created: datetime
    created_text: str
    record: Mapping[str, Any]


def _counted(
    record: Any, *, task: str | None, since: date | None, until: date | None, write_runs: bool,
) -> _Counted | None:
    """The record if it counts, else None. A malformed record never raises: it is skipped."""
    if not isinstance(record, dict):
        return None
    run_id = _text(record.get("run_id"))
    task_id = _text(record.get("task"))
    status = _text(record.get("status"))
    created_text = _text(record.get("created_at"))
    if run_id is None or task_id is None or status is None or created_text is None:
        return None
    if status not in FINISHED:
        return None
    if record.get("dry_run") is not True and not write_runs:
        return None
    if task is not None and task_id != task:
        return None
    try:
        created = datetime.fromisoformat(created_text)
    except ValueError:
        return None
    if created.tzinfo is None or created.utcoffset() is None:
        return None
    day = created.date()  # the record's own offset decides the day
    if (since is not None and day < since) or (until is not None and day > until):
        return None
    prompt = _dict(record.get("prompt"))
    return _Counted(key=(task_id, _text(prompt.get("variant")), _text(prompt.get("sha256"))), run_id=run_id,
                    created=created, created_text=created_text, record=record)


# --- counting ----------------------------------------------------------------------------------------


@dataclass
class _Group:
    """Everything the report counts for one prompt text."""

    task: str
    variant: str | None
    sha256: str | None
    runs: int = 0
    statuses: Counter[str] = field(default_factory=Counter)
    errors: Counter[str] = field(default_factory=Counter)
    first: tuple[datetime, str] | None = None
    last: tuple[datetime, str] | None = None
    run_ids: list[str] = field(default_factory=list)
    completed: int = 0
    proposed: int = 0
    accepted: int = 0
    rejected: int = 0
    reasons: Counter[str] = field(default_factory=Counter)
    fewer: int = 0
    durations: list[int] = field(default_factory=list)
    tokens_in: list[int] = field(default_factory=list)
    tokens_out: list[int] = field(default_factory=list)
    searches: list[int] = field(default_factory=list)
    turns: list[int] = field(default_factory=list)
    titles: dict[str, tuple[str, int]] = field(default_factory=dict)


def _add(group: _Group, entry: _Counted) -> None:
    record = entry.record
    status = _text(record.get("status")) or ""
    group.runs += 1
    group.statuses[status] += 1
    if status in ("failed", "cancelled"):
        error = _text(record.get("error"))
        if error:
            group.errors[error] += 1
    if group.first is None or entry.created < group.first[0]:
        group.first = (entry.created, entry.created_text)
    if group.last is None or entry.created > group.last[0]:
        group.last = (entry.created, entry.created_text)
    group.run_ids.append(entry.run_id)
    if status not in COMPLETED:
        return  # every metric below is computed over completed runs only

    group.completed += 1
    summary = _dict(record.get("summary"))
    detail = _dict(record.get("detail"))
    group.proposed += _number(summary.get("items_proposed")) or 0
    group.accepted += _number(summary.get("items_accepted")) or 0
    group.rejected += _number(summary.get("items_rejected")) or 0
    for key, values in (("duration_s", group.durations), ("tokens_in", group.tokens_in),
                        ("tokens_out", group.tokens_out), ("searches", group.searches), ("turns", group.turns)):
        value = _number(summary.get(key))
        if value is not None:
            values.append(value)  # a run without the value is left out of that metric, not counted as 0
    for item in _list(detail.get("rejected")):
        reason = _text(_dict(item).get("reason"))
        if reason:
            group.reasons[reason] += 1
    if any(isinstance(warning, str) and warning.startswith(MIN_ITEMS_WARNING)
           for warning in _list(detail.get("warnings"))):
        group.fewer += 1
    seen: set[str] = set()
    for item in _list(detail.get("accepted")):
        title = _text(_dict(item).get("title"))
        if title is None:
            continue
        title = title.strip()
        if not title:
            continue
        compared = title.casefold()
        if compared in seen:
            continue  # a title counts once per run
        seen.add(compared)
        spelling, count = group.titles.get(compared, (title, 0))
        group.titles[compared] = (spelling, count + 1)


# --- the document -------------------------------------------------------------------------------------


def _order(group: _Group) -> tuple[Any, ...]:
    return (group.task, group.first[0], group.variant is not None, group.variant or "")


def _document(group: _Group) -> dict[str, Any]:
    completed = group.completed
    return {
        "task": group.task,
        "variant": group.variant,
        "prompt_sha256": group.sha256,
        "runs": group.runs,
        "statuses": {status: group.statuses.get(status, 0) for status in STATUSES},
        "errors": _counts(group.errors),
        "first_run": group.first[1],
        "last_run": group.last[1],
        "run_ids": list(group.run_ids),
        "completed": completed,
        "items": _items(group, completed),
        "rejected_by_reason": _counts(group.reasons),
        "fewer_than_min_items": group.fewer,
        "duration_s": _duration(group.durations),
        "tokens_in": _mean_median(group.tokens_in),
        "tokens_out": _mean_median(group.tokens_out),
        "searches_mean": _mean(group.searches),
        "turns_mean": _mean(group.turns),
        "accepted_titles": _titles(group.titles),
    }


def _items(group: _Group, completed: int) -> dict[str, Any]:
    if not completed:
        return {"proposed": None, "accepted": None, "rejected": None, "accepted_per_run": None}
    return {"proposed": group.proposed, "accepted": group.accepted, "rejected": group.rejected,
            "accepted_per_run": round(group.accepted / completed, 1)}


def _duration(values: list[int]) -> dict[str, Any]:
    if not values:
        return {"mean": None, "median": None, "max": None}
    return {"mean": round(sum(values) / len(values), 1), "median": _round(statistics.median(values)),
            "max": max(values)}


def _mean_median(values: list[int]) -> dict[str, Any]:
    if not values:
        return {"mean": None, "median": None}
    return {"mean": round(sum(values) / len(values), 1), "median": _round(statistics.median(values))}


def _mean(values: list[int]) -> float | None:
    return round(sum(values) / len(values), 1) if values else None


def _round(value: float) -> int | float:
    """One decimal, and a whole number as an int: 276, not 276.0."""
    rounded = round(float(value), 1)
    return int(rounded) if rounded.is_integer() else rounded


def _counts(counter: Counter[str]) -> dict[str, int]:
    """By count descending, then by name ascending."""
    return {name: count for name, count in sorted(counter.items(), key=lambda item: (-item[1], item[0]))}


def _titles(titles: Mapping[str, tuple[str, int]]) -> list[dict[str, Any]]:
    ordered = sorted(titles.values(), key=lambda entry: (-entry[1], entry[0].casefold()))
    return [{"title": title, "runs": count} for title, count in ordered[:MAX_TITLES]]


# --- field types -------------------------------------------------------------------------------------


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _number(value: Any) -> int | None:
    """An int that is not a bool; anything else counts as missing."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _dict(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []
