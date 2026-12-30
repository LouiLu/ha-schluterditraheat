"""Weekly heating schedules: parsing the cloud's response and working out what's next.

Read-only: nothing here, or anywhere else in the integration, writes a schedule.

``GET /device/{id}/schedule?day=monday`` is known to return 8 periods of
``{time, value, type}``, but not how ``time`` is encoded, what ``type`` means,
how unused periods look, or whether the list is wrapped in an object. The parser
accepts the plausible forms and rejects anything ambiguous, because a wrong time
or temperature is worse than none. Diagnostics carry the raw response, so the
parser can be corrected once a real one is seen.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

from .const import SCHEDULE_MAX_TEMP_C, SCHEDULE_MIN_TEMP_C, WEEKDAYS

_CLOCK = re.compile(r"(\d{1,2}):(\d{2})(?::\d{2}(?:\.\d+)?)?\s*([ap]m)?", re.IGNORECASE)

_MINUTES_PER_DAY = 24 * 60
_SECONDS_PER_DAY = 24 * 60 * 60
_HHMM_MAX = 2359


@dataclass(frozen=True, slots=True)
class SchedulePeriod:
    """A setpoint (Celsius) that applies from ``start`` until the next period."""

    start: time
    temperature: float


@dataclass(frozen=True, slots=True)
class WeekSchedule:
    """A thermostat's periods for each weekday, plus what the parser left out."""

    days: dict[str, tuple[SchedulePeriod, ...]]
    # Entries whose time or value is null, or whose value is zero or less
    unused: int = 0
    # Entries that repeat the start time of an earlier one on the same day
    duplicates: int = 0
    # Entries in a form the parser doesn't know
    unrecognized: int = 0
    # Days with nothing usable whose response wasn't simply empty
    unreadable_days: tuple[str, ...] = ()

    @property
    def is_readable(self) -> bool:
        """False when a day is missing, which would make the next change wrong."""
        return not self.unreadable_days


@dataclass(frozen=True, slots=True)
class ScheduledSetpoint:
    """One dated occurrence of a period; both ends are in local time."""

    start: datetime
    end: datetime
    temperature: float


def parse_week(raw: Mapping[str, Any]) -> WeekSchedule:
    """Parse the responses for all seven days, keyed by full lowercase day name."""
    entries_by_day = {day: _find_entries(raw.get(day), day) for day in WEEKDAYS}
    # Decided over the whole week: one day rarely has enough values to tell
    seconds_per_unit = _numeric_time_unit(
        number
        for entries in entries_by_day.values()
        for entry in entries or []
        if isinstance(entry, dict) and (number := _whole_number(entry.get("time"))) is not None
    )

    days: dict[str, tuple[SchedulePeriod, ...]] = {}
    unreadable: list[str] = []
    unused = duplicates = unrecognized = 0
    for day, entries in entries_by_day.items():
        periods: dict[time, SchedulePeriod] = {}
        day_unrecognized = 0
        for entry in entries or []:
            if _is_unused(entry):
                unused += 1
            elif (period := _parse_entry(entry, seconds_per_unit)) is None:
                day_unrecognized += 1
            elif period.start in periods:
                duplicates += 1
            else:
                periods[period.start] = period
        if entries is None or (day_unrecognized and not periods):
            unreadable.append(day)
        unrecognized += day_unrecognized
        days[day] = tuple(periods[start] for start in sorted(periods))

    return WeekSchedule(days, unused, duplicates, unrecognized, tuple(unreadable))


def _find_entries(payload: Any, day: str) -> list[Any] | None:
    """The list of periods in a day's response, or None when there isn't one.

    Accepts a bare list, a single period, a list or map of periods under any
    key, and a map of days.
    """
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return None
    if day in payload:
        return _find_entries(payload[day], day)
    if "time" in payload:
        return [payload]
    periods = [value for value in payload.values() if isinstance(value, dict) and "time" in value]
    if periods:
        return periods
    found = [
        entries for value in payload.values() if (entries := _find_entries(value, day)) is not None
    ]
    return next((entries for entries in found if entries), found[0] if found else None)


def _is_unused(entry: Any) -> bool:
    """True for a period slot that is present but not in use."""
    if not isinstance(entry, dict) or "time" not in entry or "value" not in entry:
        return False
    if entry["time"] is None or entry["value"] is None:
        return True
    value = _number(entry["value"])
    return value is not None and value <= 0


def _parse_entry(entry: Any, seconds_per_unit: int | None) -> SchedulePeriod | None:
    """One period, or None when its time or temperature can't be trusted."""
    if not isinstance(entry, dict):
        return None
    start = _parse_time(entry.get("time"), seconds_per_unit)
    temperature = _number(entry.get("value"))
    if start is None or temperature is None:
        return None
    if not SCHEDULE_MIN_TEMP_C <= temperature <= SCHEDULE_MAX_TEMP_C:
        return None
    return SchedulePeriod(start, temperature)


def _number(value: Any) -> float | None:
    """A number, tolerating the API's ``{"value": n}`` wrapper and numeric strings."""
    if isinstance(value, dict):
        value = value.get("value")
    if isinstance(value, str) and re.fullmatch(r"-?\d+(\.\d+)?", value.strip()):
        return float(value)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _whole_number(value: Any) -> int | None:
    """A numeric time as an int. Digit-only strings are too ambiguous ("0630")."""
    if isinstance(value, bool) or not isinstance(value, int | float) or value != value // 1:
        return None
    return int(value)


def _numeric_time_unit(times: Iterable[int]) -> int | None:
    """Seconds per unit of the week's numeric times: 60, 1, or None if unclear.

    Values within a day's minutes are minutes. Larger ones mean seconds if they
    all fall on whole minutes, or else are fillers for unused periods. Values
    that would also fit an HHMM clock (1730) are not guessed at.
    """
    values = list(times)
    over = [value for value in values if value > _MINUTES_PER_DAY]
    if not over:
        return 60
    in_seconds = max(over) < _SECONDS_PER_DAY and all(value % 60 == 0 for value in values)
    if in_seconds and max(over) > _HHMM_MAX:
        return 1
    return None if min(over) <= _HHMM_MAX else 60


def _parse_time(value: Any, seconds_per_unit: int | None) -> time | None:
    """A period's start as local wall-clock time, or None when not understood."""
    if isinstance(value, str):
        if (match := _CLOCK.fullmatch(value.strip())) is None:
            return None
        hour, minute, meridiem = int(match[1]), int(match[2]), (match[3] or "").lower()
        if meridiem:
            if not 1 <= hour <= 12:
                return None
            hour = hour % 12 + (12 if meridiem == "pm" else 0)
        return time(hour, minute) if hour < 24 and minute < 60 else None

    number = _whole_number(value)
    if number is None or seconds_per_unit is None:
        return None
    seconds = number * seconds_per_unit
    if not 0 <= seconds < _SECONDS_PER_DAY:
        return None
    return time(seconds // 3600, seconds % 3600 // 60)


def scheduled_setpoints(
    week: WeekSchedule, start: datetime, end: datetime
) -> list[ScheduledSetpoint]:
    """Dated setpoints in effect at any point between ``start`` and ``end``.

    Each lasts until the next one, across midnight and the end of the week. The
    search starts a week early and ends a week late, so the first and last are
    complete even for a schedule with a single period.
    """
    if not week.is_readable:
        return []
    first_day = dt_util.as_local(start).date() - timedelta(days=7)
    last_day = dt_util.as_local(end).date() + timedelta(days=7)

    # Compared in UTC: datetimes sharing a time zone compare by wall clock, which
    # is wrong across a DST change. Walking backwards drops a period that the
    # spring change pushes past its successor (02:30 becomes 03:30, after 03:00).
    result: list[ScheduledSetpoint] = []
    following: datetime | None = None
    for begins, temperature in reversed(list(_occurrences(week, first_day, last_day))):
        if following is not None:
            if begins >= following:
                continue
            if begins < end and following > start:
                result.append(
                    ScheduledSetpoint(
                        dt_util.as_local(begins), dt_util.as_local(following), temperature
                    )
                )
        following = begins
    result.reverse()
    return result


def _occurrences(
    week: WeekSchedule, first_day: date, last_day: date
) -> Iterable[tuple[datetime, float]]:
    """Every period's start (UTC) and temperature from first_day to last_day."""
    zone = dt_util.get_default_time_zone()
    for offset in range((last_day - first_day).days + 1):
        day = first_day + timedelta(days=offset)
        for period in week.days[WEEKDAYS[day.weekday()]]:
            yield (
                dt_util.as_utc(datetime.combine(day, period.start, tzinfo=zone)),
                period.temperature,
            )


def next_change(week: WeekSchedule, now: datetime) -> ScheduledSetpoint | None:
    """The next setpoint that differs from the one the schedule has now.

    None when there is no schedule, or it holds one temperature all week.
    """
    setpoints = scheduled_setpoints(week, now, now + timedelta(days=8))
    return next((s for s in setpoints[1:] if s.temperature != setpoints[0].temperature), None)
