"""Diagnostics download: everything WattHound has learned, for support.

Reads only. For the WattHound device and the integration: all of it. For the
device of a light, a switch or a group: that part.

There are no credentials in it, but entity IDs, names, on-times and the times
of the nights; the README says so.
"""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntry

from .const import DOMAIN
from .coordinator import PowerLearnerCoordinator
from .statistics import bucket_label


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Everything learned."""
    result: dict[str, Any] = {"config": {**entry.data, **entry.options}}
    c: PowerLearnerCoordinator | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if c is None:
        return {**result, "loaded": False}
    data = c.learned_data()
    stored = {d["entity_id"]: d for d in data["devices"]}
    entities = sorted({*c.learned_entities(), *c.all_tracked_entities()})
    return {
        **result,
        "loaded": True,
        "history_start": data["history_start"],
        "timing": data["timing"],
        "calibration_suggestion": data["suggestion"],
        "house": {"power": c.house_power(), "explained_power": round(c.explained_power(), 1)},
        "measuring_points": _points(c),
        "noise_samples": data["noise"],
        "devices": {e: _device(c, e, stored.get(e)) for e in entities},
        "groups": {n: _group(c, n) for n in c.sync_groups.groups},
        "synced_pairs": data["sync_groups"]["pairs"],
        "group_measurements": data["groups"],
        "base_load": c.watchdog.base,
        "usual_night_consumption": c.watchdog.usual_consumption,
        "nights": c.watchdog.learned_data(),
    }


async def async_get_device_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry, device: DeviceEntry
) -> dict[str, Any]:
    """What was learned for one WattHound device."""
    c: PowerLearnerCoordinator | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    identifier = next((i[1] for i in device.identifiers if i[0] == DOMAIN), None)
    if c is None or identifier is None or identifier == entry.entry_id:
        return await async_get_config_entry_diagnostics(hass, entry)

    result: dict[str, Any] = {}
    members = [identifier]
    if (number := c.group_number(identifier)) is not None:
        members = c.sync_groups.groups.get(number, [])
        result["group"] = _group(c, number)
    data = c.learned_data()
    stored = {d["entity_id"]: d for d in data["devices"]}
    return {
        **result,
        "measuring_points": _points(c),
        "devices": {e: _device(c, e, stored.get(e)) for e in members},
        "group_measurements": [
            eq for eq in data["groups"] if any(t[0] in members for t in eq["terms"])
        ],
    }


@callback
def _points(c: PowerLearnerCoordinator) -> dict[str, Any]:
    return {
        p: {
            "name": c.point_name(p),
            "power": c.read_sensor(p),
            "hangs_off": c.topology.parents(p),
            "background_noise": c.noise_of([p]),
        }
        for p in c.points
    }


@callback
def _device(
    c: PowerLearnerCoordinator, entity_id: str, stored: dict[str, Any] | None
) -> dict[str, Any]:
    """The values the sensors show, and the measurements behind them."""
    stats = c.get_stats(entity_id)
    location = c.location_of(entity_id)
    return {
        "name": c.device_name(entity_id),
        "tracked": c.is_tracked(entity_id),
        "is_on": c.is_on(entity_id),
        "learned_power": c.learned_power(entity_id),
        "power_by_brightness": {} if stats is None else stats.power_by_brightness(c.min_samples),
        "source": c.source_of(entity_id),
        "confidence": c.confidence_of(entity_id),
        "highest_possible_confidence": c.noise_cap(entity_id),
        "measuring_points": None if location is None else sorted(location),
        "synced_with": c.synced_with(entity_id),
        "calibration_suggested": c.advisor.reason(entity_id),
        "last_rejected": c.last_rejected(entity_id),
        "reference_sensor": c.reference_sensor(entity_id),
        "accuracy": None if stats is None else stats.accuracy(),
        # Calculated from group measurements, per brightness range
        "solved": {
            "all" if bucket is None else bucket_label(bucket): {
                "power": value.value,
                "source": value.source,
                "group_measurements": value.samples,
                "confidence": value.confidence,
            }
            for bucket, value in c.solution().get(entity_id, {}).items()
        },
        "stored": stored,
    }


@callback
def _group(c: PowerLearnerCoordinator, number: int) -> dict[str, Any]:
    members = c.sync_groups.groups.get(number, [])
    check = c.group_check(members) if members else None
    return {
        "name": c.group_name(number),
        "members": members,
        "power": c.group_power(number),
        "measured_together": None if check is None else check[0],
        "sum_of_single_values": None if check is None else check[1],
    }
