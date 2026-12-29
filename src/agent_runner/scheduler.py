"""Which tasks are due: the logic behind `tick` and `status`.

Only the latest slot of a schedule counts; missed slots do not pile up. A slot is done when a scheduled run
(`schedule` or `catch_up`) for it succeeded or was partial, or when MAX_SLOT_ATTEMPTS scheduled runs for it
failed: a broken model server must not burn a run every 15 minutes until the next slot. Manual runs never
count, so a dry run does not consume the day's slot. A run more than CATCH_UP_AFTER after its slot is a
`catch_up` (the PC was off), otherwise `schedule`. A due task whose search service or model server does not
answer yet is skipped as NOT_READY by `tick` (readiness.py): no run, so the slot stays due.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .domain import RunReason, RunStatus, Task
from .schedule import last_slot, next_slot, parse_cron

MAX_SLOT_ATTEMPTS = 2
CATCH_UP_AFTER = timedelta(minutes=30)
NOT_READY = "not_ready"
SCHEDULED = frozenset({RunReason.SCHEDULE.value, RunReason.CATCH_UP.value})
DONE = frozenset({RunStatus.SUCCEEDED.value, RunStatus.PARTIAL.value})
ACTIVE = frozenset({RunStatus.QUEUED.value, RunStatus.RUNNING.value})


@dataclass(frozen=True, slots=True)
class SlotState:
    task: Task
    slot: datetime | None
    next_slot: datetime | None
    due: bool
    skip: str | None = None          # disabled, not_due, already_running, already_done
    reason: RunReason | None = None  # schedule or catch_up when due


def slot_state(task: Task, records: Sequence[Mapping[str, Any]], now: datetime) -> SlotState:
    """`records` are this task's journals, newest first."""
    spec = parse_cron(task.schedule)
    tz = ZoneInfo(task.timezone)
    slot = last_slot(spec, now, tz)
    upcoming = next_slot(spec, now, tz)
    if not task.enabled:
        return SlotState(task, slot, upcoming, due=False, skip="disabled")
    if slot is None:
        return SlotState(task, slot, upcoming, due=False, skip="not_due")
    attempts = [record for record in records if record.get("reason") in SCHEDULED and _same(record.get("slot"), slot)]
    if any(record.get("status") in ACTIVE for record in attempts):
        return SlotState(task, slot, upcoming, due=False, skip="already_running")
    if any(record.get("status") in DONE for record in attempts) or len(attempts) >= MAX_SLOT_ATTEMPTS:
        return SlotState(task, slot, upcoming, due=False, skip="already_done")
    reason = RunReason.CATCH_UP if now - slot > CATCH_UP_AFTER else RunReason.SCHEDULE
    return SlotState(task, slot, upcoming, due=True, reason=reason)


def task_status(task: Task, records: Sequence[Mapping[str, Any]], now: datetime) -> dict[str, Any]:
    """One entry of `GET /tasks` (docs/runner-api-contract.md)."""
    state = slot_state(task, records, now)
    last = records[0] if records else None
    return {
        "id": task.id,
        "title": task.title,
        "enabled": task.enabled,
        "schedule": task.schedule,
        "timezone": task.timezone,
        "model": task.model,
        "next_slot": _iso(state.next_slot),
        "missed_slot": _iso(state.slot) if state.due else None,
        "last_run": None if last is None else {
            "id": last.get("run_id"), "status": last.get("status"), "finished_at": last.get("finished_at"),
        },
    }


def _same(value: Any, slot: datetime) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed == slot


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat(timespec="seconds")
