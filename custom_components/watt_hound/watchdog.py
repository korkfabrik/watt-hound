"""
Base load watchdog: notices loads left running that have no switch in HA.

Looks at the consumption WattHound cannot explain (house power minus the
learned devices that are on), once a minute, and only at night:

  * Base load: every night the low value (10 % quantile) of the last three
    hours; the base load is the median of the last nights.
  * Left running: the low value of the last hour is well above the base load.
    Compressors (fridge, freezer) fall back to the base load in their pauses
    and so never trigger, a heater running through does.
  * Morning: a summary of the night. Nothing is reported during the night,
    except by the binary sensor and an event.
  * Evening: a hint if the house uses clearly more than usual at that time.

Observes only. Texts are German if Home Assistant is, else English.
"""
from __future__ import annotations

import logging
import math
import statistics
from collections.abc import Callable, Iterable
from datetime import date, datetime, time, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.const import STATE_ON
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_WATCHDOG,
    CONF_WD_DURATION,
    CONF_WD_ENABLED,
    CONF_WD_EVENING,
    CONF_WD_MORNING,
    CONF_WD_NIGHT_END,
    CONF_WD_NIGHT_START,
    CONF_WD_THRESHOLD,
    DOMAIN,
    EVENT_BASE_LOAD_HIGH,
    EVENT_EVENING_HIGH,
    EVENT_NIGHT_SUMMARY,
    STORAGE_VERSION,
    WD_COVERAGE,
    WD_DEFAULTS,
    WD_END_SHARE,
    WD_EVENING_MINUTES,
    WD_EVENING_QUANTILE,
    WD_EVENINGS,
    WD_LEARN_MINUTES,
    WD_LOW_QUANTILE,
    WD_MIN_EVENINGS,
    WD_MIN_NIGHTS,
    WD_NIGHTS,
    WD_POINT_SHARE,
    WD_STALE_MINUTES,
)
from .history import _fetch, _level, _Series
from .measure import Location, Topology

if TYPE_CHECKING:
    from .coordinator import PowerLearnerCoordinator

_LOGGER = logging.getLogger(__name__)

TOTAL = "total"  # key of the whole house, next to the measuring points
MINUTE = timedelta(minutes=1)
SUMMARY_MAX_AGE = timedelta(hours=6)  # an older summary is not worth sending

Values = dict[str, float]  # W for TOTAL and each measuring point
Load = tuple[Location | None, float]


# ----------------------------------------------------------------------
# Pure helpers
# ----------------------------------------------------------------------


def settings(config: dict[str, Any]) -> dict[str, Any]:
    return {**WD_DEFAULTS, **(config.get(CONF_WATCHDOG) or {})}


def quantile(values: Iterable[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[max(math.ceil(q * len(ordered)) - 1, 0)]


def split(raw: dict[str, float | None], topo: Topology, loads: Iterable[Load]) -> Values | None:
    """Consumption without `loads`, for the house and each measuring point.

    None if a mains sensor has no value. A load on several points counts in
    equal parts; one whose place is unknown is only taken off the house.
    """
    good = {p: v for p, v in raw.items() if v is not None and math.isfinite(v)}
    if not topo.mains or any(p not in good for p in topo.mains):
        return None
    out = {TOTAL: topo.total(good), **good}
    for location, power in loads:
        out[TOTAL] -= power
        for p in good if location else ():
            out[p] -= power * sum(topo.under(q, p) for q in location) / len(location)
    return out


def reduce_samples(
    samples: list[Values], minutes: float, pick: Callable[[list[float]], float]
) -> Values | None:
    """One value per key; None (or no such point) if too many minutes are missing."""
    need = max(WD_COVERAGE * minutes, 1)
    if len(samples) < need:
        return None
    columns = {k: [s[k] for s in samples if k in s] for s in samples for k in s}
    return {k: round(pick(v), 1) for k, v in columns.items() if len(v) >= need}


def low(values: list[float]) -> float:
    return quantile(values, WD_LOW_QUANTILE)


def usual(days: list[dict[str, Any]], minimum: int) -> Values | None:
    """Median per key over the stored days, None until there are enough."""
    if len(days) < minimum:
        return None
    keys = {k for d in days for k in d["values"]}
    columns = {k: [d["values"][k] for d in days if k in d["values"]] for k in keys}
    return {k: statistics.median(v) for k, v in columns.items() if len(v) >= minimum}


def where(now: Values, base: Values, topo: Topology) -> list[str]:
    """Deepest point that shows most of the excess, empty if it is not clear."""
    if len(topo.points) < 2:
        return []
    need = WD_POINT_SHARE * (now[TOTAL] - base[TOTAL])
    seen = [p for p in topo.points if p in now and p in base and now[p] - base[p] >= need]
    return sorted(topo.deepest(seen))


def _parse(value: Any, fallback: str) -> time:
    return dt_util.parse_time(str(value)) or dt_util.parse_time(fallback)


def _at(day: date, at: time) -> datetime:
    """Local clock time as UTC, so differences are right when the clocks change."""
    return dt_util.as_utc(datetime.combine(day, at, tzinfo=dt_util.get_default_time_zone()))


def _iso(value: str) -> datetime:
    return dt_util.parse_datetime(value)


def _clock(value: str) -> str:
    return dt_util.as_local(_iso(value)).strftime("%H:%M")


class _States:
    """Recorded on/off state and brightness of one device."""

    def __init__(self, entity_id: str, states: list[dict[str, Any]]) -> None:
        self._series = _Series([{"s": i, "lu": s["lu"]} for i, s in enumerate(states)], 1.0)
        self._states = states
        self._entity_id = entity_id

    def on_level(self, ts: datetime) -> tuple[bool, float | None]:
        i = self._series.at(ts)
        if i is None or self._states[int(i)].get("s") != STATE_ON:
            return False, None
        return True, _level(self._states[int(i)], self._entity_id)


# ----------------------------------------------------------------------
# Watchdog
# ----------------------------------------------------------------------


class Watchdog:
    """One per config entry."""

    def __init__(
        self, hass: HomeAssistant, entry_id: str, coordinator: PowerLearnerCoordinator
    ) -> None:
        self.hass = hass
        self.coordinator = coordinator
        cfg = settings(coordinator.config)
        self.enabled = bool(cfg[CONF_WD_ENABLED])
        self.threshold = float(cfg[CONF_WD_THRESHOLD])
        self.duration = int(cfg[CONF_WD_DURATION])
        self._start, self._end, self._morning, self._evening = (
            _parse(cfg[key], WD_DEFAULTS[key])
            for key in (CONF_WD_NIGHT_START, CONF_WD_NIGHT_END, CONF_WD_MORNING, CONF_WD_EVENING)
        )
        self._store: Store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.watchdog.{entry_id}")
        self._unsub: CALLBACK_TYPE | None = None
        self._callbacks: set[Callable[[], None]] = set()
        # Finished days, oldest first: {"date", "values"}
        self._nights: list[dict[str, Any]] = []
        self._evenings: list[dict[str, Any]] = []
        self._history_done = False
        # The running night: {"start", "end", "learn": [Values], "episodes": [...]}
        self._night: dict[str, Any] | None = None
        self._summary: dict[str, Any] | None = None  # finished night, not reported yet
        self._last_hour: list[tuple[datetime, Values]] = []
        self._evening_samples: list[Values] = []

    async def async_setup(self) -> None:
        if not self.enabled:
            return
        data = await self._store.async_load() or {}
        self._nights = data.get("nights") or []
        self._evenings = data.get("evenings") or []
        self._history_done = bool(data.get("history_done"))
        self._night = data.get("night")
        self._summary = data.get("summary")
        self._unsub = async_track_time_interval(
            self.hass, self._tick, MINUTE, name=f"{DOMAIN} watchdog"
        )

    async def async_unload(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
            await self._store.async_save(self._data())

    def _data(self) -> dict[str, Any]:
        return {
            "nights": self._nights,
            "evenings": self._evenings,
            "history_done": self._history_done,
            "night": self._night,
            "summary": self._summary,
        }

    @callback
    def _changed(self) -> None:
        self._store.async_delay_save(self._data, 30)
        for cb in list(self._callbacks):
            cb()

    def register_callback(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._callbacks.add(cb)
        return lambda: self._callbacks.discard(cb)

    # ------------------------------------------------------------------
    # For the entities
    # ------------------------------------------------------------------

    @property
    def base(self) -> Values | None:
        """Usual low value at night, None until enough nights are known."""
        return usual(self._nights, WD_MIN_NIGHTS)

    @property
    def nights(self) -> list[dict[str, Any]]:
        return self._nights

    @property
    def episode(self) -> dict[str, Any] | None:
        """The load that is left running right now."""
        episodes = self._night["episodes"] if self._night else []
        return episodes[-1] if episodes and episodes[-1]["end"] is None else None

    def names(self, points: list[str]) -> str:
        return ", ".join(self.coordinator.point_name(p) for p in points)

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    def _read(self, now: datetime, *, unexplained: bool) -> Values | None:
        co = self.coordinator
        if co.calibrating:
            return None
        reported = [s.last_reported for p in co.power_sensors if (s := self.hass.states.get(p))]
        if not reported or now - max(reported) > timedelta(minutes=WD_STALE_MINUTES):
            return None  # the meter is stuck
        raw = {p: co.read_sensor(p) for p in co.points}
        loads = [(co.location_of(e), p) for e, p in co.running_loads()] if unexplained else []
        return split(raw, co.topology, loads)

    # ------------------------------------------------------------------
    # Every minute
    # ------------------------------------------------------------------

    def _night_at(self, now: datetime) -> tuple[datetime, datetime] | None:
        """Start and end of the night `now` is in."""
        today = dt_util.as_local(now).date()
        for day in (today - timedelta(days=1), today):
            start, end = self._night_from(day)
            if start <= now < end:
                return start, end
        return None

    def _night_from(self, day: date) -> tuple[datetime, datetime]:
        over = self._end <= self._start
        return _at(day, self._start), _at(day + timedelta(days=1) if over else day, self._end)

    @staticmethod
    def _learn_from(start: datetime, end: datetime) -> datetime:
        return max(start, end - timedelta(minutes=WD_LEARN_MINUTES))

    @callback
    def _tick(self, _now: datetime | None = None) -> None:
        now = dt_util.utcnow()
        bounds = self._night_at(now)
        if self._night is not None and (bounds is None or _iso(self._night["end"]) != bounds[1]):
            self._close_night()
        if bounds is not None:
            self._watch(now, *bounds)
        self._report_morning(now)
        self._watch_evening(now)

    def _watch(self, now: datetime, start: datetime, end: datetime) -> None:
        if self._night is None:
            self._night = {
                "start": start.isoformat(), "end": end.isoformat(), "learn": [], "episodes": [],
            }
            self._last_hour = []
        values = self._read(now, unexplained=True)
        cutoff = now - timedelta(minutes=self.duration)
        self._last_hour = [s for s in self._last_hour if s[0] > cutoff]
        if values is None:
            return
        self._last_hour.append((now, values))
        if now >= self._learn_from(start, end):
            learn = self._night["learn"]
            learn.append({k: round(v, 1) for k, v in values.items()})
            if len(learn) % 15 == 0:
                self._store.async_delay_save(self._data, 30)
        self._judge(now)

    def _judge(self, now: datetime) -> None:
        """Compare the low value of the last hour with the base load."""
        base = self.base
        current = reduce_samples([v for _, v in self._last_hour], self.duration, low)
        if base is None or current is None:
            return
        excess = current[TOTAL] - base[TOTAL]
        episode = self.episode
        if episode is not None:
            if excess >= WD_END_SHARE * self.threshold:
                episode["excess"] = max(episode["excess"], round(excess))
                episode["points"] = where(current, base, self.coordinator.topology) or episode["points"]
                return
            # The low value drops once a tenth of the hour is low again
            ended = now - timedelta(minutes=WD_LOW_QUANTILE * self.duration)
            episode["end"] = ended.isoformat()
            self._changed()
        elif excess >= self.threshold:
            episode = {
                "start": next(
                    ts for ts, v in self._last_hour
                    if v[TOTAL] - base[TOTAL] >= self.threshold
                ).isoformat(),
                "end": None,
                "excess": round(excess),
                "points": where(current, base, self.coordinator.topology),
            }
            self._night["episodes"].append(episode)
            self.hass.bus.async_fire(EVENT_BASE_LOAD_HIGH, {
                "excess_power": episode["excess"],
                "base_load": round(base[TOTAL]),
                "measuring_point": self.names(episode["points"]) or None,
                "since": episode["start"],
            })
            self._changed()

    def _close_night(self) -> None:
        """The night is over: learn from it and keep it for the summary."""
        night, self._night, self._last_hour = self._night, None, []
        start, end = _iso(night["start"]), _iso(night["end"])
        base = self.base
        for episode in night["episodes"]:
            episode["through"] = episode["end"] is None
            episode["end"] = episode["end"] or night["end"]
        minutes = (end - self._learn_from(start, end)) / MINUTE
        values = reduce_samples(night["learn"], minutes, low)
        day = dt_util.as_local(end).date().isoformat()
        if values is not None:
            self._add(self._nights, day, values, WD_NIGHTS)
        if base is not None:
            self._summary = {
                "end": night["end"],
                "base": base[TOTAL],
                "low": None if values is None else values[TOTAL],
                "episodes": night["episodes"],
            }
        self._changed()

    @staticmethod
    def _add(days: list[dict[str, Any]], day: str, values: Values, keep: int) -> None:
        days[:] = [d for d in days if d["date"] != day] + [{"date": day, "values": values}]
        days.sort(key=lambda d: d["date"])
        del days[:-keep]

    # ------------------------------------------------------------------
    # Morning and evening
    # ------------------------------------------------------------------

    def _report_morning(self, now: datetime) -> None:
        if self._summary is None:
            return
        end = _iso(self._summary["end"])
        day = dt_util.as_local(end).date()
        due = _at(day, self._morning)
        if due < end:
            due = _at(day + timedelta(days=1), self._morning)
        if now < due:
            return
        summary, self._summary = self._summary, None
        self._changed()
        if now - due > SUMMARY_MAX_AGE:
            return  # Home Assistant was off
        message = self._morning_text(summary)
        self._notify(EVENT_NIGHT_SUMMARY, message, {
            "normal": not summary["episodes"] and summary["low"] is not None,
            "base_load": round(summary["base"]),
            "night_low": None if summary["low"] is None else round(summary["low"]),
            "episodes": [
                {
                    "start": e["start"], "end": e["end"], "excess_power": e["excess"],
                    "measuring_point": self.names(e["points"]) or None,
                }
                for e in summary["episodes"]
            ],
        })

    def _watch_evening(self, now: datetime) -> None:
        day = dt_util.as_local(now).date()
        due = _at(day, self._evening)
        if due <= now and self._evening_samples:
            samples, self._evening_samples = self._evening_samples, []
            if now - due < timedelta(minutes=WD_EVENING_MINUTES):
                self._judge_evening(day, samples)
        # Shortly after midnight the window belongs to the day before
        for at in (due, _at(day + timedelta(days=1), self._evening)):
            if at - timedelta(minutes=WD_EVENING_MINUTES) <= now < at:
                if (values := self._read(now, unexplained=False)) is not None:
                    self._evening_samples.append(values)

    def _judge_evening(self, day: date, samples: list[Values]) -> None:
        current = reduce_samples(samples, WD_EVENING_MINUTES, statistics.median)
        if current is None:
            return
        typical = usual(self._evenings, WD_MIN_EVENINGS)
        past = [d["values"][TOTAL] for d in self._evenings]
        self._add(self._evenings, day.isoformat(), current, WD_EVENINGS)
        self._changed()
        if (
            typical is None
            or current[TOTAL] - typical[TOTAL] < self.threshold
            or current[TOTAL] <= quantile(past, WD_EVENING_QUANTILE)
        ):
            return
        points = where(current, typical, self.coordinator.topology)
        self._notify(EVENT_EVENING_HIGH, self._evening_text(current, typical, points), {
            "power": round(current[TOTAL]),
            "usual_power": round(typical[TOTAL]),
            "measuring_point": self.names(points) or None,
        })

    def _notify(self, event: str, message: str, data: dict[str, Any]) -> None:
        self.hass.bus.async_fire(event, {**data, "message": message})
        persistent_notification.async_create(
            self.hass, message, "WattHound", f"{DOMAIN}_watchdog"
        )

    @property
    def _german(self) -> bool:
        return (self.hass.config.language or "").startswith("de")

    def _morning_text(self, summary: dict[str, Any]) -> str:
        de, base = self._german, round(summary["base"])
        lines = []
        for e in summary["episodes"]:
            at = self.names(e["points"])
            start, end = _clock(e["start"]), _clock(e["end"])
            if de:
                line = f"Etwa {e['excess']} W über der Grundlast von {start} bis {end} Uhr"
                line += f", an {at}" if at else ""
                line += ". Am Ende der Nacht lief es noch." if e["through"] else "."
            else:
                line = f"About {e['excess']} W above the base load from {start} to {end}"
                line += f", on {at}" if at else ""
                line += ". It was still running at the end of the night." if e["through"] else "."
            lines.append(line)
        if lines:
            head = "Heute Nacht lief etwas durch." if de else "Something was left running last night."
            tail = f"Grundlast sonst: {base} W." if de else f"Usual base load: {base} W."
            return "\n\n".join([head, *lines, tail])
        if summary["low"] is None:
            return (
                "Die Nacht lässt sich nicht beurteilen: Es fehlten zu viele Messwerte." if de
                else "No verdict on last night: too many meter values were missing."
            )
        value = round(summary["low"])
        return (
            f"Die Nacht war normal. Grundlast {value} W, üblich sind {base} W." if de
            else f"The night was normal. Base load {value} W, usual is {base} W."
        )

    def _evening_text(self, current: Values, typical: Values, points: list[str]) -> str:
        de, at = self._german, self.names(points)
        power, normal = round(current[TOTAL]), round(typical[TOTAL])
        if de:
            text = f"Der Verbrauch ist gerade hoch: {power} W, um diese Zeit sonst etwa {normal} W."
            text += f" Das meiste davon an {at}." if at else ""
        else:
            text = f"Consumption is high right now: {power} W, usually about {normal} W at this time."
            text += f" Most of it on {at}." if at else ""
        running = sorted(self.coordinator.running_loads(), key=lambda x: -x[1])[:3]
        if running:
            names = ", ".join(
                f"{s.name if (s := self.hass.states.get(e)) else e} ({p:.0f} W)" for e, p in running
            )
            text += f"\n\nEingeschaltet: {names}." if de else f"\n\nSwitched on: {names}."
        return text

    # ------------------------------------------------------------------
    # Start from the recorder history
    # ------------------------------------------------------------------

    async def async_learn_from_history(self) -> None:
        """Once: past nights and evenings the recorder still has (read only)."""
        if not self.enabled or self._history_done:
            return
        if "recorder" in self.hass.config.components:
            now = dt_util.utcnow()
            today = dt_util.as_local(now).date()
            for back in range(max(WD_NIGHTS, WD_EVENINGS), 0, -1):
                day = today - timedelta(days=back)
                start, end = self._night_from(day)
                if back <= WD_NIGHTS and end <= now:
                    await self._replay(
                        self._nights, dt_util.as_local(end).date(), self._learn_from(start, end),
                        end, low, WD_NIGHTS, unexplained=True,
                    )
                end = _at(day, self._evening)
                await self._replay(
                    self._evenings, day, end - timedelta(minutes=WD_EVENING_MINUTES),
                    end, statistics.median, WD_EVENINGS, unexplained=False,
                )
            _LOGGER.info(
                "WattHound watchdog: %d nights and %d evenings known",
                len(self._nights), len(self._evenings),
            )
        self._history_done = True
        self._changed()

    async def _replay(
        self, days: list[dict[str, Any]], day: date, start: datetime, end: datetime,
        pick: Callable[[list[float]], float], keep: int, *, unexplained: bool,
    ) -> None:
        from homeassistant.components.recorder import get_instance

        if any(d["date"] == day.isoformat() for d in days):
            return  # seen live
        co = self.coordinator
        recorder = get_instance(self.hass)
        history = await recorder.async_add_executor_job(
            partial(_fetch, self.hass, start, end, co.points, attributes=False)
        )
        if not all(history.get(p) for p in co.power_sensors):
            return
        meters = {
            p: _Series(history.get(p, []), 1000.0 if co.reports_kw(p) else 1.0) for p in co.points
        }
        devices: dict[str, _States] = {}
        learned = [e for e in co.all_tracked_entities() if co.learned_power(e) is not None]
        if unexplained and learned:
            switched = await recorder.async_add_executor_job(
                partial(_fetch, self.hass, start, end, learned, attributes=True)
            )
            devices = {e: _States(e, states) for e, states in switched.items()}
        samples = []
        for minute in range(int((end - start) / MINUTE)):
            ts = start + minute * MINUTE
            loads: list[Load] = []
            for entity_id, states in devices.items():
                on, level = states.on_level(ts)
                if on and (power := co.power_at(entity_id, level)):
                    loads.append((co.location_of(entity_id), power))
            if (v := split({p: s.at(ts) for p, s in meters.items()}, co.topology, loads)) is not None:
                samples.append(v)
        if (values := reduce_samples(samples, (end - start) / MINUTE, pick)) is not None:
            self._add(days, day.isoformat(), values, keep)
