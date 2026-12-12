"""
WattHound coordinator.

Listens for state_changed events on light/switch entities, waits
`measure_delay` seconds, reads the power sensor delta, marks the
measurement clean or dirty based on the `clean_window`, and updates
the per-device DeviceStats.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Optional

from homeassistant.const import EVENT_STATE_CHANGED, STATE_OFF, STATE_ON
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CLEAN_WINDOW,
    CONF_EXCLUDED_ENTITIES,
    CONF_MAX_SAMPLES,
    CONF_MEASURE_DELAY,
    CONF_MIN_SAMPLES,
    CONF_POWER_SENSOR,
    CONF_TRACK_LIGHTS,
    CONF_TRACK_SWITCHES,
    DEFAULT_CLEAN_WINDOW,
    DEFAULT_MAX_SAMPLES,
    DEFAULT_MEASURE_DELAY,
    DEFAULT_MIN_SAMPLES,
    MAX_VALID_DELTA,
    MIN_VALID_DELTA,
    SAVE_DELAY,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .statistics import DeviceStats

_LOGGER = logging.getLogger(__name__)

def is_group_state(state: State) -> bool:
    """True for light/switch groups (HA groups, Hue rooms/zones)."""
    attrs = state.attributes
    return bool(attrs.get("entity_id")) or bool(attrs.get("is_hue_group"))


# Pending event: entity_id → (timestamp, power_before, event_type)
PendingEvent = tuple[datetime, float, str]


class PowerLearnerCoordinator:
    """Central coordinator for one config entry."""

    def __init__(self, hass: HomeAssistant, entry_id: str, config: dict) -> None:
        self.hass = hass
        self._config = config
        self._stats: dict[str, DeviceStats] = {}
        self._pending: dict[str, PendingEvent] = {}
        self._timers: dict[str, CALLBACK_TYPE] = {}
        self._recent_events: list[tuple[datetime, str]] = []  # (ts, entity_id)
        self._unsub_bus: CALLBACK_TYPE | None = None
        self._store: Store = Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}.{entry_id}")
        self._legacy_store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._update_callbacks: set[Callable[[], None]] = set()
        self._new_entity_callback: Callable[[str], None] | None = None
        self._ent_reg = er.async_get(hass)

    # ------------------------------------------------------------------
    # Properties from config
    # ------------------------------------------------------------------

    @property
    def power_sensor(self) -> str:
        return self._config[CONF_POWER_SENSOR]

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
        return not self._device_has_power_sensor(entry.device_id)

    def _device_has_power_sensor(self, device_id: str | None) -> bool:
        """True if the device already measures its own power (Shelly Plug, 1PM, ...)."""
        if device_id is None:
            return False
        return any(
            e.domain == "sensor"
            and e.disabled_by is None
            and (e.device_class or e.original_device_class) == "power"
            for e in er.async_entries_for_device(self._ent_reg, device_id)
        )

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

        self._unsub_bus = self.hass.bus.async_listen(
            EVENT_STATE_CHANGED, self._handle_state_change, event_filter=_event_filter
        )
        _LOGGER.debug("WattHound coordinator started, tracking: %s", self.tracked_domains)

    async def async_unload(self) -> None:
        """Stop listening and persist data."""
        if self._unsub_bus is not None:
            self._unsub_bus()
            self._unsub_bus = None
        for cancel in self._timers.values():
            cancel()
        self._timers.clear()
        self._pending.clear()
        self._new_entity_callback = None
        await self._store.async_save(self._data_to_save())

    # ------------------------------------------------------------------
    # Event handling
    # ------------------------------------------------------------------

    @callback
    def _handle_state_change(self, event: Event) -> None:
        entity_id: str = event.data["entity_id"]
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")

        # Make sure a sensor exists for every tracked entity we ever see
        if new_state is not None and self._new_entity_callback is not None:
            self._new_entity_callback(entity_id)

        if old_state is None or new_state is None:
            return

        old = old_state.state
        new = new_state.state
        if old == STATE_OFF and new == STATE_ON:
            event_type = "on"
        elif old == STATE_ON and new == STATE_OFF:
            event_type = "off"
        else:
            return  # unavailable / unknown / attribute-only changes → ignore

        now = dt_util.utcnow()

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

        self._pending[entity_id] = (now, power_before, event_type)
        _LOGGER.debug(
            "Pending: %s %s  power_before=%.1fW  delay=%.1fs",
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

        ts_orig, power_before, event_type = pending
        if ts_orig != trigger_ts:
            return  # a newer event replaced this one
        del self._pending[entity_id]

        power_after = self._read_power()
        if power_after is None:
            return

        delta = power_after - power_before
        if event_type == "off":
            delta = -delta  # we want a positive "how much did it draw"

        stats = self._get_or_create_stats(entity_id)

        if self._is_dirty(entity_id, ts_orig):
            stats.add_dirty()
            _LOGGER.debug("%s: dirty event (overlapping switches), skipping", entity_id)
        elif delta < MIN_VALID_DELTA:
            _LOGGER.debug("%s: delta %.1fW too small, discarding", entity_id, delta)
        elif delta > MAX_VALID_DELTA:
            _LOGGER.debug("%s: delta %.1fW unrealistically large, discarding", entity_id, delta)
        else:
            stats.add_measurement(delta, event_type, trigger_ts)
            _LOGGER.debug(
                "%s: clean %s  delta=%.1fW  samples=%d  confidence=%.2f",
                entity_id, event_type, delta,
                stats.sample_count, stats.confidence(self.min_samples),
            )

        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)
        self._notify_listeners()

    # ------------------------------------------------------------------
    # Dirty detection
    # ------------------------------------------------------------------

    def _is_dirty(self, entity_id: str, ts: datetime) -> bool:
        """True if any *other* entity switched within clean_window of ts."""
        for evt_ts, evt_entity in self._recent_events:
            if evt_entity == entity_id:
                continue
            if abs((evt_ts - ts).total_seconds()) <= self.clean_window:
                return True
        return False

    def _prune_recent_events(self, now: datetime) -> None:
        # Keep enough history: an event may be finalised measure_delay after it
        # happened and then look back clean_window seconds.
        keep = self.clean_window + self.measure_delay + 1
        cutoff = now - timedelta(seconds=keep)
        self._recent_events = [(t, e) for t, e in self._recent_events if t > cutoff]

    # ------------------------------------------------------------------
    # Power sensor reading
    # ------------------------------------------------------------------

    def _read_power(self) -> Optional[float]:
        state = self.hass.states.get(self.power_sensor)
        if state is None:
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        unit = state.attributes.get("unit_of_measurement")
        if unit == "kW":
            value *= 1000
        return value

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

    def set_new_entity_callback(self, cb: Callable[[str], None] | None) -> None:
        self._new_entity_callback = cb

    # ------------------------------------------------------------------
    # Update callbacks (for sensors to refresh)
    # ------------------------------------------------------------------

    def register_update_callback(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._update_callbacks.add(cb)
        return lambda: self._update_callbacks.discard(cb)

    def _notify_listeners(self) -> None:
        for cb in list(self._update_callbacks):
            try:
                cb()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Error in WattHound update callback")

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    async def _async_load(self) -> None:
        data = await self._store.async_load()
        if data is None:
            # Migrate from pre-0.1.1 shared storage file
            data = await self._legacy_store.async_load()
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

    @callback
    def _data_to_save(self) -> dict:
        return {"devices": [s.to_dict() for s in self._stats.values()]}
