"""End-to-end tests of the read-only heating schedule against the fake cloud."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN
from homeassistant.components.button import SERVICE_PRESS
from homeassistant.components.calendar import DOMAIN as CALENDAR_DOMAIN
from homeassistant.components.calendar import CalendarEntityFeature
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.schluterditraheat.const import (
    API_BASE_URL,
    SCHEDULE_REFRESH_COOLDOWN,
    SCHEDULE_RETRY_INTERVAL,
    SCHEDULE_UPDATE_INTERVAL,
    WEEKDAYS,
)
from custom_components.schluterditraheat.diagnostics import async_get_config_entry_diagnostics

from .conftest import DEVICE_ID, MockSession, load_fixture

CLIMATE = "climate.foyer_floor_heat"
CALENDAR = "calendar.foyer_heating_schedule"
NEXT_CHANGE = "sensor.foyer_next_schedule_change"
NEXT_TEMPERATURE = "sensor.foyer_next_scheduled_temperature"
SCHEDULE_URL = re.compile(rf"{re.escape(API_BASE_URL)}/device/{DEVICE_ID}/schedule\?day=\w+$")


def _schedule_requests(mock_cloud: MockSession) -> list[tuple[str, str]]:
    """(method, day) of every request to the schedule endpoint, in order of first use."""
    return [
        (method, url.query.get("day", ""))
        for (method, url), calls in mock_cloud.requests.items()
        if "/schedule" in url.path
        for _ in calls
    ]


def _logins(mock_cloud: MockSession) -> int:
    return sum(len(c) for (_, url), c in mock_cloud.requests.items() if url.path == "/api/login")


@pytest.fixture
async def dawson_creek(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Wednesday 30 December 2026, 12:00 in a UTC-7 zone without DST."""
    await hass.config.async_set_time_zone("America/Dawson_Creek")
    freezer.move_to("2026-12-30T19:00:00+00:00")


@pytest.fixture
def schedule_cloud(mock_cloud: MockSession, dawson_creek: None) -> MockSession:
    """The fake cloud, also serving the same schedule for every weekday."""
    mock_cloud.get(SCHEDULE_URL, payload=load_fixture("schedule_day.json"), repeat=True)
    return mock_cloud


@pytest.fixture
def advance(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> Callable[[timedelta], Any]:
    """Move time forward and let everything that was due run."""

    async def _advance(delta: timedelta) -> None:
        freezer.tick(delta)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    return _advance


class TestEntities:
    """The schedule as Home Assistant shows it."""

    async def test_states(
        self, hass: HomeAssistant, schedule_cloud: MockSession, init_integration: MockConfigEntry
    ) -> None:
        """Test the next change, its temperature and the current calendar event."""
        assert hass.states.get(NEXT_CHANGE).state == "2026-12-31T00:00:00+00:00"  # 17:00 local
        assert float(hass.states.get(NEXT_TEMPERATURE).state) == 23
        calendar = hass.states.get(CALENDAR)
        assert calendar.state == "on"
        assert calendar.attributes["message"] == "19.5 °C"
        assert calendar.attributes["start_time"] == "2026-12-30 08:30:00"
        assert calendar.attributes["end_time"] == "2026-12-30 17:00:00"

    async def test_week_attribute(
        self, hass: HomeAssistant, schedule_cloud: MockSession, init_integration: MockConfigEntry
    ) -> None:
        """Test the whole week is available to dashboards and kept out of the recorder."""
        state = hass.states.get(NEXT_CHANGE)
        assert list(state.attributes["schedule"]) == list(WEEKDAYS)
        assert state.attributes["schedule"]["sunday"] == [
            {"time": "06:30", "temperature": 24},
            {"time": "08:30", "temperature": 19.5},
            {"time": "17:00", "temperature": 23},
            {"time": "22:00", "temperature": 18},
        ]
        assert state.attributes["schedule_updated"] == "2026-12-30T19:00:00+00:00"
        assert {"schedule", "schedule_updated"} <= state.state_info["unrecorded_attributes"]

    async def test_moves_on_at_each_change(
        self,
        hass: HomeAssistant,
        schedule_cloud: MockSession,
        init_integration: MockConfigEntry,
        advance: Callable[[timedelta], Any],
    ) -> None:
        """Test the entities follow the schedule without waiting for a poll."""
        await init_integration.runtime_data.async_shutdown()  # no polls to help

        await advance(timedelta(hours=5))  # 17:00

        assert hass.states.get(NEXT_CHANGE).state == "2026-12-31T05:00:00+00:00"
        assert float(hass.states.get(NEXT_TEMPERATURE).state) == 18
        assert hass.states.get(CALENDAR).attributes["message"] == "23 °C"

        await advance(timedelta(hours=5))  # 22:00

        assert hass.states.get(NEXT_CHANGE).state == "2026-12-31T13:30:00+00:00"
        assert hass.states.get(CALENDAR).attributes["message"] == "18 °C"

    async def test_calendar_range(
        self, hass: HomeAssistant, schedule_cloud: MockSession, init_integration: MockConfigEntry
    ) -> None:
        """Test a day's events, including the period running in from the evening before."""
        response = await hass.services.async_call(
            CALENDAR_DOMAIN,
            "get_events",
            {
                ATTR_ENTITY_ID: CALENDAR,
                "start_date_time": "2027-01-01T00:00:00-07:00",
                "end_date_time": "2027-01-02T00:00:00-07:00",
            },
            blocking=True,
            return_response=True,
        )

        events = response[CALENDAR]["events"]
        assert [(e["start"], e["summary"]) for e in events] == [
            ("2026-12-31T22:00:00-07:00", "18 °C"),
            ("2027-01-01T06:30:00-07:00", "24 °C"),
            ("2027-01-01T08:30:00-07:00", "19.5 °C"),
            ("2027-01-01T17:00:00-07:00", "23 °C"),
            ("2027-01-01T22:00:00-07:00", "18 °C"),
        ]

    async def test_fahrenheit(
        self, hass: HomeAssistant, schedule_cloud: MockSession, init_integration: MockConfigEntry
    ) -> None:
        """Test temperatures in text and attributes follow Home Assistant's unit."""
        hass.config.units = US_CUSTOMARY_SYSTEM
        init_integration.runtime_data.async_update_listeners()

        schedule = hass.states.get(NEXT_CHANGE).attributes["schedule"]
        assert schedule["monday"][0]["temperature"] == 75.2
        assert hass.states.get(CALENDAR).attributes["message"] == "67.1 °F"

    async def test_calendar_is_read_only(
        self, hass: HomeAssistant, schedule_cloud: MockSession, init_integration: MockConfigEntry
    ) -> None:
        """Test the calendar can't be edited from Home Assistant."""
        features = hass.states.get(CALENDAR).attributes.get("supported_features", 0)
        assert CalendarEntityFeature(features) == CalendarEntityFeature(0)


class TestFetching:
    """When schedules are read, and what that costs."""

    async def test_read_once_per_day_and_never_written(
        self,
        hass: HomeAssistant,
        schedule_cloud: MockSession,
        init_integration: MockConfigEntry,
        advance: Callable[[timedelta], Any],
    ) -> None:
        """Test seven GETs at setup, none with the polls, and seven more six hours on."""
        week = [("GET", day) for day in WEEKDAYS]
        assert _schedule_requests(schedule_cloud) == week

        await advance(timedelta(minutes=10))
        assert _schedule_requests(schedule_cloud) == week

        await advance(SCHEDULE_UPDATE_INTERVAL)
        assert sorted(_schedule_requests(schedule_cloud)) == sorted(week * 2)
        assert _logins(schedule_cloud) == 1

    async def test_refresh_button_is_coalesced(
        self,
        hass: HomeAssistant,
        schedule_cloud: MockSession,
        init_integration: MockConfigEntry,
        advance: Callable[[timedelta], Any],
    ) -> None:
        """Test repeated presses re-read the schedules once now and once later."""

        async def press() -> None:
            await hass.services.async_call(
                BUTTON_DOMAIN,
                SERVICE_PRESS,
                {ATTR_ENTITY_ID: "button.foyer_refresh"},
                blocking=True,
            )
            await hass.async_block_till_done(wait_background_tasks=True)

        for _ in range(4):
            await press()
        assert len(_schedule_requests(schedule_cloud)) == 14

        await advance(timedelta(seconds=SCHEDULE_REFRESH_COOLDOWN + 1))
        assert len(_schedule_requests(schedule_cloud)) == 21

    async def test_new_schedule_replaces_the_old_one(
        self,
        hass: HomeAssistant,
        schedule_cloud: MockSession,
        init_integration: MockConfigEntry,
    ) -> None:
        """Test an edit in the app reaches the entities and re-arms the next change."""
        for day in WEEKDAYS:
            schedule_cloud.fail_next(
                "GET",
                f"{API_BASE_URL}/device/{DEVICE_ID}/schedule?day={day}",
                payload=[{"time": "13:00", "value": 25}, {"time": "23:00", "value": 17}],
            )

        await init_integration.runtime_data.schedules.async_refresh()

        assert hass.states.get(NEXT_CHANGE).state == "2026-12-30T20:00:00+00:00"
        assert float(hass.states.get(NEXT_TEMPERATURE).state) == 25


class TestFailures:
    """A schedule problem stays with the schedule."""

    @pytest.fixture
    def broken_at_startup(self, mock_cloud: MockSession, dawson_creek: None) -> None:
        """Schedules fail during setup only."""
        mock_cloud.get(SCHEDULE_URL, status=500, body="boom")
        mock_cloud.get(SCHEDULE_URL, payload=load_fixture("schedule_day.json"), repeat=True)

    async def test_setup_survives_and_retries(
        self,
        hass: HomeAssistant,
        mock_cloud: MockSession,
        broken_at_startup: None,
        init_integration: MockConfigEntry,
        advance: Callable[[timedelta], Any],
    ) -> None:
        """Test setup completes without schedules and picks them up at the retry."""
        assert hass.states.get(CLIMATE).state == "off"
        for entity_id in (NEXT_CHANGE, NEXT_TEMPERATURE):
            assert hass.states.get(entity_id).state == "unknown"
        assert hass.states.get(CALENDAR).state == "off"
        assert len(_schedule_requests(mock_cloud)) == 1  # the first failure stops the rest

        await advance(SCHEDULE_RETRY_INTERVAL + timedelta(seconds=1))

        assert float(hass.states.get(NEXT_TEMPERATURE).state) == 23

    @pytest.mark.parametrize(
        ("response", "logins"),
        [
            ({"status": 500, "body": "boom"}, 1),
            ({"payload": {"error": {"code": "SVCINVREQ"}}}, 1),
            ({"status": 401}, 1),
            ({"status": 403}, 1),
            ({"payload": {"error": {"code": "USRSESSEXP"}}}, 1),
            ({"payload": {"error": {"code": "ACCSESSEXC"}}}, 1),
            ({"body": "<html>not json</html>"}, 1),
            ({"exception": TimeoutError()}, 1),
        ],
    )
    async def test_failure_keeps_everything_else(
        self,
        hass: HomeAssistant,
        schedule_cloud: MockSession,
        init_integration: MockConfigEntry,
        response: dict[str, Any],
        logins: int,
    ) -> None:
        """Test a failed read keeps the last schedule, never logs in or asks for a password."""
        coordinator = init_integration.runtime_data
        before = {s.entity_id: s.state for s in hass.states.async_all()}
        schedule_cloud.fail_next("GET", SCHEDULE_URL, **response)

        await coordinator.schedules.async_refresh()
        await hass.async_block_till_done()

        assert not coordinator.schedules.last_update_success
        assert {s.entity_id: s.state for s in hass.states.async_all()} == before
        assert coordinator.last_update_success
        assert coordinator.update_interval == timedelta(seconds=300)
        assert _logins(schedule_cloud) == logins
        assert not [
            flow
            for flow in hass.config_entries.flow.async_progress()
            if flow["context"]["source"] == SOURCE_REAUTH
        ]

    async def test_rate_limit_backs_off_the_poll_too(
        self,
        hass: HomeAssistant,
        schedule_cloud: MockSession,
        init_integration: MockConfigEntry,
    ) -> None:
        """Test a 429 stops the read, backs off polling, and holds off further reads."""
        coordinator = init_integration.runtime_data
        schedule_cloud.fail_next("GET", SCHEDULE_URL, status=429)

        await coordinator.schedules.async_refresh()

        assert coordinator._backoff_interval is not None
        assert coordinator.update_interval == coordinator._backoff_interval
        assert len(_schedule_requests(schedule_cloud)) == 8

        await coordinator.schedules.async_refresh()
        assert len(_schedule_requests(schedule_cloud)) == 8
        assert coordinator.schedules.stats.last_skipped_reason is not None

    async def test_daily_cap_pauses_the_poll_too(
        self,
        hass: HomeAssistant,
        schedule_cloud: MockSession,
        init_integration: MockConfigEntry,
        advance: Callable[[timedelta], Any],
    ) -> None:
        """Test ACCDAYREQMAX pauses the whole integration, and reading resumes after it."""
        coordinator = init_integration.runtime_data
        schedule_cloud.fail_next("GET", SCHEDULE_URL, payload={"error": {"code": "ACCDAYREQMAX"}})

        await coordinator.schedules.async_refresh()

        assert coordinator.daily_limit_reached
        assert coordinator.requests_paused
        assert hass.states.get(NEXT_TEMPERATURE).state != "unknown"

        await coordinator.async_refresh()  # a successful poll ends the pause
        await advance(SCHEDULE_RETRY_INTERVAL + timedelta(seconds=1))
        assert coordinator.schedules.last_update_success

    async def test_one_bad_device_does_not_stop_another(
        self, hass: HomeAssistant, schedule_cloud: MockSession, init_integration: MockConfigEntry
    ) -> None:
        """Test a thermostat whose schedule is refused doesn't cost the others theirs."""
        coordinator = init_integration.runtime_data
        coordinator.data = {1: {"identifier": "other"}, **coordinator.data}
        coordinator.schedules.data = {}
        schedule_cloud.get(re.compile(r".*/device/1/schedule.*"), status=404, repeat=True)

        await coordinator.schedules.async_refresh()

        assert list(coordinator.schedules.data) == [DEVICE_ID]
        assert not coordinator.schedules.last_update_success


class TestUnknownFormat:
    """A response the parser doesn't understand."""

    @pytest.fixture
    def strange_cloud(self, mock_cloud: MockSession, dawson_creek: None) -> MockSession:
        """Schedules in an unexpected format, with something private inside."""
        mock_cloud.get(
            SCHEDULE_URL,
            payload={
                "locationName": "12 Elm Street",
                "account": 987654,
                "enabled": True,
                "periods": [{"time": "P0630", "value": 2400, "type": 3, "note": "Lucy"}],
            },
            repeat=True,
        )
        return mock_cloud

    async def test_hidden_and_reported(
        self,
        hass: HomeAssistant,
        strange_cloud: MockSession,
        init_integration: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Test it shows as unknown, warns once, and diagnostics hold what's needed."""
        await init_integration.runtime_data.schedules.async_refresh()

        assert hass.states.get(NEXT_CHANGE).state == "unknown"
        assert "schedule" not in hass.states.get(NEXT_CHANGE).attributes
        assert hass.states.get(CALENDAR).state == "off"
        records = [*caplog.get_records("setup"), *caplog.get_records("call")]
        assert sum("doesn't understand" in record.getMessage() for record in records) == 1

        diag = await async_get_config_entry_diagnostics(hass, init_integration)
        device = diag["schedules"]["devices"][str(DEVICE_ID)]
        assert not device["readable"]
        assert device["unrecognized_periods"] == 7
        assert device["raw"]["monday"] == {
            "locationName": "**REDACTED** (str)",
            "account": "**REDACTED** (int)",
            "enabled": True,
            "periods": [{"time": "P0630", "value": 2400, "type": 3, "note": "**REDACTED** (str)"}],
        }
        assert diag["analysis"]["health"] == "degraded"
        assert any("wasn't understood" in issue for issue in diag["analysis"]["issues"])
        dumped = json.dumps(diag)
        for secret in ("12 Elm Street", "987654", "Lucy", "hunter2", "a1b2c3d4e5f60718"):
            assert secret not in dumped


async def test_diagnostics(
    hass: HomeAssistant, schedule_cloud: MockSession, init_integration: MockConfigEntry
) -> None:
    """Test diagnostics show the parsed week beside the raw response."""
    diag = await async_get_config_entry_diagnostics(hass, init_integration)

    schedules = diag["schedules"]
    assert schedules["runs"] == 1
    assert schedules["last_update_success"]
    device = schedules["devices"][str(DEVICE_ID)]
    assert device["readable"]
    assert device["unused_periods"] == 28
    assert device["parsed"]["monday"] == [
        "06:30 24 °C",
        "08:30 19.5 °C",
        "17:00 23 °C",
        "22:00 18 °C",
    ]
    assert device["raw"]["monday"] == load_fixture("schedule_day.json")
    assert diag["analysis"]["health"] == "healthy"


@pytest.mark.parametrize(
    ("response", "error"),
    [
        ({"status": 500, "body": "boom"}, "SchluterApiError"),
        ({"body": "<html>not json</html>"}, "JSONDecodeError"),
    ],
)
async def test_failed_read_is_in_the_analysis(
    hass: HomeAssistant,
    schedule_cloud: MockSession,
    init_integration: MockConfigEntry,
    response: dict[str, Any],
    error: str,
) -> None:
    """Test diagnostics mention a schedule that couldn't be read."""
    schedule_cloud.fail_next("GET", SCHEDULE_URL, **response)
    await init_integration.runtime_data.schedules.async_refresh()

    analysis = (await async_get_config_entry_diagnostics(hass, init_integration))["analysis"]

    assert any(f"schedule read failed ({error})" in issue for issue in analysis["issues"])


async def test_unload_stops_reading(
    hass: HomeAssistant,
    schedule_cloud: MockSession,
    init_integration: MockConfigEntry,
    advance: Callable[[timedelta], Any],
) -> None:
    """Test nothing is read, and no timer fires, once the entry is unloaded."""
    assert await hass.config_entries.async_unload(init_integration.entry_id)
    before = len(_schedule_requests(schedule_cloud))

    await advance(SCHEDULE_UPDATE_INTERVAL * 2)

    assert len(_schedule_requests(schedule_cloud)) == before
