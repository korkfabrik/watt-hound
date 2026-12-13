"""
WattHound coordinator.

Listens for state_changed events on light/switch entities, waits
`measure_delay` seconds, reads the change of the power sensor(s), marks the
measurement clean or dirty based on the `clean_window`, and updates the
per-device DeviceStats.

With several power sensors (one per phase, e.g. a Shelly 3EM) the change is
read per phase. Each device learns which phase it is on; two devices on
different phases may then switch at the same time without spoiling each
other's measurement.

It also keeps on-time and energy per device for the usage sensors.

Dimmable lights: the brightness is stored with every measurement, and the
power at the current brightness is used for the estimate and the energy.
Dimming while on is no measurement of its own, but it disturbs the
measurements of other devices like a switch event does.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Optional

from homeassistant.components import persistent_notification
from homeassistant.const import EVENT_STATE_CHANGED, STATE_OFF, STATE_ON
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CLEAN_WINDOW,
    CONF_EXCLUDED_ENTITIES,
    CONF_MAX_SAMPLES,
    CONF_MEASURE_DELAY,
    CONF_MIN_SAMPLES,
    CONF_TRACK_LIGHTS,
    CONF_TRACK_SWITCHES,
    CONF_VALIDATE_METERED,
    DEFAULT_CLEAN_WINDOW,
    DEFAULT_MAX_SAMPLES,
    DEFAULT_MEASURE_DELAY,
    DEFAULT_MIN_SAMPLES,
    DOMAIN,
    EVENT_POWER_CHANGED,
    MAX_VALID_DELTA,
    MIN_VALID_DELTA,
    PHASE_MIN_SHARE,
    PHASE_MIN_VOTES,
    SAVE_DELAY,
    STORAGE_KEY,
    STORAGE_VERSION,
    USAGE_INTERVAL,
    power_sensors,
)
from .statistics import DeviceStats

_LOGGER = logging.getLogger(__name__)


def brightness_level(state: State | None) -> float | None:
    """Brightness 0.0 – 1.0 of a light that is on, None if not dimmable/off."""
    if state is None or state.state != STATE_ON or state.domain != "light":
        return None
    brightness = state.attributes.get("brightness")
    if not isinstance(brightness, (int, float)):
        return None
    return min(max(brightness / 255, 0.0), 1.0)


def is_group_state(state: State) -> bool:
    """True for light/switch groups (HA groups, Hue rooms/zones)."""
    attrs = state.attributes
    return bool(attrs.get("entity_id")) or bool(attrs.get("is_hue_group"))


# Pending event: entity_id → (timestamp, power per sensor before, event_type,
# brightness before the event, own power sensor before the event)
PendingEvent = tuple[datetime, list[float], str, float | None, float | None]

ALL = "*"  # key for usage listeners that want every device


def read_deltas(
    deltas: list[float], sensors: list[str], phase: str | None
) -> tuple[str, float, str]:
    """(sensor measured, its delta, strongest sensor) for one switch event.

    With a known phase only that phase is read; other phases are just noise.
    """
    strongest = sensors[max(range(len(deltas)), key=deltas.__getitem__)]
    measured = phase if phase is not None else strongest
    return measured, deltas[sensors.index(measured)], strongest


def overlaps(
    entity_id: str,
    ts: datetime,
    phase: str | None,
    events: list[tuple[datetime, str]],
    clean_window: float,
    phase_of: Callable[[str], str | None],
) -> bool:
    """True if another device switched within clean_window of ts.

    Once both devices have a known phase, a switch on another phase does not
    count: it does not show up on this device's phase.
    """
    for evt_ts, evt_entity in events:
        if evt_entity == entity_id:
            continue
        if abs((evt_ts - ts).total_seconds()) > clean_window:
            continue
        if phase is not None:
            other_phase = phase_of(evt_entity)
            if other_phase is not None and other_phase != phase:
                continue
        return True
    return False


class PowerLearnerCoordinator:
    """Central coordinator for one config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        config: dict,
        created_at: datetime | None = None,
    ) -> None:
        self.hass = hass
        self._config = config
        # Learning from history covers only the time before this; it moves back
        # with every history run, so no event is ever counted twice.
        self.history_start: datetime = created_at or dt_util.utcnow()
        self.is_new = False  # nothing stored yet: first start of this entry
        self.history_running = False
        self._stats: dict[str, DeviceStats] = {}
        self._pending: dict[str, PendingEvent] = {}
        self._timers: dict[str, CALLBACK_TYPE] = {}
        self._recent_events: list[tuple[datetime, str]] = []  # (ts, entity_id)
        self._on_since: dict[str, datetime] = {}  # running devices
        self._levels: dict[str, float | None] = {}  # brightness of running devices
        self._unsub: list[CALLBACK_TYPE] = []
        self._store: Store = Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}.{entry_id}")
        self._legacy_store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._update_callbacks: set[Callable[[], None]] = set()
        self._usage_callbacks: dict[str, set[Callable[[], None]]] = {}
        self._new_entity_callbacks: list[Callable[[str], None]] = []
        self._ent_reg = er.async_get(hass)

    # ------------------------------------------------------------------
    # Properties from config
    # ------------------------------------------------------------------

    @property
    def power_sensors(self) -> list[str]:
        return power_sensors(self._config)

    @property
    def measure_delay(self) -> float:
        return float(self._config.get(CONF_MEASURE_DELAY, DEFAULT_MEASURE_DELAY))

    @property
    def clean_window(self) -> float:
        return float(self._config.get(CONF_CLEAN_WINDOW, DEFAULT_CLEAN_WINDOW))

    @property
    def min_samples(self) -> int:
        return int(self._config.get(CONF_MIN_SAMPLES, DEFAULT_MIN_SAMPLES))

    @property
    def max_samples(self) -> int:
        return int(self._config.get(CONF_MAX_SAMPLES, DEFAULT_MAX_SAMPLES))

    @property
    def validate_metered(self) -> bool:
        """Also learn devices with their own power sensor, as a reference."""
        return bool(self._config.get(CONF_VALIDATE_METERED, False))

    @property
    def excluded_entities(self) -> set[str]:
        return set(self._config.get(CONF_EXCLUDED_ENTITIES) or [])

    @property
    def tracked_domains(self) -> tuple[str, ...]:
        domains: list[str] = []
        if self._config.get(CONF_TRACK_LIGHTS, True):
            domains.append("light")
        if self._config.get(CONF_TRACK_SWITCHES, True):
            domains.append("switch")
        return tuple(domains)

    def is_tracked(self, entity_id: str, state: State | None = None) -> bool:
        """True if WattHound should learn power for this entity.

        Skipped: other domains, user exclusions, config/diagnostic entities
        (child lock, LED indicator, ...), hidden or disabled entities (e.g. a
        switch wrapped by "Change device type"), entities whose device has its
        own power sensor, and groups, which always switch together with their
        members.
        """
        if not self.is_tracked_by_registry(entity_id):
            return False
        if state is None:
            state = self.hass.states.get(entity_id)
        return state is None or not is_group_state(state)

    def is_tracked_by_registry(self, entity_id: str) -> bool:
        """The part of is_tracked() that does not need the entity's state."""
        if (
            entity_id.split(".", 1)[0] not in self.tracked_domains
            or entity_id in self.excluded_entities
        ):
            return False
        entry = self._ent_reg.async_get(entity_id)
        if entry is None:
            return True
        if (
            entry.entity_category is not None
            or entry.hidden_by is not None
            or entry.disabled_by is not None
        ):
            return False
        return self.validate_metered or self._device_power_sensor(entry.device_id) is None

    def _device_power_sensor(self, device_id: str | None) -> str | None:
        """Power sensor of the device, if it measures itself (Shelly Plug, 1PM, ...)."""
        if device_id is None:
            return None
        for e in er.async_entries_for_device(self._ent_reg, device_id):
            if (
                e.domain == "sensor"
                and e.disabled_by is None
                and (e.device_class or e.original_device_class) == "power"
            ):
                return e.entity_id
        return None

    def reference_sensor(self, entity_id: str) -> str | None:
        """Own power sensor of a tracked device (only with validate_metered)."""
        if not self.validate_metered:
            return None
        entry = self._ent_reg.async_get(entity_id)
        return None if entry is None else self._device_power_sensor(entry.device_id)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def async_setup(self) -> None:
        """Load stored data and start listening."""
        await self._async_load()

        if not self.tracked_domains:
            _LOGGER.warning(
                "WattHound: no domains to track (lights and switches both disabled)"
            )
            return

        # Listen to *all* state changes and filter by domain. This also catches
        # entities that are created after WattHound was set up (e.g. during
        # HA startup, when other integrations are still loading).
        @callback
        def _event_filter(event_data: dict[str, Any]) -> bool:
            entity_id = event_data.get("entity_id", "")
            return isinstance(entity_id, str) and self.is_tracked(
                entity_id, event_data.get("new_state")
            )

        self._unsub.append(
            self.hass.bus.async_listen(
                EVENT_STATE_CHANGED, self._handle_state_change, event_filter=_event_filter
            )
        )
        self._unsub.append(
            async_track_time_interval(
                self.hass, self._usage_tick, timedelta(seconds=USAGE_INTERVAL)
            )
        )

        # Devices that are already on start counting now
        now = dt_util.utcnow()
        for domain in self.tracked_domains:
            for state in self.hass.states.async_all(domain):
                if state.state == STATE_ON and self.is_tracked(state.entity_id, state):
                    self._on_since[state.entity_id] = now
                    self._levels[state.entity_id] = brightness_level(state)

        _LOGGER.debug(
            "WattHound coordinator started, tracking %s, power sensors %s",
            self.tracked_domains, self.power_sensors,
        )

    async def async_unload(self) -> None:
        """Stop listening and persist data."""
        for unsub in self._unsub:
            unsub()
        self._unsub.clear()
        for cancel in self._timers.values():
            cancel()
        self._timers.clear()
        self._pending.clear()
        self._new_entity_callbacks.clear()
        now = dt_util.utcnow()
        for entity_id in list(self._on_since):
            self._account_usage(entity_id, now, restart=False)
        await self._store.async_save(self._data_to_save())

    # ------------------------------------------------------------------
    # Event handling
    # ------------------------------------------------------------------

    @callback
    def _handle_state_change(self, event: Event) -> None:
        entity_id: str = event.data["entity_id"]
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        now = dt_util.utcnow()

        # Make sure a sensor exists for every tracked entity we ever see
        if new_state is not None:
            for cb in list(self._new_entity_callbacks):
                cb(entity_id)

        self._track_usage(entity_id, new_state, now)

        if old_state is None or new_state is None:
            return

        old = old_state.state
        new = new_state.state
        if old == STATE_OFF and new == STATE_ON:
            event_type = "on"
        elif old == STATE_ON and new == STATE_OFF:
            event_type = "off"
        elif old == new == STATE_ON and (
            brightness_level(old_state) != brightness_level(new_state)
        ):
            # Dimmed while on: changes the power, so it spoils the
            # measurements of devices switched around the same time.
            self._recent_events.append((now, entity_id))
            self._prune_recent_events(now)
            return
        else:
            return  # unavailable / unknown / other attribute changes → ignore

        # Register in recent-events list (for dirty detection) even if we
        # can't measure this one – it still disturbs other measurements.
        self._recent_events.append((now, entity_id))
        self._prune_recent_events(now)

        power_before = self._read_power()
        if power_before is None:
            _LOGGER.debug("Power sensor unavailable, skipping %s", entity_id)
            return

        # A newer event for the same entity replaces the older pending one
        if (cancel := self._timers.pop(entity_id, None)) is not None:
            cancel()

        ref = self.reference_sensor(entity_id)
        self._pending[entity_id] = (
            now, power_before, event_type, brightness_level(old_state),
            self._read_sensor(ref) if ref else None,
        )
        _LOGGER.debug(
            "Pending: %s %s  power_before=%s  delay=%.1fs",
            entity_id, event_type, power_before, self.measure_delay,
        )

        @callback
        def _finalise(_now: datetime) -> None:
            self._timers.pop(entity_id, None)
            self._finalise(entity_id, now)

        self._timers[entity_id] = async_call_later(
            self.hass, self.measure_delay, _finalise
        )

    @callback
    def _finalise(self, entity_id: str, trigger_ts: datetime) -> None:
        """Read power after delay and decide clean/dirty."""
        pending = self._pending.get(entity_id)
        if pending is None:
            return

        ts_orig, power_before, event_type, level_before, ref_before = pending
        if ts_orig != trigger_ts:
            return  # a newer event replaced this one
        del self._pending[entity_id]

        power_after = self._read_power()
        if power_after is None or len(power_after) != len(power_before):
            return

        # Change per power sensor, positive = "how much did it draw"
        sign = -1 if event_type == "off" else 1
        deltas = [sign * (a - b) for a, b in zip(power_after, power_before)]

        stats = self._get_or_create_stats(entity_id)
        sensors = self.power_sensors
        phase = self.phase_of(entity_id)
        measured, delta, strongest = read_deltas(deltas, sensors, phase)

        if self._is_dirty(entity_id, ts_orig, phase):
            stats.add_dirty()
            _LOGGER.debug("%s: dirty event (overlapping switches), skipping", entity_id)
        elif delta < MIN_VALID_DELTA:
            _LOGGER.debug("%s: delta %.1fW too small, discarding", entity_id, delta)
        elif delta > MAX_VALID_DELTA:
            _LOGGER.debug("%s: delta %.1fW unrealistically large, discarding", entity_id, delta)
        else:
            # On: the brightness it settled at; off: the one it had before
            level = (
                brightness_level(self.hass.states.get(entity_id))
                if event_type == "on"
                else level_before
            )
            change = stats.observe(delta, event_type, trigger_ts, level, self.min_samples)
            if change is not None:
                self._report_change(entity_id, *change)
            self._add_reference(entity_id, stats, event_type, delta, ref_before)
            if len(sensors) > 1:
                stats.add_phase_vote(strongest)
            # On-time from before the first learned value gets its energy now
            stats.credit_unpriced(stats.estimated_power(self.min_samples))
            _LOGGER.debug(
                "%s: clean %s  delta=%.1fW on %s  samples=%d  confidence=%.2f",
                entity_id, event_type, delta, measured,
                stats.sample_count, stats.confidence(self.min_samples),
            )

        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)
        self._notify_listeners()
        self._notify_usage(entity_id)

    def _add_reference(
        self, entity_id: str, stats: DeviceStats, event_type: str,
        delta: float, ref_before: float | None,
    ) -> None:
        """Keep the device's own measurement next to the learned one."""
        ref = self.reference_sensor(entity_id)
        if ref is None or ref_before is None:
            return
        ref_after = self._read_sensor(ref)
        if ref_after is None:
            return
        ref_delta = (ref_after - ref_before) * (-1 if event_type == "off" else 1)
        if MIN_VALID_DELTA <= ref_delta <= MAX_VALID_DELTA:
            stats.add_reference(delta, ref_delta)

    @callback
    def _report_change(self, entity_id: str, old: float, new: float) -> None:
        """A device draws a different power now: tell the user and automations."""
        state = self.hass.states.get(entity_id)
        name = state.name if state is not None else entity_id
        _LOGGER.info("%s: power changed from %.1f W to %.1f W", entity_id, old, new)
        self.hass.bus.async_fire(
            EVENT_POWER_CHANGED,
            {"entity_id": entity_id, "old_power": old, "new_power": new},
        )
        persistent_notification.async_create(
            self.hass,
            f"**{name}** now draws about {new:g} W instead of {old:g} W "
            "(several measurements in a row). WattHound has switched to the new value.\n\n"
            "If that is wrong, press *Reset learned power* on its WattHound device.",
            "WattHound: power changed",
            f"{DOMAIN}_changed_{entity_id}",
        )

    @callback
    def reset(self, entity_id: str) -> None:
        """Forget what was learned for a device (e.g. after changing the bulb)."""
        stats = self._stats.get(entity_id)
        if stats is None:
            return
        stats.reset()
        _LOGGER.info("%s: learned power reset", entity_id)
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)
        self._notify_listeners()

    def validated_devices(self) -> dict[str, DeviceStats]:
        """Devices with enough reference measurements for an accuracy."""
        return {
            entity_id: stats
            for entity_id, stats in self._stats.items()
            if len(stats.reference_pairs) >= self.min_samples
            and self.reference_sensor(entity_id) is not None
            and stats.accuracy() is not None
        }

    # ------------------------------------------------------------------
    # Dirty detection
    # ------------------------------------------------------------------

    def _is_dirty(self, entity_id: str, ts: datetime, phase: str | None) -> bool:
        """True if another entity switched within clean_window of ts."""
        return overlaps(
            entity_id, ts, phase, self._recent_events, self.clean_window, self.phase_of
        )

    def _prune_recent_events(self, now: datetime) -> None:
        # Keep enough history: an event may be finalised measure_delay after it
        # happened and then look back clean_window seconds.
        keep = self.clean_window + self.measure_delay + 1
        cutoff = now - timedelta(seconds=keep)
        self._recent_events = [(t, e) for t, e in self._recent_events if t > cutoff]

    def phase_of(self, entity_id: str) -> str | None:
        """Power sensor (phase) the device is on, None if unknown or single sensor."""
        stats = self._stats.get(entity_id)
        if stats is None:
            return None
        return stats.phase(self.power_sensors, PHASE_MIN_VOTES, PHASE_MIN_SHARE)

    # ------------------------------------------------------------------
    # Power sensor reading
    # ------------------------------------------------------------------

    def _read_sensor(self, entity_id: str) -> Optional[float]:
        state = self.hass.states.get(entity_id)
        if state is None:
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        if state.attributes.get("unit_of_measurement") == "kW":
            value *= 1000
        return value

    def _read_power(self) -> Optional[list[float]]:
        """Power per sensor in W; None if any of them has no value."""
        values = [self._read_sensor(s) for s in self.power_sensors]
        if not values or any(v is None for v in values):
            return None
        return values  # type: ignore[return-value]

    def house_power(self) -> Optional[float]:
        """Total power of all power sensors in W."""
        values = self._read_power()
        return None if values is None else sum(values)

    def power_at(self, entity_id: str, level: float | None) -> Optional[float]:
        """Learned power of a device at a brightness level (None: not dimmable)."""
        stats = self._stats.get(entity_id)
        if stats is None:
            return None
        return stats.power_at(level, self.min_samples)

    def explained_power(self) -> float:
        """Sum of the learned power of all tracked devices that are on now."""
        total = 0.0
        for entity_id in self._on_since:
            if p := self.power_at(entity_id, self._levels.get(entity_id)):
                total += p
        return total

    # ------------------------------------------------------------------
    # Usage accounting (on-time, energy)
    # ------------------------------------------------------------------

    @callback
    def _track_usage(self, entity_id: str, new_state: State | None, now: datetime) -> None:
        """Start or stop the on-time clock of a device."""
        is_on = new_state is not None and new_state.state == STATE_ON
        running = entity_id in self._on_since
        level = brightness_level(new_state)
        if is_on and not running:
            self._on_since[entity_id] = now
            self._levels[entity_id] = level
            self._notify_usage(entity_id)
        elif not is_on and running:
            self._account_usage(entity_id, now, restart=False)
            self._notify_usage(entity_id)
        elif is_on and level != self._levels.get(entity_id):
            # Dimmed: book the time so far at the old brightness
            self._account_usage(entity_id, now, restart=True)
            self._levels[entity_id] = level
            self._notify_usage(entity_id)

    @callback
    def _account_usage(self, entity_id: str, now: datetime, *, restart: bool) -> None:
        """Book the on-time since the last booking at the current learned power."""
        start = self._on_since.pop(entity_id, None)
        if start is None:
            return
        level = self._levels.get(entity_id) if restart else self._levels.pop(entity_id, None)
        stats = self._get_or_create_stats(entity_id)
        stats.add_usage(
            (now - start).total_seconds(), stats.power_at(level, self.min_samples)
        )
        if restart:
            self._on_since[entity_id] = now
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)

    @callback
    def _usage_tick(self, now: datetime) -> None:
        """Book running devices regularly, so energy rises while they are on."""
        now = dt_util.utcnow()
        for entity_id in list(self._on_since):
            self._account_usage(entity_id, now, restart=True)
            self._notify_usage(entity_id)

    def is_on(self, entity_id: str) -> bool:
        return entity_id in self._on_since

    # ------------------------------------------------------------------
    # Stats management
    # ------------------------------------------------------------------

    def _get_or_create_stats(self, entity_id: str) -> DeviceStats:
        if entity_id not in self._stats:
            self._stats[entity_id] = DeviceStats(
                entity_id=entity_id, max_samples=self.max_samples
            )
        return self._stats[entity_id]

    def get_stats(self, entity_id: str) -> Optional[DeviceStats]:
        return self._stats.get(entity_id)

    def all_tracked_entities(self) -> list[str]:
        """Currently existing tracked entities plus those we have learned data for."""
        entities: set[str] = set()
        for domain in self.tracked_domains:
            entities.update(self.hass.states.async_entity_ids(domain))
        entities.update(self._stats)
        return sorted(e for e in entities if self.is_tracked(e))

    def merge_history(
        self, learned: dict[str, DeviceStats], usage: dict[str, list[tuple[float, float | None]]],
        start: datetime,
    ) -> None:
        """Add what was learned from history in front of the live data.

        History is older than every live measurement, so it goes first in the
        rolling window and is the first to drop out.
        """
        for entity_id, hist in learned.items():
            stats = self._get_or_create_stats(entity_id)
            stats.on_deltas[:0] = hist.on_deltas
            stats.off_deltas[:0] = hist.off_deltas
            for bucket, values in hist.level_deltas.items():
                stats.level_deltas.setdefault(bucket, [])[:0] = values
            for sensor, votes in hist.phase_votes.items():
                stats.phase_votes[sensor] = stats.phase_votes.get(sensor, 0) + votes
            stats.dirty_count += hist.dirty_count
            if stats.last_clean_ts is None:
                stats.last_clean_ts = hist.last_clean_ts
            stats.trim()
        for entity_id, periods in usage.items():
            stats = self._get_or_create_stats(entity_id)
            for seconds, level in periods:
                stats.add_usage(seconds, stats.power_at(level, self.min_samples))
        self.history_start = min(self.history_start, start)
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)
        self._notify_listeners()
        for entity_id in set(learned) | set(usage):
            self._notify_usage(entity_id)

    def add_new_entity_callback(self, cb: Callable[[str], None]) -> Callable[[], None]:
        """Called with the entity_id of every tracked entity that shows up."""
        self._new_entity_callbacks.append(cb)

        def _remove() -> None:
            if cb in self._new_entity_callbacks:
                self._new_entity_callbacks.remove(cb)

        return _remove

    # ------------------------------------------------------------------
    # Update callbacks (for sensors to refresh)
    # ------------------------------------------------------------------

    def register_update_callback(self, cb: Callable[[], None]) -> Callable[[], None]:
        """Called when learned values change (any device)."""
        self._update_callbacks.add(cb)
        return lambda: self._update_callbacks.discard(cb)

    def register_usage_callback(
        self, entity_id: str, cb: Callable[[], None]
    ) -> Callable[[], None]:
        """Called when on-time/energy of entity_id changes; ALL for any device."""
        self._usage_callbacks.setdefault(entity_id, set()).add(cb)
        return lambda: self._usage_callbacks.get(entity_id, set()).discard(cb)

    def _notify_listeners(self) -> None:
        for cb in list(self._update_callbacks):
            try:
                cb()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Error in WattHound update callback")

    def _notify_usage(self, entity_id: str) -> None:
        for key in (entity_id, ALL):
            for cb in list(self._usage_callbacks.get(key, ())):
                try:
                    cb()
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Error in WattHound usage callback")

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    async def _async_load(self) -> None:
        data = await self._store.async_load()
        if data is None:
            # Migrate from pre-0.1.1 shared storage file
            data = await self._legacy_store.async_load()
        self.is_new = data is None
        if data and (start := dt_util.parse_datetime(data.get("history_start") or "")):
            self.history_start = start
        if data and "devices" in data:
            for item in data["devices"]:
                try:
                    stats = DeviceStats.from_dict(item)
                    stats.max_samples = self.max_samples
                    stats.trim()
                    self._stats[stats.entity_id] = stats
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.warning("Could not restore stats for %s: %s", item, exc)
        _LOGGER.debug("Loaded %d device stats from storage", len(self._stats))

    async def async_save(self) -> None:
        """Write the learned data now."""
        await self._store.async_save(self._data_to_save())

    @callback
    def _data_to_save(self) -> dict:
        return {
            "devices": [s.to_dict() for s in self._stats.values()],
            "history_start": self.history_start.isoformat(),
        }
