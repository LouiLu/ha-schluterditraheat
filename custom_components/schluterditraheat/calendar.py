"""Calendar platform for Schluter DITRA-HEAT: the heating schedule, read only."""

from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from . import SchluterConfigEntry, SchluterDataUpdateCoordinator
from .entity import SchluterScheduleEntity
from .schedule import ScheduledSetpoint, scheduled_setpoints


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SchluterConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Schluter calendar entities from a config entry."""
    coordinator = entry.runtime_data

    async_add_entities(
        [SchluterScheduleCalendar(coordinator, device_id) for device_id in coordinator.data]
    )


class SchluterScheduleCalendar(SchluterScheduleEntity, CalendarEntity):
    """The schedule's periods as events titled with their setpoint.

    No create, update or delete features are declared, so Home Assistant offers
    no editing. A schedule always has a period in effect, so the state is "on"
    whenever there is a schedule.
    """

    _attr_translation_key = "heating_schedule"

    def __init__(self, coordinator: SchluterDataUpdateCoordinator, device_id: int) -> None:
        """Initialize the calendar."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{self._identifier}_heating_schedule"

    @property
    def event(self) -> CalendarEvent | None:
        """Return the period in effect now."""
        now = dt_util.utcnow()
        return next(iter(self._events(now, now + timedelta(seconds=1))), None)

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        """Return the periods within a time range."""
        return self._events(start_date, end_date)

    def _events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        if (schedule := self._schedule) is None:
            return []
        return [self._as_event(s) for s in scheduled_setpoints(schedule.week, start, end)]

    def _as_event(self, setpoint: ScheduledSetpoint) -> CalendarEvent:
        temperature = self._display_temperature(setpoint.temperature)
        unit = self.hass.config.units.temperature_unit
        return CalendarEvent(
            start=setpoint.start, end=setpoint.end, summary=f"{temperature:g} {unit}"
        )
