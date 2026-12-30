"""Fetches weekly heating schedules on their own slow timer.

Separate from the thermostat poll so that nothing that goes wrong with a
schedule can affect the thermostat entities, and so that seven requests per
thermostat aren't spent on data that rarely changes.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)
from homeassistant.util import dt as dt_util

from .api import (
    SchluterApiError,
    SchluterAuthenticationError,
    SchluterConnectionError,
    SchluterDailyLimitError,
    SchluterRateLimitError,
)
from .const import (
    DOMAIN,
    SCHEDULE_REFRESH_COOLDOWN,
    SCHEDULE_RETRY_INTERVAL,
    SCHEDULE_UPDATE_INTERVAL,
)
from .schedule import WeekSchedule, parse_week
from .stats import ScheduleStats

if TYPE_CHECKING:
    from . import SchluterConfigEntry, SchluterDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DeviceSchedule:
    """A thermostat's schedule as last read from the cloud."""

    week: WeekSchedule
    # Response per weekday, kept for diagnostics
    raw: dict[str, Any]
    fetched_at: datetime


class SchluterScheduleCoordinator(DataUpdateCoordinator[dict[int, DeviceSchedule]]):
    """Reads every thermostat's weekly schedule, keyed by device_id.

    A schedule that can't be read keeps its last known value and is retried
    after SCHEDULE_RETRY_INTERVAL.
    """

    config_entry: SchluterConfigEntry | None

    def __init__(
        self,
        hass: HomeAssistant,
        thermostats: SchluterDataUpdateCoordinator,
        config_entry: SchluterConfigEntry | None,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN} schedules",
            update_interval=SCHEDULE_UPDATE_INTERVAL,
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=SCHEDULE_REFRESH_COOLDOWN, immediate=True
            ),
        )
        self._thermostats = thermostats
        self.stats = ScheduleStats()

    @callback
    def async_refresh_in_background(self) -> None:
        """Ask for a refresh without waiting for it; rapid calls share one."""
        if self.config_entry is not None:
            self.config_entry.async_create_background_task(
                self.hass, self.async_request_refresh(), f"{self.name} requested refresh"
            )

    async def _async_update_data(self) -> dict[int, DeviceSchedule]:
        """Read the schedules, one request per weekday per thermostat.

        Account-wide limits pause the thermostat poll as well, exactly as when
        that poll hits them. Authentication errors only stop this refresh: the
        poll re-authenticates, and it alone decides whether to ask the user for
        a password, so an endpoint that refuses schedules can't do either.
        """
        retry_after = SCHEDULE_RETRY_INTERVAL.total_seconds()
        if self._thermostats.requests_paused:
            self.stats.note_skipped("polling is paused by a request limit")
            raise UpdateFailedUnreachable(
                "polling is paused by a request limit", retry_after=retry_after
            )

        schedules = dict(self.data_or_none or {})
        failure: SchluterApiError | None = None
        for device_id in self._thermostats.data or {}:
            try:
                raw = await self._thermostats.api.get_device_schedule(device_id)
            except SchluterApiError as err:
                failure = err
                if isinstance(err, SchluterDailyLimitError):
                    self._thermostats.note_daily_limit()
                elif isinstance(err, SchluterRateLimitError):
                    self._thermostats.note_rate_limit()
                if isinstance(
                    err,
                    SchluterRateLimitError | SchluterAuthenticationError | SchluterConnectionError,
                ):
                    break  # affects every thermostat, not just this one
                _LOGGER.debug("Schedule for device %s unavailable: %s", device_id, err)
                continue
            schedules[device_id] = self._parse(device_id, raw, schedules.get(device_id))

        if failure is not None:
            self.stats.note_error(failure)
            # Raising discards the return value, so publish what was read first
            self.data = schedules
            self.async_update_listeners()
            raise UpdateFailed(
                f"Couldn't read the heating schedule: {failure}", retry_after=retry_after
            ) from failure
        self.stats.note_run()
        return schedules

    @staticmethod
    def _parse(
        device_id: int, raw: dict[str, Any], previous: DeviceSchedule | None
    ) -> DeviceSchedule:
        """Parse a schedule, warning once when its format isn't understood."""
        week = parse_week(raw)
        if not week.is_readable and (previous is None or previous.week.is_readable):
            _LOGGER.warning(
                "The heating schedule of device %s is in a format this integration doesn't "
                "understand, so it isn't shown. Diagnostics include what the cloud returned",
                device_id,
            )
        return DeviceSchedule(week=week, raw=raw, fetched_at=dt_util.utcnow())
