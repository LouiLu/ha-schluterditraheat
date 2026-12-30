"""Tests for parsing weekly schedules and working out dated setpoints."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, time
from typing import Any

import pytest
from homeassistant.util import dt as dt_util

from custom_components.schluterditraheat.const import WEEKDAYS
from custom_components.schluterditraheat.schedule import (
    SchedulePeriod,
    WeekSchedule,
    next_change,
    parse_week,
    scheduled_setpoints,
)


@pytest.fixture(autouse=True)
def restore_time_zone() -> Iterator[None]:
    """Put back the default time zone tests change."""
    zone = dt_util.get_default_time_zone()
    yield
    dt_util.set_default_time_zone(zone)


def _use_zone(name: str) -> None:
    zone = dt_util.get_time_zone(name)
    assert zone is not None
    dt_util.set_default_time_zone(zone)


def _week(payload: Any, **days: Any) -> dict[str, Any]:
    """The same response for every day, except the days given."""
    return {day: days.get(day, payload) for day in WEEKDAYS}


def _period(time_value: Any, value: Any = 21.0) -> dict[str, Any]:
    return {"time": time_value, "value": value, "type": "x"}


def _schedule(**days: list[tuple[str, float]]) -> WeekSchedule:
    """A schedule with only the days given."""
    return parse_week({day: [_period(t, v) for t, v in days.get(day, [])] for day in WEEKDAYS})


class TestParseTime:
    """Formats the undocumented ``time`` field might use."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("06:30", time(6, 30)),
            ("6:30", time(6, 30)),
            ("06:30:00", time(6, 30)),
            ("06:30:00.000", time(6, 30)),
            ("6:30 PM", time(18, 30)),
            ("12:15am", time(0, 15)),
            ("12:15 pm", time(12, 15)),
            (390, time(6, 30)),
            (390.0, time(6, 30)),
            (0, time(0, 0)),
            (1439, time(23, 59)),
        ],
    )
    def test_understood(self, value: Any, expected: time) -> None:
        """Test clock strings and minutes since midnight."""
        week = parse_week(_week([_period(value)]))

        assert week.is_readable
        assert week.days["monday"] == (SchedulePeriod(expected, 21.0),)

    def test_seconds_since_midnight(self) -> None:
        """Test values too large for minutes are read as seconds, all week."""
        week = parse_week(_week([_period(0, 18), _period(23400, 24), _period(79200, 18)]))

        assert [p.start for p in week.days["friday"]] == [time(0), time(6, 30), time(22)]

    @pytest.mark.parametrize(
        "value",
        [
            "24:00",
            "06:60",
            "13:00 pm",
            "0630",
            "630",
            "soon",
            "",
            True,
            -1,
            1440,
            65535,
            6.5,
            [],
            {},
        ],
    )
    def test_not_guessed(self, value: Any) -> None:
        """Test a time that isn't understood is left out, not guessed."""
        week = parse_week(_week([_period(value)]))

        assert week.days["monday"] == ()
        assert week.unrecognized == 7
        assert week.unreadable_days == WEEKDAYS

    def test_hhmm_numbers_are_not_read_as_minutes(self) -> None:
        """Test 600 isn't shown as 10:00 when 1730 shows the week isn't in minutes."""
        week = parse_week(_week([_period(600), _period(1730)]))

        assert not week.is_readable
        assert week.days["monday"] == ()

    def test_filler_beside_minutes(self) -> None:
        """Test an out-of-range filler time doesn't spoil the real periods."""
        week = parse_week(_week([_period(390), _period(65535)]))

        assert week.is_readable
        assert week.days["monday"] == (SchedulePeriod(time(6, 30), 21.0),)
        assert week.unrecognized == 7


class TestParseTemperature:
    """The ``value`` field."""

    @pytest.mark.parametrize("value", [21.5, "21.5", {"value": 21.5}])
    def test_understood(self, value: Any) -> None:
        """Test plain, string and wrapped numbers."""
        week = parse_week(_week([_period("06:30", value)]))

        assert week.days["monday"][0].temperature == 21.5

    @pytest.mark.parametrize("value", [2150, 72, 3, "warm", True, [21]])
    def test_implausible(self, value: Any) -> None:
        """Test values that can't be a Celsius setpoint are not shown as one."""
        week = parse_week(_week([_period("06:30", value)]))

        assert not week.is_readable
        assert week.unrecognized == 7


class TestParseDay:
    """The structure around the periods."""

    PERIODS = [_period("06:30", 24), _period("22:00", 18)]

    @pytest.mark.parametrize(
        "payload",
        [
            PERIODS,
            {"schedule": PERIODS},
            {"monday": PERIODS},
            {"schedule": {"monday": PERIODS}},
            {"links": [], "data": {"periods": PERIODS}},
            {"period1": PERIODS[0], "period2": PERIODS[1]},
        ],
    )
    def test_wrappers(self, payload: Any) -> None:
        """Test a bare list and objects that might wrap it read the same."""
        week = parse_week({**_week([]), "monday": payload})

        assert week.is_readable
        assert week.days["monday"] == (
            SchedulePeriod(time(6, 30), 24.0),
            SchedulePeriod(time(22, 0), 18.0),
        )

    def test_single_period_object(self) -> None:
        """Test one period returned without a list around it."""
        assert parse_week(_week(_period("06:30"))).days["sunday"] == (
            SchedulePeriod(time(6, 30), 21.0),
        )

    def test_right_day_picked_when_all_are_returned(self) -> None:
        """Test an endpoint that ignores ``day`` and returns the week."""
        whole = {day: [_period(f"0{i}:00")] for i, day in enumerate(WEEKDAYS)}

        week = parse_week(_week(whole))

        assert [week.days[day][0].start.hour for day in WEEKDAYS] == list(range(7))

    def test_unused_duplicate_and_unsorted(self) -> None:
        """Test eight slots with fillers come out as the real periods in order."""
        week = parse_week(
            _week(
                [
                    _period("22:00", 18),
                    _period("06:30", 24),
                    _period("06:30", 19),
                    _period(None, None),
                    _period("00:00", None),
                    _period("00:00", 0),
                    _period(None, 21),
                    "junk",
                ]
            )
        )

        assert week.is_readable
        assert week.days["monday"] == (
            SchedulePeriod(time(6, 30), 24.0),
            SchedulePeriod(time(22, 0), 18.0),
        )
        assert (week.unused, week.duplicates, week.unrecognized) == (28, 7, 7)

    @pytest.mark.parametrize("payload", [None, "text", 5, {}, {"a": "b"}, [{"hour": 6}], [1, 2]])
    def test_unknown_structure_is_reported(self, payload: Any) -> None:
        """Test a day with nothing usable makes the week unreadable, not empty."""
        week = parse_week(_week(TestParseDay.PERIODS, tuesday=payload))

        assert week.unreadable_days == ("tuesday",)
        assert not week.is_readable

    def test_missing_day(self) -> None:
        """Test a day without a response isn't mistaken for an empty one."""
        assert parse_week({"monday": self.PERIODS}).unreadable_days == WEEKDAYS[1:]

    @pytest.mark.parametrize("payload", [[], {"schedule": []}, [_period(None, None)] * 8])
    def test_empty_day_is_valid(self, payload: Any) -> None:
        """Test a day without periods is understood as such."""
        week = parse_week(_week(TestParseDay.PERIODS, tuesday=payload))

        assert week.is_readable
        assert week.days["tuesday"] == ()


class TestSetpoints:
    """Dated occurrences, in the user's time zone."""

    def test_continuous_across_days(self) -> None:
        """Test each period lasts until the next, through midnight."""
        _use_zone("America/Dawson_Creek")
        week = _schedule(monday=[("06:30", 24), ("22:00", 18)], tuesday=[("07:00", 23)])
        monday = datetime(2026, 12, 28, tzinfo=dt_util.get_default_time_zone())

        setpoints = scheduled_setpoints(week, monday, monday.replace(day=29, hour=12))

        assert [(s.start.isoformat(), s.end.isoformat(), s.temperature) for s in setpoints] == [
            ("2026-12-22T07:00:00-07:00", "2026-12-28T06:30:00-07:00", 23.0),
            ("2026-12-28T06:30:00-07:00", "2026-12-28T22:00:00-07:00", 24.0),
            ("2026-12-28T22:00:00-07:00", "2026-12-29T07:00:00-07:00", 18.0),
            ("2026-12-29T07:00:00-07:00", "2027-01-04T06:30:00-07:00", 23.0),
        ]

    def test_next_change_uses_local_weekday(self) -> None:
        """Test Sunday evening in Dawson Creek is Sunday, though it's Monday in UTC."""
        _use_zone("America/Dawson_Creek")
        week = _schedule(sunday=[("22:00", 18)], monday=[("06:30", 24)])

        # Sunday 27 December, 21:00 local
        change = next_change(week, datetime(2026, 12, 28, 4, 0, tzinfo=UTC))

        assert change is not None
        assert change.start == datetime(2026, 12, 28, 5, 0, tzinfo=UTC)
        assert change.temperature == 18.0

    def test_week_wraparound(self) -> None:
        """Test the last period of the week leads to next week's first."""
        _use_zone("America/Dawson_Creek")
        week = _schedule(monday=[("06:30", 24)], wednesday=[("09:00", 18)])

        change = next_change(week, datetime(2026, 12, 31, 12, 0, tzinfo=UTC))

        assert change is not None
        assert change.start.isoformat() == "2027-01-04T06:30:00-07:00"

    def test_change_moves_on_when_it_takes_effect(self) -> None:
        """Test the change at exactly now is the current period, not the next."""
        _use_zone("UTC")
        week = _schedule(monday=[("06:00", 24), ("08:00", 18)])

        change = next_change(week, datetime(2026, 12, 28, 6, 0, tzinfo=UTC))

        assert change is not None
        assert change.start.hour == 8

    def test_periods_repeating_the_setpoint_are_not_changes(self) -> None:
        """Test a period with the temperature already in effect is passed over."""
        _use_zone("UTC")
        week = _schedule(
            monday=[("06:00", 24), ("22:00", 18)], tuesday=[("00:00", 18), ("07:00", 23)]
        )

        change = next_change(week, datetime(2026, 12, 28, 23, 0, tzinfo=UTC))

        assert change is not None
        assert (change.start.day, change.start.hour, change.temperature) == (29, 7, 23.0)

    def test_no_change(self) -> None:
        """Test empty, constant and unreadable schedules have no next change."""
        now = datetime(2026, 12, 28, tzinfo=UTC)

        assert next_change(_schedule(), now) is None
        assert next_change(_schedule(monday=[("06:00", 21)]), now) is None
        assert next_change(parse_week(_week("text")), now) is None

    def test_single_period_lasts_all_week(self) -> None:
        """Test a lone period fills any range with a week-long setpoint."""
        _use_zone("UTC")
        now = datetime(2026, 12, 28, 5, 0, tzinfo=UTC)

        setpoint = scheduled_setpoints(
            _schedule(monday=[("06:00", 21)]), now, now.replace(minute=1)
        )[0]

        assert (setpoint.end - setpoint.start).days == 7

    def test_dst_keeps_wall_clock_times(self) -> None:
        """Test 07:00 stays 07:00 local on both sides of a DST change."""
        _use_zone("America/New_York")
        week = _schedule(saturday=[("07:00", 24), ("22:00", 18)], sunday=[("07:00", 24)])

        change = next_change(week, datetime(2026, 3, 8, 4, 0, tzinfo=UTC))

        assert change is not None
        assert change.start.isoformat() == "2026-03-08T07:00:00-04:00"

    def test_dst_gap_keeps_order(self) -> None:
        """Test a period in the skipped hour gives way to the one after it."""
        _use_zone("America/New_York")
        week = _schedule(sunday=[("01:00", 18), ("02:15", 25), ("02:45", 26), ("03:00", 24)])
        start = datetime(2026, 3, 8, 5, 30, tzinfo=UTC)

        setpoints = scheduled_setpoints(week, start, start.replace(hour=12))

        assert [s.temperature for s in setpoints] == [24.0, 18.0, 24.0]
        assert all(s.start < s.end for s in setpoints)
        assert setpoints[2].start == datetime(2026, 3, 8, 7, 0, tzinfo=UTC)

    def test_dst_repeated_hour_happens_once(self) -> None:
        """Test a period in the repeated autumn hour starts the first time round."""
        _use_zone("America/New_York")
        week = _schedule(sunday=[("01:30", 24), ("05:00", 18)])
        start = datetime(2026, 11, 1, 5, 0, tzinfo=UTC)

        setpoints = scheduled_setpoints(week, start, start.replace(hour=12))

        assert [dt_util.as_utc(s.start) for s in setpoints[1:]] == [
            datetime(2026, 11, 1, 5, 30, tzinfo=UTC),
            datetime(2026, 11, 1, 10, 0, tzinfo=UTC),
        ]
