"""
WattHound – sensor platform.

Per tracked light/switch entity:
  - Learned Power:    the learned power draw in W, whether the device is on or
                      off (unknown until enough samples). Attributes carry
                      confidence, sample count, on/off deltas, dirty count,
                      where the value comes from (measured alone, solved from
                      group measurements, or estimated share), the devices it
                      usually switches with and, with one power sensor per
                      phase, the phase.
  - Estimated Power:  the learned power while the device is on, 0 W while off.
  - Estimated Energy: kWh at the learned power while on, for the Energy
                      Dashboard. On-time from before the first learned value
                      is counted once that value is known.
  - On Time:          total hours the device was on.
  - Measuring Point:  (diagnostic, only with several phases or sub-meters) the
                      deepest measuring point(s) the device shows up on, with
                      the share of measurements each point saw.

Per config entry (device "WattHound"):
  - Unexplained Power: house power minus the learned power of all devices that
                       are on.
  - Base Load:         what the house draws at night when nothing is left on.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EntityCategory,
    PERCENTAGE,
    STATE_OFF,
    STATE_ON,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.start import async_at_started

from .const import (
    ATTR_ACCURACY,
    ATTR_CONFIDENCE,
    ATTR_DIRTY_COUNT,
    ATTR_CALIBRATION_SUGGESTED,
    ATTR_GROUP_COUNT,
    ATTR_LAST_CLEAN,
    ATTR_MEASURING_POINT,
    ATTR_OFF_DELTA_AVG,
    ATTR_ON_DELTA_AVG,
    ATTR_PHASE,
    ATTR_PHASE_SENSOR,
    ATTR_POWER_BY_BRIGHTNESS,
    ATTR_REFERENCE_POWER,
    ATTR_REFERENCE_SENSOR,
    ATTR_SAMPLE_COUNT,
    ATTR_SOURCE,
    ATTR_SYNCED_WITH,
    DOMAIN,
    TIMING_HINT_HIGH,
    TIMING_HINT_LOW,
)
from .coordinator import ALL, PowerLearnerCoordinator, brightness_level, is_group_state

_LOGGER = logging.getLogger(__name__)

ESTIMATED_SUFFIX = "_estimated_power"
ENERGY_SUFFIX = "_estimated_energy"
ON_TIME_SUFFIX = "_on_time"
MEASURING_POINT_SUFFIX = "_measuring_point"
RESET_SUFFIX = "_reset"  # button.py
CALIBRATE_SUFFIX = "_calibrate"  # button.py
GROUP_NAMES = 3  # members named in the name of a group
DEVICE_SUFFIXES = (
    ESTIMATED_SUFFIX, ENERGY_SUFFIX, ON_TIME_SUFFIX, MEASURING_POINT_SUFFIX, RESET_SUFFIX,
    CALIBRATE_SUFFIX,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: PowerLearnerCoordinator = hass.data[DOMAIN][entry.entry_id]
    known: set[str] = set()

    @callback
    def _add(entity_ids: list[str]) -> None:
        new = [e for e in entity_ids if e not in known and coordinator.is_tracked(e)]
        if not new:
            return
        known.update(new)
        entities: list[SensorEntity] = []
        for e in new:
            entities.append(PowerLearnerSensor(coordinator, e))
            entities.append(EstimatedPowerSensor(coordinator, e))
            entities.append(EstimatedEnergySensor(coordinator, e))
            entities.append(OnTimeSensor(coordinator, e))
            if len(coordinator.points) > 1:
                entities.append(MeasuringPointSensor(coordinator, e))
        async_add_entities(entities)
        _LOGGER.debug("WattHound: added sensors for %d entities", len(new))

    @callback
    def _refresh(_hass: HomeAssistant | None = None) -> None:
        _async_remove_untracked(hass, entry, coordinator)
        _add(coordinator.all_tracked_entities())

    overview: list[SensorEntity] = [UnexplainedPowerSensor(coordinator, entry)]
    if coordinator.validate_metered:
        overview.append(AccuracySensor(coordinator, entry))
    if coordinator.watchdog.enabled:
        overview.append(BaseLoadSensor(coordinator, entry))
        overview.append(NightConsumptionSensor(coordinator, entry))
    else:
        ent_reg = er.async_get(hass)
        for key in ("base_load", "night_consumption"):
            unique_id = f"{entry.entry_id}_{key}"
            if entity_id := ent_reg.async_get_entity_id("sensor", DOMAIN, unique_id):
                ent_reg.async_remove(entity_id)
    async_add_entities(overview)
    _refresh()

    # Entities that appear later (other integrations still loading, new devices)
    entry.async_on_unload(
        coordinator.add_new_entity_callback(lambda entity_id: _add([entity_id]))
    )

    # Once HA has fully started, every entity has a state: clean up and add
    entry.async_on_unload(async_at_started(hass, _refresh))

    known_groups: set[int] = set()

    @callback
    def _add_groups() -> None:
        new = [n for n in coordinator.sync_groups.groups if n not in known_groups]
        if new:
            known_groups.update(new)
            async_add_entities([GroupPowerSensor(coordinator, n) for n in new])

    @callback
    def _groups_started(hass: HomeAssistant) -> None:
        """Only now: the group's name is made of its members' names."""
        _async_remove_old_groups(hass, entry, coordinator)
        _add_groups()
        entry.async_on_unload(coordinator.register_update_callback(_add_groups))

    entry.async_on_unload(async_at_started(hass, _groups_started))


@callback
def _async_remove_old_groups(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: PowerLearnerCoordinator
) -> None:
    """Remove the devices of groups that fell apart."""
    dev_reg = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        numbers = {coordinator.group_number(i[1]) for i in device.identifiers if i[0] == DOMAIN}
        numbers.discard(None)
        if numbers and not numbers & coordinator.sync_groups.groups.keys():
            dev_reg.async_update_device(device.id, remove_config_entry_id=entry.entry_id)


def group_device_info(coordinator: PowerLearnerCoordinator, number: int) -> DeviceInfo:
    """The WattHound device of a group, named after its members."""
    names = [
        _friendly_name(coordinator.hass, e) for e in coordinator.sync_groups.groups[number]
    ]
    members = ", ".join(names[:GROUP_NAMES])
    if len(names) > GROUP_NAMES:
        members += f" +{len(names) - GROUP_NAMES}"
    return DeviceInfo(
        identifiers={(DOMAIN, coordinator.group_identifier(number))},
        translation_key="synced_group",
        translation_placeholders={"members": members},
        manufacturer="WattHound",
        model="Synced group",
    )


@callback
def _async_remove_untracked(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: PowerLearnerCoordinator
) -> None:
    """Remove sensors (and their devices) for entities that are no longer tracked.

    Covers entities excluded in the options, config/diagnostic switches and
    groups that earlier versions created sensors for.
    """
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    devices = {
        ident[1]: device
        for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
        for ident in device.identifiers
        if ident[0] == DOMAIN
    }
    prefix = f"{DOMAIN}_"
    for reg_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if not reg_entry.unique_id.startswith(prefix):
            continue  # not a per-device sensor (e.g. Unexplained Power)
        tracked = reg_entry.unique_id.removeprefix(prefix)
        for suffix in DEVICE_SUFFIXES:
            if tracked.endswith(suffix) and "." in tracked.removesuffix(suffix):
                tracked = tracked.removesuffix(suffix)
                break
        state = hass.states.get(tracked)
        if reg_entry.unique_id.endswith(MEASURING_POINT_SUFFIX) and len(coordinator.points) < 2:
            ent_reg.async_remove(reg_entry.entity_id)  # one meter only: nothing to locate
            continue
        if reg_entry.unique_id.endswith(CALIBRATE_SUFFIX) and not coordinator.calibration.enabled(tracked):
            ent_reg.async_remove(reg_entry.entity_id)  # no longer enabled for calibration
            continue
        if coordinator.is_tracked_by_registry(tracked) and (
            state is None or not is_group_state(state)
        ):
            continue
        _LOGGER.debug("WattHound: removing %s (%s no longer tracked)", reg_entry.entity_id, tracked)
        ent_reg.async_remove(reg_entry.entity_id)
        if (device := devices.pop(tracked, None)) is not None:
            dev_reg.async_update_device(device.id, remove_config_entry_id=entry.entry_id)


def _tracked_area_id(hass: HomeAssistant, entity_id: str) -> str | None:
    """Area of the light/switch: its own, else the one of its device."""
    ent = er.async_get(hass).async_get(entity_id)
    if ent is None:
        return None
    if ent.area_id is not None:
        return ent.area_id
    if ent.device_id is not None and (dev := dr.async_get(hass).async_get(ent.device_id)):
        return dev.area_id
    return None


def _friendly_name(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    if state is not None and state.name and state.name != entity_id:
        return state.name
    return entity_id.split(".", 1)[-1].replace("_", " ").title()


class _WattHoundSensor(SensorEntity):
    """Common base: one WattHound device per tracked light/switch."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_should_poll = False
    _attr_suggested_display_precision = 1
    # Entity name is combined with the device name ("Kitchen" + "Learned
    # Power"), so entity IDs read sensor.<name>_learned_power.
    _attr_has_entity_name = True

    def __init__(self, coordinator: PowerLearnerCoordinator, tracked_entity_id: str) -> None:
        self._coordinator = coordinator
        self._tracked_entity_id = tracked_entity_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, tracked_entity_id)},
            name=_friendly_name(coordinator.hass, tracked_entity_id),
            manufacturer="WattHound",
            model="Learned virtual power sensor",
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            self._coordinator.register_update_callback(self.async_write_ha_state)
        )
        self._async_take_area()

    @callback
    def _async_take_area(self) -> None:
        """Put a new WattHound device into the area of its light/switch.

        Done after registration on purpose: HA 2026.12 puts the area name in
        front of entity IDs if the device already has an area when the entity
        is created ("Bad" + "Bad OG Spiegel" -> sensor.bad_bad_og_spiegel_...).
        """
        if self.registry_entry is None or self.registry_entry.device_id is None:
            return
        dev_reg = dr.async_get(self.hass)
        device = dev_reg.async_get(self.registry_entry.device_id)
        if device is None or device.area_id is not None:
            return
        if area_id := _tracked_area_id(self.hass, self._tracked_entity_id):
            dev_reg.async_update_device(device.id, area_id=area_id)

    def _learned_power(self) -> Optional[float]:
        return self._coordinator.learned_power(self._tracked_entity_id)


class PowerLearnerSensor(_WattHoundSensor):
    """Learned power draw of a light or switch, independent of its state."""

    _attr_name = "Learned Power"
    _attr_icon = "mdi:lightning-bolt-circle"

    def __init__(self, coordinator: PowerLearnerCoordinator, tracked_entity_id: str) -> None:
        super().__init__(coordinator, tracked_entity_id)
        self._attr_unique_id = f"{DOMAIN}_{tracked_entity_id}"

    @property
    def native_value(self) -> Optional[float]:
        return self._learned_power()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        stats = self._coordinator.get_stats(self._tracked_entity_id)
        if stats is None:
            return {
                ATTR_CONFIDENCE: 0.0,
                ATTR_SAMPLE_COUNT: 0,
                ATTR_ON_DELTA_AVG: None,
                ATTR_OFF_DELTA_AVG: None,
                ATTR_DIRTY_COUNT: 0,
                ATTR_LAST_CLEAN: None,
                "tracked_entity": self._tracked_entity_id,
                **self._phase_attributes(),
            }

        on_avg = stats.trimmed_mean(stats.on_deltas)
        off_avg = stats.trimmed_mean(stats.off_deltas)
        entity_id = self._tracked_entity_id
        return {
            ATTR_CONFIDENCE: self._coordinator.confidence_of(entity_id),
            ATTR_SAMPLE_COUNT: stats.sample_count,
            ATTR_ON_DELTA_AVG: round(on_avg, 1) if on_avg is not None else None,
            ATTR_OFF_DELTA_AVG: round(off_avg, 1) if off_avg is not None else None,
            ATTR_DIRTY_COUNT: stats.dirty_count,
            ATTR_LAST_CLEAN: stats.last_clean_ts,
            "last_rejected": self._coordinator.last_rejected(entity_id),
            "tracked_entity": self._tracked_entity_id,
            ATTR_SOURCE: self._coordinator.source_of(entity_id),
            ATTR_SYNCED_WITH: self._coordinator.synced_with(entity_id),
            ATTR_GROUP_COUNT: self._coordinator.group_measurements(entity_id),
            ATTR_CALIBRATION_SUGGESTED: self._coordinator.advisor.reason(entity_id),
            **self._phase_attributes(),
            **self._brightness_attributes(stats),
            **self._reference_attributes(stats),
        }

    def _reference_attributes(self, stats) -> dict[str, Any]:
        """Own power sensor of the device and how close WattHound comes to it."""
        ref = self._coordinator.reference_sensor(self._tracked_entity_id)
        if ref is None:
            return {}
        accuracy = stats.accuracy()
        return {
            ATTR_REFERENCE_SENSOR: ref,
            ATTR_REFERENCE_POWER: stats.reference_power(),
            ATTR_ACCURACY: accuracy,
        }

    def _brightness_attributes(self, stats) -> dict[str, Any]:
        """Power per brightness range, for dimmable lights only."""
        by_level = stats.power_by_brightness(self._coordinator.min_samples)
        return {ATTR_POWER_BY_BRIGHTNESS: by_level} if by_level else {}

    def _phase_attributes(self) -> dict[str, Any]:
        """Phase sensor(s) by name, with one power sensor per phase, else nothing.

        A multi-phase load lists all its phases and has no single phase sensor.
        """
        coordinator = self._coordinator
        attrs: dict[str, Any] = {}
        if len(coordinator.points) > 1:
            loc = coordinator.location_of(self._tracked_entity_id)
            attrs[ATTR_MEASURING_POINT] = (
                None if loc is None
                else " + ".join(sorted(coordinator.point_name(p) for p in loc))
            )
        if len(coordinator.power_sensors) < 2:
            return attrs
        phases = coordinator.phases_of(self._tracked_entity_id) or []
        return {
            ATTR_PHASE: " + ".join(coordinator.point_name(p) for p in phases) or None,
            ATTR_PHASE_SENSOR: phases[0] if len(phases) == 1 else None,
            **attrs,
        }


class EstimatedPowerSensor(_WattHoundSensor):
    """Current power draw: learned value while on, 0 W while off.

    Feed this one into an integration (Riemann sum) sensor for kWh.
    """

    _attr_name = "Estimated Power"
    _attr_icon = "mdi:flash"

    def __init__(self, coordinator: PowerLearnerCoordinator, tracked_entity_id: str) -> None:
        super().__init__(coordinator, tracked_entity_id)
        self._attr_unique_id = f"{DOMAIN}_{tracked_entity_id}{ESTIMATED_SUFFIX}"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        @callback
        def _tracked_changed(_event: Any) -> None:
            self.async_write_ha_state()

        self.async_on_remove(
            async_track_state_change_event(
                self.hass, [self._tracked_entity_id], _tracked_changed
            )
        )

    @property
    def native_value(self) -> Optional[float]:
        state = self.hass.states.get(self._tracked_entity_id)
        if state is None:
            return None
        if state.state == STATE_OFF:
            return 0.0
        if state.state == STATE_ON:
            # Dimmable lights: the power at the current brightness
            return self._coordinator.power_at(
                self._tracked_entity_id, brightness_level(state)
            )
        return None  # unavailable / unknown

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"tracked_entity": self._tracked_entity_id}


class _UsageSensor(_WattHoundSensor):
    """Base for sensors fed by the coordinator's on-time/energy accounting."""

    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self._coordinator.register_usage_callback(
                self._tracked_entity_id, self.async_write_ha_state
            )
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"tracked_entity": self._tracked_entity_id}


class EstimatedEnergySensor(_UsageSensor):
    """Energy in kWh at the learned power: add it to the Energy Dashboard."""

    _attr_name = "Estimated Energy"
    _attr_icon = "mdi:lightning-bolt"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 3

    def __init__(self, coordinator: PowerLearnerCoordinator, tracked_entity_id: str) -> None:
        super().__init__(coordinator, tracked_entity_id)
        self._attr_unique_id = f"{DOMAIN}_{tracked_entity_id}{ENERGY_SUFFIX}"

    @property
    def native_value(self) -> float:
        stats = self._coordinator.get_stats(self._tracked_entity_id)
        return 0.0 if stats is None else round(stats.energy_wh / 1000, 5)



class OnTimeSensor(_UsageSensor):
    """Total hours the light/switch was on."""

    _attr_name = "On Time"
    _attr_icon = "mdi:timer-outline"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: PowerLearnerCoordinator, tracked_entity_id: str) -> None:
        super().__init__(coordinator, tracked_entity_id)
        self._attr_unique_id = f"{DOMAIN}_{tracked_entity_id}{ON_TIME_SUFFIX}"

    @property
    def native_value(self) -> float:
        stats = self._coordinator.get_stats(self._tracked_entity_id)
        return 0.0 if stats is None else round(stats.on_seconds / 3600, 4)


class MeasuringPointSensor(_WattHoundSensor):
    """Deepest measuring point(s) a device shows up on (diagnostic)."""

    _attr_name = "Measuring Point"
    _attr_icon = "mdi:sitemap-outline"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = None
    _attr_state_class = None
    _attr_native_unit_of_measurement = None
    _attr_suggested_display_precision = None

    def __init__(self, coordinator: PowerLearnerCoordinator, tracked_entity_id: str) -> None:
        super().__init__(coordinator, tracked_entity_id)
        self._attr_unique_id = f"{DOMAIN}_{tracked_entity_id}{MEASURING_POINT_SUFFIX}"

    @property
    def native_value(self) -> Optional[str]:
        coordinator = self._coordinator
        loc = coordinator.location_of(self._tracked_entity_id)
        if loc is None:
            return None
        return " + ".join(sorted(coordinator.point_name(p) for p in loc))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        coordinator = self._coordinator
        stats = coordinator.get_stats(self._tracked_entity_id)
        shares = {} if stats is None else stats.point_shares()
        loc = coordinator.location_of(self._tracked_entity_id)
        return {
            "tracked_entity": self._tracked_entity_id,
            "points": sorted(loc) if loc else [],
            "seen_by": {
                coordinator.point_name(p): round(100 * shares.get(p, 0.0))
                for p in coordinator.points
            },
            "measurements": 0 if stats is None else stats.point_samples,
        }


class UnexplainedPowerSensor(SensorEntity):
    """House power minus the learned power of all devices that are on.

    Shows how much consumption WattHound cannot assign yet (standby, fridge,
    devices still learning or not tracked).
    """

    _attr_has_entity_name = True
    _attr_name = "Unexplained Power"
    _attr_icon = "mdi:help-circle-outline"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_suggested_display_precision = 0
    _attr_should_poll = False

    def __init__(self, coordinator: PowerLearnerCoordinator, entry: ConfigEntry) -> None:
        self._coordinator = coordinator
        # No "watt_hound_" prefix: not a per-device sensor
        self._attr_unique_id = f"{entry.entry_id}_unexplained_power"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="WattHound",
            manufacturer="WattHound",
            model="Household overview",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        @callback
        def _update(*_: Any) -> None:
            self.async_write_ha_state()

        self.async_on_remove(self._coordinator.register_update_callback(_update))
        self.async_on_remove(self._coordinator.register_usage_callback(ALL, _update))
        self.async_on_remove(
            async_track_state_change_event(
                self.hass, self._coordinator.power_sensors, _update
            )
        )

    @property
    def native_value(self) -> Optional[float]:
        house = self._coordinator.house_power()
        if house is None:
            return None
        return round(max(house - self._coordinator.explained_power(), 0.0), 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        house = self._coordinator.house_power()
        return {
            "house_power": None if house is None else round(house, 1),
            "explained_power": round(self._coordinator.explained_power(), 1),
            "background_noise": {
                self._coordinator.point_name(p): None if n is None else round(n, 1)
                for p in self._coordinator.points
                for n in (self._coordinator.noise_of([p]),)
            },
        }


class BaseLoadSensor(SensorEntity):
    """Usual low value of the unexplained power at night (see watchdog.py)."""

    _attr_has_entity_name = True
    _attr_name = "Base Load"
    _attr_icon = "mdi:weather-night"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_suggested_display_precision = 0
    _attr_should_poll = False

    def __init__(self, coordinator: PowerLearnerCoordinator, entry: ConfigEntry) -> None:
        self._coordinator = coordinator
        self._watchdog = coordinator.watchdog
        self._attr_unique_id = f"{entry.entry_id}_base_load"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="WattHound",
            manufacturer="WattHound",
            model="Household overview",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._watchdog.register_callback(self.async_write_ha_state))

    @property
    def native_value(self) -> Optional[float]:
        base = self._watchdog.base
        return None if base is None else round(base["total"], 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        base = self._watchdog.base or {}
        nights = self._watchdog.nights
        return {
            "nights": len(nights),
            "last_night": nights[-1]["values"]["total"] if nights else None,
            "by_point": {
                self._coordinator.point_name(p): round(base[p], 1)
                for p in self._coordinator.points if p in base
            },
        }


class NightConsumptionSensor(BaseLoadSensor):
    """Typical hour of the last night: Wh per hour, which is W (see nights.py)."""

    _attr_name = "Night Consumption"
    _attr_icon = "mdi:sleep"

    def __init__(self, coordinator: PowerLearnerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_night_consumption"

    @property
    def native_value(self) -> Optional[float]:
        nights = self._watchdog.consumption
        return nights[-1]["values"]["total"] if nights else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        nights = self._watchdog.consumption
        night = nights[-1] if nights else {}
        values = night.get("values", {})
        return {
            "night_start": night.get("start"),
            "night_end": night.get("end"),
            "detected": night.get("detected"),
            "energy_kwh": night.get("energy"),
            "usual": self._watchdog.usual_consumption,
            "nights": len(nights),
            "by_point": {
                self._coordinator.point_name(p): values[p]
                for p in self._coordinator.points if p in values
            },
        }


class GroupPowerSensor(SensorEntity):
    """Learned power of a group of devices that switch together.

    No energy sensor: the members count theirs. No attribute `confidence` or
    `tracked_entity` either, the dashboard would take the group for a device.
    """

    _attr_has_entity_name = True
    _attr_name = "Group Power"
    _attr_icon = "mdi:lightbulb-group"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_suggested_display_precision = 1
    _attr_should_poll = False

    def __init__(self, coordinator: PowerLearnerCoordinator, number: int) -> None:
        self._coordinator = coordinator
        self._number = number
        self._attr_unique_id = f"{coordinator.group_identifier(number)}_power"
        self._attr_device_info = group_device_info(coordinator, number)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            self._coordinator.register_update_callback(self.async_write_ha_state)
        )

    @property
    def available(self) -> bool:
        return self._number in self._coordinator.sync_groups.groups

    @property
    def native_value(self) -> Optional[float]:
        return self._coordinator.group_power(self._number)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        c = self._coordinator
        members = c.sync_groups.groups.get(self._number, [])
        return {
            "members": [
                {
                    "entity_id": e,
                    "name": _friendly_name(self.hass, e),
                    "power": c.learned_power(e),
                    "source": c.source_of(e),
                    "confidence": c.confidence_of(e),
                }
                for e in members
            ],
            "lowest_confidence": min((c.confidence_of(e) for e in members), default=None),
            ATTR_CALIBRATION_SUGGESTED: {
                e: why for e in members if (why := c.advisor.reason(e)) is not None
            },
        }


class AccuracySensor(SensorEntity):
    """How close the learned values come to devices that measure themselves."""

    _attr_has_entity_name = True
    _attr_name = "Accuracy"
    _attr_icon = "mdi:bullseye-arrow"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0
    _attr_should_poll = False

    def __init__(self, coordinator: PowerLearnerCoordinator, entry: ConfigEntry) -> None:
        self._coordinator = coordinator
        self._attr_unique_id = f"{entry.entry_id}_accuracy"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="WattHound",
            manufacturer="WattHound",
            model="Household overview",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            self._coordinator.register_update_callback(self.async_write_ha_state)
        )

    @property
    def native_value(self) -> Optional[float]:
        devices = self._coordinator.validated_devices()
        if not devices:
            return None
        return round(100 * sum(s.accuracy() for s in devices.values()) / len(devices), 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        devices = self._coordinator.validated_devices()
        ratios = [s.reference_ratio() for s in devices.values()]
        ratio = sum(ratios) / len(ratios) if ratios else None
        hint = None
        if ratio is not None and ratio < TIMING_HINT_LOW:
            hint = (
                "WattHound measures less than the devices report: the meter may not "
                "have caught up after the measure delay. Try a longer measure delay."
            )
        elif ratio is not None and ratio > TIMING_HINT_HIGH:
            hint = (
                "WattHound measures more than the devices report: other loads may change "
                "at the same moment. Try a longer clean window."
            )
        return {
            "devices": {
                _friendly_name(self.hass, e): round(100 * s.accuracy(), 1)
                for e, s in devices.items()
            },
            "measured_vs_reference": None if ratio is None else round(ratio, 3),
            "hint": hint,
        }
