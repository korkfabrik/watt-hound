"""
Suggests a calibration where everyday use is not enough.

A device is suggested if it is enabled for calibration, has switched often
enough to be known and still has a low confidence, unless it is too small for
the meter's own movement: calibrating would not help then. After a calibration
it is left alone for a while, even if the run brought little.

Only the attribute `calibration_suggested` and at most one notification a week
come from this, and only if there is something new. Nothing is started, and no
event is fired that an automation could start something with.
"""
from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from homeassistant.components import persistent_notification
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_change
from homeassistant.util import dt as dt_util

from .const import (
    AGE_FULL_DAYS,
    DOMAIN,
    SOURCE_ESTIMATED,
    SOURCE_SOLVED,
    SUGGEST_CONFIDENCE,
    SUGGEST_EVERY_DAYS,
    SUGGEST_HOUR,
    SUGGEST_MIN_SWITCHES,
    SUGGEST_QUIET_DAYS,
)
from .naming import button_name

if TYPE_CHECKING:
    from .coordinator import PowerLearnerCoordinator

NOTIFICATION_ID = f"{DOMAIN}_calibration_suggested"


def _days_since(iso: str | None) -> float | None:
    ts = dt_util.parse_datetime(iso) if iso else None
    return None if ts is None else (dt_util.utcnow() - ts).total_seconds() / 86400


class CalibrationAdvisor:
    """Which devices a calibration would help."""

    def __init__(self, hass: HomeAssistant, coordinator: PowerLearnerCoordinator) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self._unsub: CALLBACK_TYPE | None = None

    @callback
    def async_setup(self) -> None:
        self._unsub = async_track_time_change(
            self.hass, self._check, hour=SUGGEST_HOUR, minute=0, second=0
        )

    @callback
    def async_unload(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    def reason(self, entity_id: str) -> str | None:
        """Why this device should be calibrated, None if it should not."""
        c = self.coordinator
        stats = c.get_stats(entity_id)
        if (
            stats is None
            or stats.switch_count < SUGGEST_MIN_SWITCHES
            or not c.calibration.enabled(entity_id)
            or c.confidence_of(entity_id) >= SUGGEST_CONFIDENCE
            or c.noise_cap(entity_id) < SUGGEST_CONFIDENCE
        ):
            return None
        calibrated = _days_since(stats.calibrated_ts)
        if calibrated is not None and calibrated < SUGGEST_QUIET_DAYS:
            return None
        source = c.source_of(entity_id)
        if source is None:
            return "no learned value yet"
        if source == SOURCE_ESTIMATED:
            return "never switched alone, only the sum of the group is known"
        if source == SOURCE_SOLVED:
            return "only calculated from measurements of the group"
        age = _days_since(stats.last_clean_ts)
        if age is not None and age > AGE_FULL_DAYS:
            return f"last measured {round(age)} days ago"
        return "few or differing measurements"

    def suggestions(self) -> dict[str, str]:
        reasons = {e: self.reason(e) for e in self.coordinator.all_tracked_entities()}
        return {e: why for e, why in reasons.items() if why is not None}

    @callback
    def _check(self, _now: datetime) -> None:
        """Once a day: tell about new suggestions, at most once a week."""
        suggested = self.suggestions()
        state = self.coordinator.suggestion_state
        told = set(state.get("told") or []) & suggested.keys()
        # Whole days: the check itself may run a moment earlier than last time
        last = _days_since(state.get("last"))
        if suggested.keys() - told and (last is None or round(last) >= SUGGEST_EVERY_DAYS):
            self._notify(suggested)
            told = set(suggested)
            state["last"] = dt_util.utcnow().isoformat()
        if sorted(told) != (state.get("told") or []):
            state["told"] = sorted(told)
            self.coordinator.async_schedule_save()

    def _notify(self, suggested: dict[str, str]) -> None:
        name = self.coordinator.device_name
        lines: dict[str, list[str]] = {}  # device with the button → its lights
        for entity_id, why in suggested.items():
            number = self.coordinator.sync_groups.group_of(entity_id)
            button = name(entity_id) if number is None else self.coordinator.group_name(number)
            lines.setdefault(button, []).append(f"{name(entity_id)}: {why}")
        calibrate = button_name(self.hass, "calibrate")
        text = "\n".join(
            f"- *{calibrate}* on **{button}** ({'; '.join(lights)})"
            for button, lights in lines.items()
        )
        persistent_notification.async_create(
            self.hass,
            "WattHound is not sure about the power of these devices. A calibration "
            f"would help:\n\n{text}\n\nNothing is switched until you press the button and "
            "confirm the plan.",
            "WattHound: calibration suggested",
            NOTIFICATION_ID,
        )
