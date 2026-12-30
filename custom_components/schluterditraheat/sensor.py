"""Sensor platform for Schluter DITRA-HEAT."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util import dt as dt_util

from . import SchluterConfigEntry, SchluterDataUpdateCoordinator
from .const import ATTR_SCHEDULE, ATTR_SCHEDULE_UPDATED
from .entity import SchluterEntity, SchluterLocationEntity, SchluterScheduleEntity
from .schedule import ScheduledSetpoint, next_change

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SchluterConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Schluter sensor entities from a config entry."""
    coordinator = entry.runtime_data

    entities: list[SensorEntity] = []
    for device_id, thermostat in coordinator.data.items():
        entities.append(SchluterHeatingOutputSensor(coordinator, device_id))
        entities.append(SchluterPowerSensor(coordinator, device_id))
        entities.append(SchluterTemperatureSensor(coordinator, device_id))
        entities.append(SchluterNextScheduleChangeSensor(coordinator, device_id))
        entities.append(SchluterNextScheduledTemperatureSensor(coordinator, device_id))

        # Only create the Wi-Fi sensor for devices that actually report a
        # signal, rather than leaving everyone else with a permanently unknown
        # diagnostic entity.
        if "rssi" in thermostat:
            entities.append(SchluterWifiSignalSensor(coordinator, device_id))
        else:
            _LOGGER.debug("Device %s reported no Wi-Fi signal; skipping the sensor", device_id)

    # One price per Schluter location, shared by its thermostats. Skipped when
    # no price is set in the app, rather than reporting a misleading 0.
    priced_locations = {
        thermostat["location_id"]
        for thermostat in coordinator.data.values()
        if thermostat.get("electricity_price")
    }
    entities.extend(
        SchluterElectricityPriceSensor(coordinator, location_id)
        for location_id in sorted(priced_locations)
    )

    async_add_entities(entities)


class SchluterHeatingOutputSensor(SchluterEntity, SensorEntity):
    """Sensor for heating output percentage on a Schluter thermostat."""

    _attr_device_class = SensorDeviceClass.POWER_FACTOR
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_translation_key = "heating_output"

    def __init__(self, coordinator: SchluterDataUpdateCoordinator, device_id: int) -> None:
        """Initialize the heating output sensor."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{self._identifier}_heating_output"

    @property
    def native_value(self) -> int:
        """Return the current heating output percentage."""
        return self._thermostat.get("heating_percent", 0)


class SchluterTemperatureSensor(SchluterEntity, SensorEntity):
    """Temperature the thermostat is regulating to.

    The same reading as the climate entity's current temperature (the floor
    probe or the air sensor, depending on the thermostat's air/floor mode).
    Home Assistant keeps long-term statistics for measurement sensors only,
    not for a climate entity's attributes, so without this the reading is
    lost when the recorder purges its history.
    """

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: SchluterDataUpdateCoordinator, device_id: int) -> None:
        """Initialize the temperature sensor."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{self._identifier}_temperature"

    @property
    def native_value(self) -> float | None:
        """Return the current temperature in Celsius."""
        return self._thermostat.get("current_temperature")


class SchluterWifiSignalSensor(SchluterEntity, SensorEntity):
    """Wi-Fi signal strength reported by a Schluter thermostat.

    The web app buckets this into a five-level scale (amazing, very good,
    okay, weak, very weak); the API itself returns the raw dBm value, which is
    what we expose.
    """

    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "wifi_signal"

    def __init__(self, coordinator: SchluterDataUpdateCoordinator, device_id: int) -> None:
        """Initialize the Wi-Fi signal sensor."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{self._identifier}_wifi_signal"

    @property
    def native_value(self) -> int | None:
        """Return the Wi-Fi signal strength in dBm."""
        return self._thermostat.get("rssi")


class SchluterPowerSensor(SchluterEntity, SensorEntity):
    """Instantaneous power draw of a Schluter thermostat's heating load.

    The heating cable is resistive: it switches fully on or fully off, it does
    not modulate. So the instantaneous draw is the whole connected load whenever
    the thermostat is calling for heat, and zero otherwise -- not the load scaled
    by the output percentage.

    ``outputPercentDisplay`` is the duty cycle *target* for the current PWM
    window, not a live power level: it reads 0 through the off phase of each
    cycle and the target percentage while the cable conducts. Multiplying the
    load by it therefore understates the real draw (validated against the cloud's
    hourly consumption: on/off matched to ~2%, load x percent was off by ~60%).
    The cloud consumption import, not a time-integral of this sensor, is the
    authoritative energy figure for the Energy dashboard.
    """

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_translation_key = "power"

    def __init__(self, coordinator: SchluterDataUpdateCoordinator, device_id: int) -> None:
        """Initialize the power sensor."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{self._identifier}_power"

    @property
    def native_value(self) -> float | None:
        """Return the current power draw in watts (full load when heating, else 0)."""
        thermostat = self._thermostat
        if not thermostat:
            return None
        load_watt = thermostat.get("load_watt") or 0
        heating_percent = thermostat.get("heating_percent") or 0
        return float(load_watt) if heating_percent > 0 else 0.0


class SchluterScheduleSensor(SchluterScheduleEntity, SensorEntity):
    """Base for sensors about the schedule's next change of setpoint.

    They show the schedule whatever the thermostat's mode; only Auto follows it.
    """

    _unsub_change: CALLBACK_TYPE | None = None

    async def async_added_to_hass(self) -> None:
        """Move on to the following change as soon as each one takes effect."""
        await super().async_added_to_hass()
        self.async_on_remove(self._cancel_change_timer)
        self._track_next_change()

    @callback
    def _handle_schedule_update(self) -> None:
        """Handle newly read schedules, whose next change may be another one."""
        super()._handle_schedule_update()
        self._track_next_change()

    @callback
    def _handle_change(self, _now: datetime) -> None:
        """Handle a scheduled change taking effect."""
        self._unsub_change = None
        self.async_write_ha_state()
        self._track_next_change()

    @callback
    def _track_next_change(self) -> None:
        self._cancel_change_timer()
        if (change := self._next_change) is not None:
            self._unsub_change = async_track_point_in_time(
                self.hass, self._handle_change, change.start
            )

    @callback
    def _cancel_change_timer(self) -> None:
        if self._unsub_change is not None:
            self._unsub_change()
            self._unsub_change = None

    @property
    def _next_change(self) -> ScheduledSetpoint | None:
        schedule = self._schedule
        return None if schedule is None else next_change(schedule.week, dt_util.utcnow())


class SchluterNextScheduleChangeSensor(SchluterScheduleSensor):
    """When the schedule next changes the setpoint, with the whole week as an attribute.

    The attributes are for dashboards. They hardly ever change, so they are kept
    out of the recorder rather than stored again with every state.
    """

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_translation_key = "next_schedule_change"
    _unrecorded_attributes = frozenset({ATTR_SCHEDULE, ATTR_SCHEDULE_UPDATED})

    def __init__(self, coordinator: SchluterDataUpdateCoordinator, device_id: int) -> None:
        """Initialize the next change sensor."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{self._identifier}_next_schedule_change"

    @property
    def native_value(self) -> datetime | None:
        """Return the time of the next change."""
        change = self._next_change
        return None if change is None else change.start

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the week's periods by day, and when they were read from the cloud."""
        if (schedule := self._schedule) is None:
            return None
        return {
            ATTR_SCHEDULE: {
                day: [
                    {
                        "time": period.start.isoformat("minutes"),
                        "temperature": self._display_temperature(period.temperature),
                    }
                    for period in periods
                ]
                for day, periods in schedule.week.days.items()
            },
            ATTR_SCHEDULE_UPDATED: schedule.fetched_at.isoformat(),
        }


class SchluterNextScheduledTemperatureSensor(SchluterScheduleSensor):
    """The setpoint the schedule changes to next."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_suggested_display_precision = 1
    _attr_translation_key = "next_scheduled_temperature"

    def __init__(self, coordinator: SchluterDataUpdateCoordinator, device_id: int) -> None:
        """Initialize the next scheduled temperature sensor."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{self._identifier}_next_scheduled_temperature"

    @property
    def native_value(self) -> float | None:
        """Return the upcoming setpoint in Celsius."""
        change = self._next_change
        return None if change is None else change.temperature


class SchluterElectricityPriceSensor(SchluterLocationEntity, SensorEntity):
    """Electricity price set for a location in the Schluter app.

    Select it under Settings → Dashboards → Energy ("Use an entity with
    current price") to show the cost of the imported consumption.
    """

    _attr_translation_key = "electricity_price"
    _attr_icon = "mdi:cash"

    def __init__(self, coordinator: SchluterDataUpdateCoordinator, location_id: int) -> None:
        """Initialize the price sensor for one location."""
        super().__init__(coordinator, location_id)
        self._attr_unique_id = f"location_{location_id}_electricity_price"
        self._attr_native_unit_of_measurement = (
            f"{coordinator.hass.config.currency}/{UnitOfEnergy.KILO_WATT_HOUR}"
        )

    @property
    def native_value(self) -> float | None:
        """Return the price per kWh."""
        return self._location.get("electricity_price")
