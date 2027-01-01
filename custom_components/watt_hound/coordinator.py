"""
WattHound coordinator.

Listens for state_changed events on light/switch entities, waits
`measure_delay` seconds, reads the change of the power sensor(s), marks the
measurement clean or dirty based on the `clean_window`, and updates the
per-device DeviceStats.

With several power sensors (one per phase, e.g. a Shelly 3EM) and optional
sub-meters, the change is read per measuring point. Each device learns the
deepest point(s) it shows up on: its phase, all phases of a multi-phase load,
or the sub-meter of its circuit. Devices on unrelated points may switch at the
same time without spoiling each other's measurement.

It also keeps on-time and energy per device for the usage sensors.

Dimmable lights: the brightness is stored with every measurement, and the
power at the current brightness is used for the estimate and the energy.
Dimming while on is no measurement of its own, but it disturbs the
measurements of other devices like a switch event does.

Synced lights: devices that switch in the same moment (automation, scene,
binding) are measured as a group; see measure.py and groups.py.
"""
from __future__ import annotations

import logging
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Optional

from homeassistant.components import persistent_notification
from homeassistant.const import EVENT_STATE_CHANGED, STATE_OFF, STATE_ON
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CAL_METER_TIMEOUT,
    CAL_SETTLE,
    CONF_CLEAN_WINDOW,
    CONF_ENERGY_MIN_CONFIDENCE,
    CONF_EXCLUDED_ENTITIES,
    CONF_INCLUDED_ENTITIES,
    CONF_LIGHT_INTEGRATIONS,
    CONF_ONLY_INCLUDED,
    CONF_SWITCH_INTEGRATIONS,
    CONF_MAX_SAMPLES,
    CONF_MEASURE_DELAY,
    CONF_MIN_SAMPLES,
    CONF_PARENTS,
    CONF_SUB_METERS,
    CONF_TRACK_LIGHTS,
    CONF_TRACK_SWITCHES,
    CONF_VALIDATE_METERED,
    BRIGHTNESS_BUCKETS,
    DEFAULT_CLEAN_WINDOW,
    DEFAULT_MAX_SAMPLES,
    DEFAULT_MEASURE_DELAY,
    DEFAULT_MIN_SAMPLES,
    DOMAIN,
    EVENT_POWER_CHANGED,
    MAX_VALID_DELTA,
    MIN_VALID_DELTA,
    POINT_MIN_SHARE,
    POINT_MIN_VOTES,
    SAVE_DELAY,
    SOURCE_ESTIMATED,
    SOURCE_MEASURED,
    SOURCE_SOLVED,
    STORAGE_KEY,
    STORAGE_VERSION,
    SYNC_GAP,
    SYNC_MIN_EVENTS,
    SYNC_SHARE,
    USAGE_INTERVAL,
    power_sensors,
)
from .disturb import (
    Noise,
    ValueLog,
    load_threshold,
    noise_confidence,
    switches_near,
    unrest_threshold,
)
from .groups import GroupStore, Solved, solve
from .measure import (
    ClusterResult,
    Equation,
    Location,
    SwitchEvent,
    Topology,
    joins,
    measure_cluster,
)
from .naming import button_name
from .statistics import DeviceStats, bucket_of, interpolate
from .synced import SyncGroups

_LOGGER = logging.getLogger(__name__)


def brightness_level(state: State | None) -> float | None:
    """Brightness 0.0 – 1.0 of a light that is on, None if not dimmable/off."""
    if state is None or state.state != STATE_ON or state.domain != "light":
        return None
    brightness = state.attributes.get("brightness")
    if not isinstance(brightness, (int, float)):
        return None
    return min(max(brightness / 255, 0.0), 1.0)


def watts(state: State) -> float | None:
    """Value of a power sensor in W, None without a usable number."""
    try:
        value = float(state.state)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return value * 1000 if state.attributes.get("unit_of_measurement") == "kW" else value


def is_group_state(state: State) -> bool:
    """True for light/switch groups (HA groups, Hue rooms/zones)."""
    attrs = state.attributes
    return bool(attrs.get("entity_id")) or bool(attrs.get("is_hue_group"))


ALL = "*"  # key for usage listeners that want every device


async def async_energy_parents(hass: HomeAssistant, points: list[str]) -> dict[str, list[str]]:
    """Sub-meter → upstream meter, from the Energy Dashboard's individual devices.

    A device there may have a power sensor (stat_rate) and an upstream device
    (included_in_stat) whose power sensor is another measuring point.
    """
    if "energy" not in hass.config.components:
        return {}
    try:
        from homeassistant.components.energy.data import async_get_manager

        prefs = (await async_get_manager(hass)).data or {}
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("Energy Dashboard not readable: %s", exc)
        return {}
    devices = prefs.get("device_consumption") or []
    by_stat = {d.get("stat_consumption"): d for d in devices}
    parents: dict[str, list[str]] = {}
    for device in devices:
        rate = device.get("stat_rate")
        upstream = by_stat.get(device.get("included_in_stat"))
        if rate in points and upstream is not None and upstream.get("stat_rate") in points:
            parents[rate] = [upstream["stat_rate"]]
    return parents


@dataclass(eq=False)
class _Moment:
    """Switch events of one moment, waiting for the meter to settle."""

    events: list[SwitchEvent]
    before: dict[str, float]  # power per measuring point at the first event
    refs: dict[str, float | None] = field(default_factory=dict)  # own sensor before
    cancel: CALLBACK_TYPE | None = None


def apply_equation(
    eq: Equation,
    stats_of: Callable[[str], DeviceStats],
    groups: GroupStore,
    measure: Callable[[SwitchEvent, DeviceStats, float], None],
) -> None:
    """One equation of a measured moment: single measurement or group."""
    if len(eq.members) == 1:
        event = eq.members[0]
        measure(event, stats_of(event.entity_id), event.sign * eq.value)
        return
    if abs(eq.value) > MAX_VALID_DELTA:
        return
    if len({e.sign for e in eq.members}) == 1 and eq.members[0].sign * eq.value < MIN_VALID_DELTA:
        return  # nothing (or the wrong way) measured
    groups.add(
        [
            (e.entity_id, e.sign, None if e.level is None else bucket_of(e.level))
            for e in eq.members
        ],
        eq.value,
    )
    for event in eq.members:
        stats_of(event.entity_id).group_count += 1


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
        self.timing_running = False
        # Last timing check: {"delay", "window", "events", "p90", "at"} or None
        self.timing_suggestion: dict[str, Any] | None = None
        self._stats: dict[str, DeviceStats] = {}
        self._groups = GroupStore(self.max_samples)
        self._solution: dict[str, dict[int | None, Solved]] | None = None
        self._moments: list[_Moment] = []
        self._recent_events: list[SwitchEvent] = []
        self._on_since: dict[str, datetime] = {}  # running devices
        self._levels: dict[str, float | None] = {}  # brightness of running devices
        self._unsub: list[CALLBACK_TYPE] = []
        self._store: Store = Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}.{entry_id}")
        self._legacy_store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._update_callbacks: set[Callable[[], None]] = set()
        self._usage_callbacks: dict[str, set[Callable[[], None]]] = {}
        self._new_entity_callbacks: list[Callable[[str], None]] = []
        self._ent_reg = er.async_get(hass)
        self._energy_parents: dict[str, list[str]] = {}
        # Lights being calibrated: their switch events are measured by the
        # calibration, not here (they still disturb other measurements)
        self.calibrating: set[str] = set()
        self.calibration: Any = None  # calibration.Calibration, set in __init__
        self.watchdog: Any = None  # watchdog.Watchdog, set in __init__
        self.advisor: Any = None  # suggest.CalibrationAdvisor, set in __init__
        # Devices that switch together, found by WattHound
        self.sync_groups = SyncGroups()
        self.suggestion_state: dict[str, Any] = {}  # see suggest.py
        self.entry_id = entry_id
        # Loads that are not learned but disturb, and background noise
        self._foreign_events: list[tuple[datetime, str]] = []
        self._loads: dict[str, str | None] = {}  # foreign power sensor → device id
        self._values = ValueLog()  # measuring points and foreign power sensors
        self._noise = Noise()
        self._last_rejected: dict[str, str] = {}
        self.topology = self._build_topology()

    # ------------------------------------------------------------------
    # Properties from config
    # ------------------------------------------------------------------

    @property
    def config(self) -> dict:
        return self._config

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
    def energy_min_confidence(self) -> float:
        """Energy only counts at this confidence (0 – 1) or more."""
        return float(self._config.get(CONF_ENERGY_MIN_CONFIDENCE, 0)) / 100

    @property
    def sub_meters(self) -> list[str]:
        return [s for s in self._config.get(CONF_SUB_METERS) or [] if s not in self.power_sensors]

    def _build_topology(self) -> Topology:
        """Measuring points; parents set in the options, else from the Energy Dashboard."""
        manual = {k: list(v) for k, v in (self._config.get(CONF_PARENTS) or {}).items() if v}
        return Topology(self.power_sensors, self.sub_meters, {**self._energy_parents, **manual})

    @property
    def points(self) -> list[str]:
        """All measuring points: mains sensors first, then sub-meters."""
        return self.topology.points

    @property
    def validate_metered(self) -> bool:
        """Also learn devices with their own power sensor, as a reference."""
        return bool(self._config.get(CONF_VALIDATE_METERED, False))

    @property
    def excluded_entities(self) -> set[str]:
        return set(self._config.get(CONF_EXCLUDED_ENTITIES) or [])

    @property
    def included_entities(self) -> set[str]:
        return {
            e for e in self._config.get(CONF_INCLUDED_ENTITIES) or []
            if e.split(".", 1)[0] in ("light", "switch")
        }

    @property
    def only_included(self) -> bool:
        return bool(self._config.get(CONF_ONLY_INCLUDED, False))

    def _domain_enabled(self, domain: str) -> bool:
        """Lights/switches tracked by the filters (not only by hand)."""
        if self.only_included:
            return False
        key = CONF_TRACK_LIGHTS if domain == "light" else CONF_TRACK_SWITCHES
        return domain in ("light", "switch") and bool(self._config.get(key, True))

    def allowed_integrations(self, domain: str) -> set[str]:
        """Integrations whose lights/switches are tracked; empty: all."""
        key = CONF_LIGHT_INTEGRATIONS if domain == "light" else CONF_SWITCH_INTEGRATIONS
        return set(self._config.get(key) or [])

    @property
    def tracked_domains(self) -> tuple[str, ...]:
        """Domains that can hold tracked entities (filters or picked by hand)."""
        included = {e.split(".", 1)[0] for e in self.included_entities}
        return tuple(d for d in ("light", "switch") if self._domain_enabled(d) or d in included)

    def is_tracked(self, entity_id: str, state: State | None = None) -> bool:
        """True if WattHound should learn power for this entity.

        Picked by hand (included), or by the filters: the domain is on and,
        if integrations are selected, the entity comes from one of them.
        Always skipped: user exclusions, config/diagnostic entities (child
        lock, LED indicator, ...), hidden or disabled entities (e.g. a switch
        wrapped by "Change device type"), entities whose device has its own
        power sensor, and groups, which always switch together with their
        members.
        """
        if not self.is_tracked_by_registry(entity_id):
            return False
        if state is None:
            state = self.hass.states.get(entity_id)
        return state is None or not is_group_state(state)

    def is_tracked_by_registry(self, entity_id: str) -> bool:
        """The part of is_tracked() that does not need the entity's state."""
        domain = entity_id.split(".", 1)[0]
        if domain not in ("light", "switch") or entity_id in self.excluded_entities:
            return False
        included = entity_id in self.included_entities
        if not included and not self._domain_enabled(domain):
            return False
        entry = self._ent_reg.async_get(entity_id)
        if not included:
            allowed = self.allowed_integrations(domain)
            if allowed and (entry is None or entry.platform not in allowed):
                return False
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
        self._update_groups()
        if self.sub_meters:
            self._energy_parents = await async_energy_parents(self.hass, self.points)
            self.topology = self._build_topology()

        if not self.tracked_domains:
            _LOGGER.warning(
                "WattHound: nothing to track (lights and switches off, nothing picked by hand)"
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
        self._refresh_loads()

        @callback
        def _foreign_filter(event_data: dict[str, Any]) -> bool:
            entity_id = event_data.get("entity_id", "")
            return (
                entity_id in self._loads
                or entity_id in self.points
                or self._is_foreign_switch(entity_id, event_data.get("new_state"))
            )

        self._unsub.append(
            self.hass.bus.async_listen(
                EVENT_STATE_CHANGED, self._handle_foreign_change, event_filter=_foreign_filter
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
        for moment in self._moments:
            if moment.cancel is not None:
                moment.cancel()
        self._moments.clear()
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
        context = new_state.context
        if old == STATE_OFF and new == STATE_ON:
            event = SwitchEvent(now, entity_id, "on", None, context.id, context.parent_id)
        elif old == STATE_ON and new == STATE_OFF:
            event = SwitchEvent(
                now, entity_id, "off", brightness_level(old_state), context.id, context.parent_id
            )
        elif old == new == STATE_ON and (
            brightness_level(old_state) != brightness_level(new_state)
        ):
            # Dimmed while on: changes the power, so it spoils the
            # measurements of devices switched around the same time.
            self._recent_events.append(SwitchEvent(now, entity_id, "dim"))
            self._prune_recent_events(now)
            return
        else:
            return  # unavailable / unknown / other attribute changes → ignore

        # Register in recent-events list (for dirty detection) even if we
        # can't measure this one – it still disturbs other measurements.
        self._recent_events.append(event)
        self._prune_recent_events(now)

        if entity_id in self.calibrating:
            return

        ref = self.reference_sensor(entity_id)
        ref_before = self._read_sensor(ref) if ref else None

        moment = self._moments[-1] if self._moments else None
        if moment is not None and all(e.entity_id == entity_id for e in moment.events):
            # Switched again before measured: the newer event replaces it
            if moment.cancel is not None:
                moment.cancel()
            self._moments.remove(moment)
            moment = None
        if moment is not None and joins(moment.events, event, SYNC_GAP, self.measure_delay):
            # Same moment as the last one (sync automation, scene, binding)
            moment.events.append(event)
            if moment.cancel is not None:
                moment.cancel()
        else:
            power_before = self._read_points()
            if power_before is None:
                _LOGGER.debug("Power sensor unavailable, skipping %s", entity_id)
                return
            moment = _Moment([event], power_before)
            self._moments.append(moment)
        moment.refs[entity_id] = ref_before
        _LOGGER.debug(
            "Pending: %s %s  power_before=%s  delay=%.1fs  moment of %d",
            entity_id, event.kind, moment.before, self.measure_delay, len(moment.events),
        )

        @callback
        def _finalise(_now: datetime) -> None:
            moment.cancel = None
            self._finalise(moment)

        moment.cancel = async_call_later(self.hass, self.measure_delay, _finalise)

    @callback
    def _finalise(self, moment: _Moment) -> None:
        """Read power after delay, decide clean/dirty, learn."""
        if moment not in self._moments:
            return
        self._moments.remove(moment)

        after = self._read_points()
        raw = (
            None if after is None
            else {p: after[p] - v for p, v in moment.before.items() if p in after}
        )
        for event in moment.events:
            if event.kind == "on":  # the brightness it settled at
                event.level = brightness_level(self.hass.states.get(event.entity_id))

        members = {e.entity_id for e in moment.events}
        for entity_id in members:
            self._get_or_create_stats(entity_id).add_switch(sorted(members - {entity_id}))
        self._update_groups()

        result = measure_cluster(
            moment.events, raw, self._recent_events, self.clean_window,
            self.measure_delay, self.topology, self.location_of,
        )
        reason = None
        if result.status == "dirty":
            reason = "another tracked device switched"
        elif result.status == "measured" and raw is not None:
            first, last = moment.events[0].ts, moment.events[-1].ts
            delta = sum(eq.value for eq in result.equations)
            reason = self.disturbance(members, first, last, delta) or self._unrest(
                members, first, delta
            )
        if reason is not None:
            for entity_id in members:
                self._get_or_create_stats(entity_id).add_dirty()
                self._last_rejected[entity_id] = reason
            _LOGGER.debug("%s: dirty (%s), skipping", ", ".join(sorted(members)), reason)
        elif result.status == "measured":

            def _measure(event: SwitchEvent, stats: DeviceStats, delta: float) -> None:
                self._measure_single(
                    event, stats, delta, moment.refs.get(event.entity_id),
                    result if len(moment.events) == 1 else None,
                )

            for eq in result.equations:
                apply_equation(eq, self._get_or_create_stats, self._groups, _measure)
            self._solution = None

        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)
        self._notify_listeners()
        for entity_id in members:
            self._notify_usage(entity_id)

    @callback
    def _measure_single(
        self, event: SwitchEvent, stats: DeviceStats, delta: float,
        ref_before: float | None, votes: ClusterResult | None,
    ) -> None:
        """A clean measurement of one device."""
        entity_id = event.entity_id
        if delta < MIN_VALID_DELTA:
            _LOGGER.debug("%s: delta %.1fW too small, discarding", entity_id, delta)
            return
        if delta > MAX_VALID_DELTA:
            _LOGGER.debug("%s: delta %.1fW unrealistically large, discarding", entity_id, delta)
            return
        change = stats.observe(delta, event.kind, event.ts, event.level, self.min_samples)
        if change is not None:
            self._report_change(entity_id, *change)
        self._add_reference(entity_id, stats, event.kind, delta, ref_before)
        if votes is not None and votes.seen and len(self.points) > 1:
            stats.add_point_votes(votes.seen, votes.available)
        _LOGGER.debug(
            "%s: clean %s  delta=%.1fW  samples=%d  confidence=%.2f",
            entity_id, event.kind, delta, stats.sample_count, stats.confidence(self.min_samples),
        )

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
            f"If that is wrong, press *{button_name(self.hass, 'reset_learned_power')}* on its "
            "WattHound device.",
            "WattHound: power changed",
            f"{DOMAIN}_changed_{entity_id}",
        )

    @callback
    def learn_calibrated(
        self, entity_id: str, power: float, kind: str, ts: datetime, level: float | None
    ) -> None:
        """A measurement from a calibration run."""
        stats = self._get_or_create_stats(entity_id)
        change = stats.observe(power, kind, ts, level, self.min_samples)
        if change is not None:
            self._report_change(entity_id, *change)
        self._solution = None
        _LOGGER.debug("%s: calibrated %s %.1f W at %s", entity_id, kind, power, level)
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)
        self._notify_listeners()

    @callback
    def add_point_votes(self, entity_id: str, result: ClusterResult) -> None:
        if result.seen and len(self.points) > 1:
            self._get_or_create_stats(entity_id).add_point_votes(result.seen, result.available)

    @callback
    def mark_calibrated(self, entity_id: str) -> None:
        self._get_or_create_stats(entity_id).calibrated_ts = dt_util.utcnow().isoformat()

    @callback
    def calibration_done(self) -> None:
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)
        self._notify_listeners()

    @callback
    def reset(self, entity_id: str) -> None:
        """Forget what was learned for a device (e.g. after changing the bulb)."""
        stats = self._stats.get(entity_id)
        if stats is None:
            return
        stats.reset()
        self._groups.drop(entity_id)
        self._solution = None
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

    def _prune_recent_events(self, now: datetime) -> None:
        # Keep enough history: an event may be finalised measure_delay after it
        # happened and then look back clean_window seconds.
        keep = self.clean_window + self.measure_delay + 1
        if self._moments:  # a long moment needs the events since its start
            now = min(now, self._moments[0].events[0].ts)
        cutoff = now - timedelta(seconds=keep)
        self._recent_events = [e for e in self._recent_events if e.ts > cutoff]

    # ------------------------------------------------------------------
    # Loads that are not learned, background noise (see disturb.py)
    # ------------------------------------------------------------------

    def _device_of(self, entity_id: str) -> str | None:
        entry = self._ent_reg.async_get(entity_id)
        return None if entry is None else entry.device_id

    def _is_foreign_switch(self, entity_id: str, state: State | None) -> bool:
        """A light or switch that may be a load, but is not tracked."""
        domain = entity_id.split(".", 1)[0]
        if domain not in ("light", "switch") or state is None or is_group_state(state):
            return False
        entry = self._ent_reg.async_get(entity_id)
        if entry is not None:
            if entry.entity_category is not None or entry.hidden_by is not None:
                return False  # a setting, or wrapped by another entity
            allowed = self.allowed_integrations(domain)
            if allowed and entry.platform not in allowed:
                return False  # the user said: no loads in this integration
        return not self.is_tracked(entity_id, state)

    def _refresh_loads(self) -> None:
        """Power sensors of devices with a light or switch, except the meters'."""
        meters = {d for p in self.points if (d := self._device_of(p)) is not None}
        switchable = {
            e.device_id for e in self._ent_reg.entities.values()
            if e.domain in ("light", "switch") and e.disabled_by is None
        } - meters - {None}
        self._loads = {
            e.entity_id: e.device_id for e in self._ent_reg.entities.values()
            if e.domain == "sensor"
            and e.device_id in switchable
            and e.platform != DOMAIN
            and e.disabled_by is None
            and (e.device_class or e.original_device_class) == "power"
            and e.entity_id not in self.points
        }

    @callback
    def _handle_foreign_change(self, event: Event) -> None:
        entity_id: str = event.data["entity_id"]
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if old is None or new is None:
            return
        now = dt_util.utcnow()
        if entity_id in self._loads or entity_id in self.points:
            before, after = watts(old), watts(new)
            if before is not None and after is not None and before != after:
                self._values.add(entity_id, now, before, after)
        elif {old.state, new.state} == {STATE_ON, STATE_OFF} or (
            old.state == new.state == STATE_ON and brightness_level(old) != brightness_level(new)
        ):
            self._foreign_events.append((now, entity_id))
        self._prune_foreign(now)

    def _prune_foreign(self, now: datetime) -> None:
        if self._moments:
            now = min(now, self._moments[0].events[0].ts)
        # A calibration step may wait for the meter much longer than usual
        keep = self.clean_window + 2 * self.measure_delay + CAL_METER_TIMEOUT + CAL_SETTLE
        cutoff = now - timedelta(seconds=keep)
        self._foreign_events = [e for e in self._foreign_events if e[0] > cutoff]
        self._values.prune(cutoff)

    def disturbance(
        self, members: set[str], first: datetime, last: datetime, delta: float
    ) -> str | None:
        """What spoilt a measurement of `delta` W, None if nothing did.

        Also counts what moved: something that moves with a device nearly
        every time belongs to it and is no disturbance.
        """
        now = dt_util.utcnow()
        devices = {d for e in members if (d := self._device_of(e)) is not None}
        found: dict[str, str] = {}
        for source in switches_near(self._foreign_events, first, last, self.clean_window):
            if self._device_of(source) not in devices:
                found[source] = f"{self.point_name(source)} switched"
        # The house meter reports late, so a load may have moved a bit earlier
        moved = self._values.moved(first - timedelta(seconds=self.measure_delay), now)
        for source, change in moved.items():
            if (
                source in self._loads
                and self._loads[source] not in devices
                and change >= load_threshold(delta)
            ):
                found[source] = f"{self.point_name(source)} moved by {change:.0f} W"
        stats = [self._get_or_create_stats(e) for e in members]
        for s in stats:
            s.add_companions(found)
        real = [text for src, text in found.items() if not any(s.is_companion(src) for s in stats)]
        return ", ".join(sorted(real)) or None

    def _read_from(self, entity_id: str) -> Location:
        """Points a device is read from; all phases while that is unknown."""
        return self.location_of(entity_id) or frozenset(self.power_sensors)

    def _unrest(self, members: set[str], first: datetime, delta: float) -> str | None:
        """The meter was already moving more than usual before the switch action.

        Looks only at the time before, never at the measured value itself:
        discarding small results would push the learned value up.
        """
        points = frozenset().union(*(self._read_from(e) for e in members))
        noise = self._noise.of(points)
        if noise is None:
            return None
        start = first - timedelta(seconds=self.measure_delay)
        change = abs(sum(self._values.change(p, start, first) for p in points))
        if change <= unrest_threshold(noise, delta):
            return None
        return f"the meter was already moving ({change:.0f} W) before the switch action"

    @callback
    def _sample_noise(self, now: datetime) -> None:
        """Once a minute: how far each point moved in one measure delay."""
        quiet_since = now - timedelta(seconds=self.clean_window + self.measure_delay)
        if self.calibrating or any(e.ts > quiet_since for e in self._recent_events) or any(
            ts > quiet_since for ts, _ in self._foreign_events
        ):
            return
        start = now - timedelta(seconds=self.measure_delay)
        for point in self.points:
            if self._read_sensor(point) is not None:
                self._noise.add(point, self._values.change(point, start, now))

    def noise_of(self, points: Iterable[str]) -> float | None:
        """Background noise in W, None until enough was seen."""
        return self._noise.of(points)

    def last_rejected(self, entity_id: str) -> str | None:
        """Why the last discarded measurement was discarded (since the start)."""
        return self._last_rejected.get(entity_id)

    def location_of(self, entity_id: str) -> Location | None:
        """Measuring point(s) a device's power is read from, None if unknown."""
        stats = self._stats.get(entity_id)
        if stats is None:
            return frozenset(self.points) if len(self.points) == 1 else None
        return stats.location(self.topology, POINT_MIN_VOTES, POINT_MIN_SHARE)

    def phases_of(self, entity_id: str) -> list[str] | None:
        """Mains sensors (phases) a device is on, None if unknown."""
        loc = self.location_of(entity_id)
        if loc is None:
            return None
        topo = self.topology
        phases: set[str] = set()
        for point in loc:
            if point in topo.mains:
                phases.add(point)
            elif topo.single_chain(point):
                phases.update(p for p in topo.ancestors(point) if p in topo.mains)
            else:
                return None  # a sub-meter on several phases: phase unknown
        return [p for p in topo.mains if p in phases] or None

    def point_name(self, point: str) -> str:
        """The sensor's name, as the user named it: no made-up L1, L2, ...

        Which phase a sensor is (A/B/C, L1/L2/L3, 1/2/3) is not known to
        WattHound; the order of the sensors in the options says nothing.
        """
        state = self.hass.states.get(point)
        return state.name if state is not None and state.name else point

    # ------------------------------------------------------------------
    # Power sensor reading
    # ------------------------------------------------------------------

    def _read_sensor(self, entity_id: str) -> Optional[float]:
        state = self.hass.states.get(entity_id)
        return None if state is None else watts(state)

    def _read_power(self) -> Optional[list[float]]:
        """Power per mains sensor in W; None if any of them has no value."""
        values = [self._read_sensor(s) for s in self.power_sensors]
        if not values or any(v is None for v in values):
            return None
        return values  # type: ignore[return-value]

    def recent_events(self) -> list[SwitchEvent]:
        """Switch and dim events of the last seconds, for dirty detection."""
        self._prune_recent_events(dt_util.utcnow())
        return list(self._recent_events)

    def read_points(self) -> Optional[dict[str, float]]:
        return self._read_points()

    def _read_points(self) -> Optional[dict[str, float]]:
        """Power per measuring point; None without the mains, sub-meters may miss."""
        mains = self._read_power()
        if mains is None:
            return None
        values = dict(zip(self.power_sensors, mains))
        for sub in self.sub_meters:
            if (value := self._read_sensor(sub)) is not None:
                values[sub] = value
        return values

    def read_sensor(self, sensor_id: str) -> float | None:
        """Value of one measuring point in W."""
        return self._read_sensor(sensor_id)

    def reports_kw(self, sensor_id: str) -> bool:
        state = self.hass.states.get(sensor_id)
        return state is not None and state.attributes.get("unit_of_measurement") == "kW"

    def house_power(self) -> Optional[float]:
        """Total power of all power sensors in W."""
        values = self._read_power()
        return None if values is None else sum(values)

    # ------------------------------------------------------------------
    # Learned power: own measurements first, then group measurements
    # ------------------------------------------------------------------

    def solution(self) -> dict[str, dict[int | None, Solved]]:
        """Power of devices only measured together with others (cached)."""
        if self._solution is None:
            min_samples = self.min_samples

            def known(entity_id: str, bucket: int | None) -> float | None:
                stats = self._stats.get(entity_id)
                if stats is None:
                    return None
                level = None if bucket is None else (bucket + 0.5) / BRIGHTNESS_BUCKETS
                return stats.power_at(level, min_samples)

            self._solution = solve(self._groups, known, min_samples)
        return self._solution

    def _group_power(self, entity_id: str, level: float | None) -> Optional[float]:
        values = self.solution().get(entity_id)
        if not values:
            return None
        by_level = {b: v.value for b, v in values.items() if b is not None}
        if level is not None and by_level:
            return interpolate(by_level, level)
        if None in values:
            return values[None].value
        return round(sum(v.value for v in values.values()) / len(values), 1)

    def power_at(self, entity_id: str, level: float | None) -> Optional[float]:
        """Learned power of a device at a brightness level (None: not dimmable)."""
        stats = self._stats.get(entity_id)
        own = None if stats is None else stats.power_at(level, self.min_samples)
        return own if own is not None else self._group_power(entity_id, level)

    def learned_power(self, entity_id: str) -> Optional[float]:
        """The device's power, whatever its brightness."""
        return self.power_at(entity_id, None)

    def source_of(self, entity_id: str) -> str | None:
        """Where the learned power comes from: measured, solved or estimated."""
        stats = self._stats.get(entity_id)
        if stats is not None and stats.estimated_power(self.min_samples) is not None:
            return SOURCE_MEASURED
        values = self.solution().get(entity_id)
        if not values:
            return None
        if all(v.source == SOURCE_SOLVED for v in values.values()):
            return SOURCE_SOLVED
        return SOURCE_ESTIMATED

    def confidence_of(self, entity_id: str) -> float:
        """0.0 – 1.0, for own measurements and solved values alike."""
        stats = self._stats.get(entity_id)
        if self.source_of(entity_id) in (SOURCE_SOLVED, SOURCE_ESTIMATED):
            return min(v.confidence for v in self.solution()[entity_id].values())
        if stats is None:
            return 0.0
        confidence = stats.confidence(self.min_samples)
        power = self.learned_power(entity_id)
        if power is None:
            return confidence
        return round(min(confidence, self.noise_cap(entity_id)), 3)

    def noise_cap(self, entity_id: str) -> float:
        """Highest confidence possible: a lamp smaller than the meter's own
        movement cannot be trusted. 1.0 without a learned power."""
        power = self.learned_power(entity_id)
        if power is None:
            return 1.0
        return noise_confidence(power, self._noise.of(self._read_from(entity_id)))

    def group_measurements(self, entity_id: str) -> int:
        return self._groups.members(entity_id)

    def synced_with(self, entity_id: str) -> list[str]:
        """Devices that usually switch in the same moment as this one."""
        stats = self._stats.get(entity_id)
        return [] if stats is None else stats.synced_with(SYNC_SHARE, SYNC_MIN_EVENTS)

    # ------------------------------------------------------------------
    # Groups: devices that switch together (see synced.py)
    # ------------------------------------------------------------------

    @callback
    def _update_groups(self) -> None:
        stats = {e: s for e, s in self._stats.items() if s.partners and self.is_tracked(e)}
        pairs = [(e, other) for e, s in stats.items() for other in s.partners if other in stats]
        if self.sync_groups.update(
            pairs, lambda a, b: stats[a].synced_share(b, SYNC_MIN_EVENTS)
        ):
            _LOGGER.debug("Groups: %s", self.sync_groups.groups)

    def group_identifier(self, number: int) -> str:
        """Identifier of the group's WattHound device, start of its unique ids.

        Not DOMAIN_...: those belong to single lights and switches.
        """
        return f"{self.entry_id}_group_{number}"

    def group_number(self, identifier: str) -> int | None:
        """The other way round; None if it is no group of this entry."""
        number = identifier.removeprefix(f"{self.entry_id}_group_")
        return int(number) if number != identifier and number.isdigit() else None

    def device_name(self, entity_id: str) -> str:
        state = self.hass.states.get(entity_id)
        return state.name if state is not None and state.name else entity_id

    def group_name(self, number: int) -> str:
        """Name of the group's device, also if the user renamed it."""
        device = dr.async_get(self.hass).async_get_device(
            identifiers={(DOMAIN, self.group_identifier(number))}
        )
        if device is not None and (name := device.name_by_user or device.name):
            return name
        return ", ".join(self.device_name(e) for e in self.sync_groups.groups.get(number, []))

    def group_power(self, number: int) -> float | None:
        """Learned power of all members, None while one is not learned."""
        powers = [self.learned_power(e) for e in self.sync_groups.groups.get(number, [])]
        if not powers or any(p is None for p in powers):
            return None
        return round(sum(powers), 1)

    def group_check(self, members: Iterable[str]) -> tuple[float, float] | None:
        """(measured together, sum of the single values) of these devices.

        Only if every one was measured alone: a value calculated from the
        group would always fit. Same brightness ranges on both sides.
        """
        members = sorted(members)
        best: tuple[int, float, float] | None = None
        for eq in self._groups.equations.values():
            terms = eq["terms"]
            values = eq["values"]
            if (
                sorted(t[0] for t in terms) != members
                or len({t[1] for t in terms}) != 1
                or len(values) < self.min_samples
                or (best is not None and len(values) <= best[0])
            ):
                continue
            single = [
                stats.power_at(
                    None if b is None else (b + 0.5) / BRIGHTNESS_BUCKETS, self.min_samples
                ) if (stats := self._stats.get(e)) else None
                for e, _, b in terms
            ]
            if any(p is None for p in single):
                continue
            together = DeviceStats(entity_id="").trimmed_mean(values)
            if together is not None:
                best = (len(values), together, sum(single))
        return None if best is None else (round(best[1], 1), round(best[2], 1))

    def explained_power(self) -> float:
        """Sum of the learned power of all tracked devices that are on now."""
        return sum((power for _, power in self.running_loads()), 0.0)

    def running_loads(self) -> list[tuple[str, float]]:
        """Tracked devices that are on now, with their learned power."""
        return [
            (entity_id, power) for entity_id in self._on_since
            if (power := self.power_at(entity_id, self._levels.get(entity_id)))
        ]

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
        power = self.power_at(entity_id, level)
        if power is not None and self.confidence_of(entity_id) < self.energy_min_confidence:
            power = None  # not sure enough yet: no energy, only on-time
        stats.add_usage((now - start).total_seconds(), power)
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
        self._refresh_loads()
        self._sample_noise(now)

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

    def room_lights(self) -> list[str]:
        """Lights that tell whether someone is up.

        Also those that are not learned because they measure themselves, but
        no groups, no indicator lights and nothing the user excluded.
        """
        result = []
        for state in self.hass.states.async_all("light"):
            entry = self._ent_reg.async_get(state.entity_id)
            if (
                state.entity_id not in self.excluded_entities
                and not is_group_state(state)
                and (entry is None or (entry.entity_category is None and entry.hidden_by is None))
            ):
                result.append(state.entity_id)
        return sorted(result)

    def merge_history(
        self, learned: dict[str, DeviceStats], start: datetime,
        groups: GroupStore | None = None,
    ) -> None:
        """Add what was learned from history in front of the live data.

        History is older than every live measurement, so it goes first in the
        rolling window and is the first to drop out. Only power is learned:
        on-time and energy are not touched, so the Energy Dashboard gets no
        jump in the hour of the run.
        """
        for entity_id, hist in learned.items():
            stats = self._get_or_create_stats(entity_id)
            stats.on_deltas[:0] = hist.on_deltas
            stats.off_deltas[:0] = hist.off_deltas
            for bucket, values in hist.level_deltas.items():
                stats.level_deltas.setdefault(bucket, [])[:0] = values
            stats.merge_points(hist)
            stats.dirty_count += hist.dirty_count
            stats.group_count += hist.group_count
            stats.switch_count += hist.switch_count
            for other, n in hist.partners.items():
                stats.partners[other] = stats.partners.get(other, 0) + n
            stats.fade_partners()
            if stats.last_clean_ts is None:
                stats.last_clean_ts = hist.last_clean_ts
            stats.trim()
        if groups is not None:
            self._groups.prepend(groups)
        self._solution = None
        self._update_groups()
        self.history_start = min(self.history_start, start)
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)
        self._notify_listeners()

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
        if data:
            self._noise.load(data.get("noise"), self.points)
        if data and isinstance(data.get("timing"), dict):
            self.timing_suggestion = data["timing"]
        if data:
            try:
                self._groups = GroupStore.from_list(data.get("groups"), self.max_samples)
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("Could not restore group measurements: %s", exc)
            try:
                self.sync_groups = SyncGroups.from_dict(data.get("sync_groups"))
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("Could not restore the synced groups: %s", exc)
            self.suggestion_state = dict(data.get("suggestion") or {})
        _LOGGER.debug("Loaded %d device stats from storage", len(self._stats))

    def learned_entities(self) -> list[str]:
        """Everything with learned data, also what is no longer tracked."""
        return sorted(self._stats)

    @callback
    def learned_data(self) -> dict:
        """All learned values as they are stored, for the diagnostics."""
        return self._data_to_save()

    async def async_save(self) -> None:
        """Write the learned data now."""
        await self._store.async_save(self._data_to_save())

    @callback
    def async_schedule_save(self) -> None:
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)

    @callback
    def _data_to_save(self) -> dict:
        return {
            "devices": [s.to_dict() for s in self._stats.values()],
            "groups": self._groups.to_list(),
            "history_start": self.history_start.isoformat(),
            "timing": self.timing_suggestion,
            "noise": self._noise.to_dict(),
            "sync_groups": self.sync_groups.to_dict(),
            "suggestion": self.suggestion_state,
        }
