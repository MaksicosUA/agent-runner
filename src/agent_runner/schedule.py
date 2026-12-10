"""Cron schedule parsing and slot calculation.

Uses only the standard library. Raises ValueError for invalid cron expressions.
"""

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dataclasses import dataclass

MAX_SEARCH_DAYS = 1830  # 5 years: enough for "0 0 29 2 *"


@dataclass(frozen=True, slots=True)
class CronSpec:
    minutes: frozenset[int]
    hours: frozenset[int]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week: frozenset[int]
    dom_restricted: bool
    dow_restricted: bool


def _is_ascii_digit(s: str) -> bool:
    return s.isascii() and s.isdigit()


def _parse_field(field: str, min_val: int, max_val: int) -> frozenset[int]:
    values = set()
    for item in field.split(","):
        if not item:
            raise ValueError("empty item in field")
        if "/" in item:
            parts = item.split("/")
            if len(parts) != 2:
                raise ValueError("invalid step syntax in field")
            base, step_str = parts
            if not _is_ascii_digit(step_str) or int(step_str) < 1:
                raise ValueError("invalid step in field")
            step = int(step_str)
        else:
            base = item
            step = 1
        has_step = "/" in item

        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            range_parts = base.split("-")
            if len(range_parts) != 2:
                raise ValueError("invalid range in field")
            a_str, b_str = range_parts
            if not _is_ascii_digit(a_str) or not _is_ascii_digit(b_str):
                raise ValueError("non-digit in range")
            a, b = int(a_str), int(b_str)
            if a > b:
                raise ValueError("range start > end")
            if a < min_val or b > max_val:
                raise ValueError("value out of range")
            start, end = a, b
        else:
            if not _is_ascii_digit(base):
                raise ValueError("non-digit in field")
            val = int(base)
            if val < min_val or val > max_val:
                raise ValueError("value out of range")
            start = val
            end = max_val if has_step else val

        values.update(range(start, end + 1, step))
    return frozenset(values)


def parse_cron(expression: str) -> CronSpec:
    if not isinstance(expression, str):
        raise ValueError("expression must be a string")
    parts = expression.strip().split(" ")
    if len(parts) != 5:
        raise ValueError("cron expression must have exactly 5 fields")

    minutes = _parse_field(parts[0], 0, 59)
    hours = _parse_field(parts[1], 0, 23)
    dom = _parse_field(parts[2], 1, 31)
    months = _parse_field(parts[3], 1, 12)
    dow_raw = _parse_field(parts[4], 0, 7)
    days_of_week = frozenset(0 if d == 7 else d for d in dow_raw)

    dom_restricted = parts[2] != "*"
    dow_restricted = parts[4] != "*"

    return CronSpec(
        minutes=minutes,
        hours=hours,
        days_of_month=dom,
        months=months,
        days_of_week=days_of_week,
        dom_restricted=dom_restricted,
        dow_restricted=dow_restricted,
    )


def matches_day(spec: CronSpec, day: date) -> bool:
    if day.month not in spec.months:
        return False
    dom = day.day in spec.days_of_month
    dow = (day.isoweekday() % 7) in spec.days_of_week
    if spec.dom_restricted and spec.dow_restricted:
        return dom or dow
    return dom and dow


def _find_slot(spec: CronSpec, now: datetime, tz: ZoneInfo, backwards: bool) -> datetime | None:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")

    now_utc = now.astimezone(timezone.utc)
    local_now = now.astimezone(tz)
    current_date = local_now.date()
    step = -1 if backwards else 1

    hours = sorted(spec.hours, reverse=backwards)
    minutes = sorted(spec.minutes, reverse=backwards)

    for _ in range(MAX_SEARCH_DAYS):
        day = current_date
        if matches_day(spec, day):
            for h in hours:
                for m in minutes:
                    dt = datetime(day.year, day.month, day.day, h, m, tzinfo=tz)
                    # Check for nonexistent local time (spring-forward gap)
                    if dt.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None) != dt.replace(tzinfo=None):
                        continue
                    if backwards:
                        if dt.astimezone(timezone.utc) <= now_utc:
                            return dt
                    else:
                        if dt.astimezone(timezone.utc) > now_utc:
                            return dt
        current_date += step * timedelta(days=1)
    return None


def last_slot(spec: CronSpec, now: datetime, tz: ZoneInfo) -> datetime | None:
    return _find_slot(spec, now, tz, backwards=True)


def next_slot(spec: CronSpec, now: datetime, tz: ZoneInfo) -> datetime | None:
    return _find_slot(spec, now, tz, backwards=False)
