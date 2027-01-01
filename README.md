# WattHound

![WattHound – learns what each light and switch draws, from the house meter you already have](https://raw.githubusercontent.com/korkfabrik/watt-hound/main/docs/banner.png)

A Home Assistant custom integration that **automatically learns the power consumption** of your lights and switches by watching a whole-house power meter and correlating it with switch events.

No manual configuration per device. No fixed profiles. It learns from your actual wiring.

---

## How it works

1. When a light or switch changes state, the integration records the power reading from your meter.
2. After a configurable delay (default 4 s), it reads the power again and computes the delta.
3. If no other devices switched within the **clean window**, the measurement is stored as a clean sample.
4. A Bayesian-inspired rolling estimator computes the best estimate from the clean samples.
5. Once enough clean samples exist, the device's power, energy and on-time sensors have values, ready for the Energy Dashboard.

### Dirty detection

If two devices switch a few seconds apart, within the clean window of each other, both measurements are marked **dirty** and discarded. This prevents overlap contamination. Over time, every device will accumulate enough clean measurements.

Devices that switch in the **same moment** are different: see [Synced lights](#synced-lights).

Loads that WattHound does not learn are watched too:

- **Untracked lights and switches** (e.g. excluded ones) spoil a measurement when they switch within the clean window. Switches of integrations you did not select, config switches and hidden entities do not count.
- **Devices with their own power sensor** and a switch (Shelly plug, 1PM, ...) spoil it when their power moved by more than 3 W and 10 % of the measured change.
- Something that moves with a light nearly every time (at least 3 times and 80 %) belongs to it, e.g. the relay behind it or the metered plug it is on. It is no disturbance; the first two measurements are discarded until WattHound knows.

The attribute `last_rejected` says why the last measurement was discarded.

### Background noise

Once a minute, while nothing is switched, WattHound notes how far each measuring point moves on its own within one measure delay. After about 30 quiet minutes it knows the usual movement (90 % of the time it is less; attribute `background_noise` of *Unexplained Power*) and uses it twice:

- If the meter was already moving more than usual **just before** a switch action (fridge starting, clouds over the PV), the measurement is discarded. Results are never discarded for being small, that would push the learned value up.
- A device that draws less than twice the noise gets a lower confidence: at most 50 % if it draws as much as the noise.

These rules apply to live measurements; calibration uses those for other loads. Learning from history only knows the tracked lights and switches.

### One sensor per phase

With one power sensor per phase (e.g. a Shelly 3EM), WattHound adds them up and reads the change per phase:

- Each device learns which phase it is on (attribute `phase`: the name of the phase's power sensor, e.g. `3EM channel A power`).
- Loads on several phases (heater, cooker, heat pump) are recognised as such: their power is the sum over the phases (`phase` lists all of them), not just the strongest phase.
- Once both phases are known, two devices on **different phases** may switch at the same time: both measurements count.
- Loads that change on other phases at the same moment (fridge, pump) do not disturb the measurement.

### Sub-meters (measuring points)

If you meter part of the house separately (a sub-distribution, one floor, one circuit), add those power sensors as **Sub-meters** under *Configure*. In a second step you choose the meter each one hangs off: a phase of the house meter or another sub-meter. Left empty, WattHound takes the upstream device from the Energy Dashboard (*individual devices* with a power sensor and *upstream device*), else it assumes all phases.

- Each device learns the **deepest** measuring point it shows up on: the sub-meter rather than the phase it hangs off. There are fewer other loads, so the measurement is less noisy.
- Devices behind different sub-meters do not disturb each other, even on the same phase, and they are measured separately even when switched together.
- A sub-meter that is unavailable only pauses the devices behind it.
- The diagnostic sensor *Measuring Point* of each device shows where it was found, and which share of its measurements each point saw (attribute `seen_by`). A sub-meter added later is judged only by the measurements since then.

Do not add meters of single devices (plugs, Shelly 1PM) as sub-meters: those devices are skipped anyway, see [Entities](#entities).

### Dimmable lights

For lights with a brightness, WattHound stores the brightness with every measurement and learns the power in four ranges (0–25 %, 25–50 %, 50–75 %, 75–100 %):

- *Estimated Power*, *Estimated Energy* and *Unexplained Power* use the power at the current brightness.
- A range without measurements is interpolated from the measured ones. With only one measured range, the power is scaled in proportion to brightness.
- Dimming a light while it is on is not measured itself, but it disturbs the measurements of other devices switched at the same moment (they count as dirty).

Turn dimmable lights on at different brightness levels now and then, so every range gets its own measurements.

### Synced lights

Lights switched together by an automation (entrance switch → wardrobe and hallway), a scene, a Zigbee binding or two people at once used to end up as dirty measurements forever. WattHound measures them as a **group** instead:

- Switch events within 2 seconds of each other form one moment. Events of the same automation run or scene (Home Assistant passes them the same *context*) also count as one moment if the automation waits a few seconds in between.
- The meter change of that moment is the sum of the members' power. Each such group measurement is kept, like a clean measurement of a single device.
- Members that are also switched on their own now and then (by app, voice, a motion timeout, a different off time) are measured alone. From the group measurements and those, WattHound calculates the others by least squares, e.g. hallway alone 40 W, hallway + wardrobe 60 W → wardrobe 20 W.
- With one power sensor per phase, members on different, known phases are measured separately right away.
- Members that are never switched apart only have a known sum. It is shared out evenly, with low confidence.

The *Learned Power* sensor says where its value comes from (attribute `source`): `measured` (alone), `solved` (calculated exactly from group measurements) or `estimated` (share of a sum). `synced_with` lists the devices it usually switches with. The dashboard marks calculated values with ≈.

To make an estimated share exact, switch one of the lights on its own a few times, or [calibrate](#calibration) the group.

### Groups

Devices that switch together at least 80 % of the time, each with the other, form a **group**. WattHound finds groups by itself, there is nothing to set up. Each group is a WattHound device, e.g. *Group Entrance, Wardrobe*, and you can rename it.

- `sensor.group_entrance_wardrobe_group_power` – the sum of the members' learned power, unknown while one of them is not learned. Attributes: `members` with power, source and confidence, `lowest_confidence`, `calibration_suggested`.
- `button.group_entrance_wardrobe_calibrate` – [calibrates](#calibration) the group. Only there if at least one member is enabled for calibration.
- There is no energy sensor: the members already count their energy.
- A light that is often switched alone as well is no member. It is measured alone then, and the others follow from the sum.
- A pair comes apart when it switches together less than 60 % of the time, about 20 switch actions after you changed the automation. The device of a group that fell apart is unavailable and is removed with the next start.
- A group keeps its entities when a member joins or leaves; its name is updated with the next start.

### Learning from history

Home Assistant's recorder already holds your switch events and meter readings. On first setup, WattHound replays them with the same rules as live measuring (clean/dirty, phases, brightness, synced lights), so devices often have values on day one. Only the power is learned: energy and on-time count from setup onwards, so the Energy Dashboard gets no jump. A notification reports what was learned.

- How far back: **History lookback** under *Configure* (default 30 days). The recorder keeps 10 days unless you changed `purge_keep_days`.
- Run it again with the **Learn from history** button on the *WattHound* device, e.g. after raising the lookback.
- Only the time before WattHound was set up is read, and every run continues further back. No switch event is counted twice.

---

## Supported meters

Any Home Assistant sensor entity with a numeric power reading in W or kW works:

| Meter | Notes |
|---|---|
| Shelly 3EM | Select its three phase power sensors. Reports every ~2 s → measure delay ≥ 4 s |
| Shelly EM | Same as above |
| Tibber Pulse | Depends on firmware/reporting interval |
| SML Lesekopf (HICHI, etc.) | Usually 1–2 s → delay 3–4 s |
| Tasmota PZEM | ~1 s → delay 2–3 s |
| Any numeric sensor | Set delay > reporting interval |

---

## Installation

### Via the Marketplace (recommended)

[![Open in the Marketplace](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=korkfabrik&repository=watt-hound&category=integration)

1. **Settings → Marketplace**. Custom repositories need a GitHub connection: if the Marketplace asks for it, follow **Connect GitHub** (you enter a code on GitHub, never your password).
2. ⋮ (top right) → **Custom repositories**: add `https://github.com/korkfabrik/watt-hound`, type **Integration**.
3. Open **WattHound** in the Marketplace and install it.
4. Restart Home Assistant.
5. **Settings → Devices & services → Add integration → WattHound**

Requires Home Assistant 2026.12 or newer.

### Manual

Copy `custom_components/watt_hound` into your HA config directory and restart.

---

## Configuration

Go to **Settings → Devices & services → Add integration → WattHound**.

The setup wizard has three steps:

**Step 1 – Power sensor(s)**
Select the sensor with your total house consumption, or one power sensor per phase (e.g. the three of a Shelly 3EM). No separate sum sensor is needed.

**Step 2 – Timing**

| Parameter | Default | Description |
|---|---|---|
| Measure delay | 4 s | Wait time after switch event before reading the meter |
| Clean window | 6 s | No other switch events allowed in this time window |
| Min samples | 3 | Minimum clean measurements before showing a value |
| Max samples | 30 | Rolling window size |

**Step 3 – Tracking**
Choose to track lights, switches, or both. Devices with their own power sensor are skipped automatically, unless you turn on the [accuracy check](#accuracy-check); config and diagnostic switches (child lock, status LED, ...), hidden and disabled entities and groups too.

| Option | What it does |
|---|---|
| Lights / switches only from these integrations | e.g. switches only from Shelly and ZHA, so service switches (AdGuard, Pi-hole, ...) stay out, also future ones. Empty: every integration |
| Always track these lights and switches | Picked by hand, tracked whatever the filters say |
| Track only the entities picked above | Start small with a few lights; nothing else is tracked. Learned values of the others are kept and come back when you turn it off |
| Excluded entities | Never tracked. Deleting a WattHound device adds its light/switch here |

Settings can be changed later via the integration's **Configure** button, including the power sensors: you can switch from a total sensor to one sensor per phase without losing learned values. *Configure* also has the **History lookback** for learning from history.

---

## Entities

For each tracked device, four sensors (five with several phases or sub-meters) and a button are created. They belong to a WattHound device (manufacturer "WattHound") named after the light or switch. Example for `light.kitchen`:

| Entity | State |
|---|---|
| `sensor.kitchen_learned_power` | Learned power draw in W, whether the light is on or off (`unknown` until min_samples reached). For dimmable lights: the average over all brightness levels |
| `sensor.kitchen_estimated_power` | Learned power while the light is on (at its current brightness for dimmable lights), `0` while it is off |
| `sensor.kitchen_estimated_energy` | Energy in kWh at the learned power. **Add this one to the Energy Dashboard.** |
| `sensor.kitchen_on_time` | Hours the light was on in total |
| `sensor.kitchen_measuring_point` | Diagnostic, only with several phases or sub-meters: the measuring point(s) the light shows up on, by the name of the power sensor, e.g. `3EM channel A power` or `UV OG` (`unknown` until found). Attributes `seen_by` (share of measurements per point, in %), `points`, `measurements` |
| `button.kitchen_reset_learned_power` | Forget the learned power, e.g. after changing the bulb. On-time and energy are kept. Can be pressed by automations (`button.press`). |
| `button.kitchen_calibrate` | Only for lights enabled for [calibration](#calibration): measure the light on purpose |

The device **WattHound** has these as well:

| Entity | State |
|---|---|
| `sensor.watthound_unexplained_power` | House power minus the learned power of all devices that are on: what WattHound cannot assign yet (standby, fridge, devices still learning). Attributes `house_power`, `explained_power`, `background_noise` (W per power sensor, see [Background noise](#background-noise)). |
| `sensor.watthound_base_load` | What the house draws at night when nothing was left on (see [Base load watchdog](#base-load-watchdog)). Attributes `nights`, `last_night`, `by_point` |
| `sensor.watthound_night_consumption` | Typical hour of the last night in Wh per hour, which is W (see [Night consumption](#night-consumption)). Attributes `night_start`, `night_end`, `detected`, `energy_kwh`, `usual`, `nights`, `by_point` |
| `binary_sensor.watthound_base_load_high` | On while something is left running at night. Attributes `since`, `excess_power`, `measuring_point` |
| `button.watthound_learn_from_history` | Learn from the recorder history (see [Learning from history](#learning-from-history)) |
| `button.watthound_check_timing` | Check how late the meter shows switch actions and suggest the timing (see [Timing check](#timing-check)) |
| `button.watthound_stop_calibration` | Stop a running [calibration](#calibration) at once; everything is restored |
| `sensor.watthound_accuracy` | Only with the [accuracy check](#accuracy-check): how close WattHound comes to devices that measure themselves, in % |

With Home Assistant set to German, the names are German (*Gelernte Leistung*, *Kalibrieren*, ...). The entity IDs above are the same in every language. This README uses the English names.

Attributes of the *Learned Power* sensor:

- `confidence` – 0.0 to 1.0: rises with the number of measurements, falls with their spread around the median (per brightness range for dimmable lights) and with their age (measurements older than 30 days count less, down to half at 180 days). Values calculated from group measurements are capped: 80 % for `solved`, 30 % for `estimated`
- `source` – `measured`, `solved` or `estimated`, see [Synced lights](#synced-lights)
- `synced_with` – devices that switch in the same moment as this one at least 80 % of the time
- `calibration_suggested` – why a [calibration](#calibration) would help, else `null`
- `group_measurements` – moments measured together with other devices
- `sample_count` – total clean samples collected
- `on_delta_avg` – average measured delta on turn-on
- `off_delta_avg` – average measured delta on turn-off
- `dirty_count` – number of discarded dirty measurements
- `last_rejected` – why the last measurement was discarded, e.g. `Washing machine power moved by 82 W` (since the last start)
- `last_clean_measurement` – timestamp of last good sample
- `phase`, `phase_sensor` – phase the device is on, by sensor name and entity id (only with one power sensor per phase; `null` until known). Multi-phase loads list all their phases and have no `phase_sensor`
- `measuring_point` – the measuring point(s) the device is read from (only with several phases or sub-meters)
- `power_by_brightness` – power per brightness range (dimmable lights only)

On-time is counted from setup, also before a device has a learned value. Energy is counted from the moment a value is known. Neither is ever credited afterwards: a counter that jumps would put the whole amount into one hour of the Energy Dashboard. Energy and on-time survive restarts, a reset and a changed device.

**Not tracked automatically:** configuration and diagnostic switches (child lock, LED indicator, "do not disturb", ...), hidden or disabled entities (e.g. a switch shown as a light via *Change device type*), groups (light/switch groups, Hue rooms and zones) and lights/switches whose device already has its own power sensor (Shelly Plug, Shelly 1PM, ...). Sensors that earlier versions created for these are removed.

**Area:** A new WattHound device is put into the area of its light or switch. An area you set yourself is kept.

**Removing a device:** Open the WattHound device and choose *⋮ → Delete*. Its light or switch is added to the excluded entities, so it does not come back. To track it again, remove it from the list under *Configure*.

---

## Changed devices

When a device suddenly draws a different power (new bulb, defect, aging), WattHound notices: three clean measurements in a row that are more than 30 % off the learned value, and agree with each other, replace the learned value. Single odd measurements are ignored.

You then get a notification, and the event `watt_hound_power_changed` is fired for automations:

```yaml
triggers:
  - trigger: event
    event_type: watt_hound_power_changed
actions:
  - action: notify.mobile_app_phone
    data:
      message: >-
        {{ trigger.event.data.entity_id }}: {{ trigger.event.data.old_power }} W
        → {{ trigger.event.data.new_power }} W
```

For dimmable lights, only brightness ranges that have their own measurements are compared. If you know a device changed, press its *Reset learned power* button: it learns from scratch right away.

---

## Base load watchdog

Notices loads left running at night that have no switch in Home Assistant: a heater, the basement light.

- **Base load:** every night WattHound takes the low value (10 % quantile) of the *unexplained* power in the last three hours of the night. The base load is the median of the last 14 nights. It is known after three nights; past nights are read from the recorder once, so usually it is there right away.
- **Left running:** the low value of the last hour is at least 100 W above the base load. Fridges and freezers drop back to the base load in their pauses and do not trigger. The first verdict comes an hour after the start of the night.
- **Where:** with several phases or sub-meters, the message names the one that shows most of the excess.
- **Morning (7:00):** a notification says how the night was: normal, or what ran from when to when. There is no message during the night, only the binary sensor and an event.
- **Evening (22:00):** a notification only if the house used clearly more than usual in the last half hour (more than on 90 % of the last 28 evenings, and at least 100 W above the usual value), with the learned devices that are on. It needs five evenings.

Threshold, duration and all times can be changed under *Configure → Base load watchdog*, where you can also turn it off.

**It needs your real consumption.** With a battery, grid import stays near zero at night and says nothing. Choose sensors for house consumption: per phase, grid import plus inverter output. With PV but no battery, grid import is fine, as nothing is produced at night or late in the evening. Slow sensors (30–60 s) are fine for the watchdog, but not for learning lights.

If the meter reports nothing for 15 minutes, or too many values are missing, there is no verdict.

The events `watt_hound_night_summary` and `watt_hound_evening_high` carry the text in `message`, e.g. for your phone:

```yaml
triggers:
  - trigger: event
    event_type: watt_hound_night_summary
  - trigger: event
    event_type: watt_hound_evening_high
actions:
  - action: notify.mobile_app_your_phone
    data:
      title: WattHound
      message: "{{ trigger.event.data.message }}"
```

`watt_hound_base_load_high` fires at night, as soon as a load is noticed (`excess_power`, `base_load`, `measuring_point`, `since`).

### Night consumption

The base load is the lowest value of the night. It misses a freezer that runs twice as long as it used to, and it follows a slow rise. The night consumption is a second value for that:

- **The night** is found from your lights. It begins when all of them have been off for 30 minutes, after sunset and 20:00. It ends when a light is turned on and stays on for 10 minutes, at sunrise at the latest, or with the morning summary. After three hours a tracked switch that stays on ends it too. A short light at 3:00 does not. Lights that burn in most nights are ignored.
- **If the lights give no clear night** of at least three hours (e.g. one was forgotten), the fixed times from the settings are used, and `detected` is `false`.
- **The value** is the median of the energy per hour, without the learned devices that were on. One dishwasher run does not change it. `energy_kwh` is the energy of the whole night, also without them.
- **A rise is reported** once with the morning summary: when the usual value of the last 7 nights is at least 20 W and 10 % above the nights four to eight weeks ago. The 20 W can be changed. It needs 21 nights; until enough older ones are known it compares with the oldest.

If *Base Load* rises as well, something new runs all the time. If only the night consumption rises, a device with pauses runs longer, e.g. an iced-up freezer. A heat pump or charging a car in most nights is reported too, as WattHound cannot tell it apart.

The nights are read from the recorder, so your meters, lights and switches must be recorded. The summary contains the hint; there is also an event of its own, `watt_hound_night_consumption_high` (`power`, `usual_power`, `excess_power`, `measuring_point`, `message`).

---

## Accuracy check

Turn on **Check accuracy with devices that measure themselves** (step 3 or *Configure*). WattHound then also learns lights and switches whose device has its own power sensor (Shelly Plug, Shelly 1PM, ...), and compares every clean measurement with that sensor:

- *Learned Power* of such a device gets the attributes `reference_sensor`, `reference_power` and `accuracy` (0.0 – 1.0).
- The sensor **WattHound Accuracy** shows the average in %, per device in the attribute `devices`.
- Its attribute `hint` helps with the timing: if WattHound measures clearly less than the devices report, the meter had not caught up yet, so try a longer measure delay. If it measures clearly more, other loads changed at the same time, so try a longer clean window.

The accuracy of these devices tells you how well WattHound works for the others in your home.

---

## Timing check

Many meters report a switch action a few seconds late (the Shelly 3EM sometimes 5–6 s). If the *Measure delay* is shorter, WattHound reads the meter too early and learns too little.

Press **WattHound → Check timing**. WattHound reads the recorder history of the last 10 days (read only, nothing is learned) and looks at every switch action of a tracked light or switch that happened alone (nothing else switched 10 s before or 30 s after). For each it finds the first meter report from which the change is there and stays. A notification then shows:

- how late the meter typically shows a switch action, and within how many seconds 90 % have arrived
- how often the meter reports, and how many switch actions never showed up at all (meters that only report larger changes cannot see very small lamps)
- a suggested *Measure delay* (90 % arrived + 1 s) and *Clean window*, needing at least 8 clear switch actions

Nothing is changed automatically: the suggestion is also shown at the top of *Configure*, enter it there if it fits.

---

## Calibration

Some values can only be estimated from everyday use: lights that always switch together in one automation, or dimmable lights that are only ever used at one brightness. Calibration measures them on purpose. It never starts by itself.

**Set up (WattHound → Configure):**

- **Lights for calibration:** only these get a *Calibrate* button. WattHound never switches anything else.
- **Sync automations to pause:** automations that would switch other lights along (e.g. "hallway follows entrance"). They are turned off during the run and back on afterwards, also when the run is stopped.
- **Dimmable lights:** *100 % only*, or *all ranges* (about 100, 65, 40 and 15 %).

**Run:**

1. Press *Calibrate* on a light or on a [group](#groups). The plan appears under *Settings → Repairs*, and a notification links to it: which lights (the light plus the lights it is synced with, if they are enabled too), how many switch actions, about how long, and which automations are paused.
   For a group the run takes all members enabled for calibration. The plan names those left out: not enabled, not available, or no room left in this run (then calibrate again afterwards; the least known lights go first).
2. Open the entry and confirm it within 10 minutes. Only then the run starts. Home Assistant lets only administrators confirm. The press itself must come from a signed-in user (dashboard, app): automations and add-ons are refused, and no button press can confirm the dialog.
3. Each light first goes to 100 % for a 60 s warm-up (LED drivers drift while warming), then is switched on and off alone, with at least 5 s between actions. After each action WattHound waits until the meter shows the change (many meters report a few seconds late), at most 15 s. Dimmable lights with *all ranges* are dimmed down step by step (`transition: 0`), plus a few direct runs at 15 % as a check. Expect about 2 min per light, 4 min with all ranges, longer with a slow meter; the plan notification shows the estimate.
4. A notification reports the result. Every light is back as before: on/off, brightness and colour.

**Safety:**

- *WattHound Stop calibration* aborts at once.
- Operating a light of the run by hand (switch, app, other automation) or the light becoming unavailable stops the run. So does the power sensor losing its value.
- Another device switching during the run, or a step the meter does not show within 15 s, only discards that one measurement; after 7 failed measurements of a light the run stops. The notification says how many measurements were learned and why the others failed.
- Limits: at most 8 lights, 160 switch actions and 45 minutes per run.
- Every action shows up in the logbook as *WattHound*.
- If Home Assistant restarts during a run, the previous state is restored at the next start.
- A light that drops out and cannot be restored is not switched later. The notification names it with its previous state, and another one tells you when it is back. Paused automations are switched back on as soon as they are reachable.

Calibrated measurements count like normal clean ones and go into the brightness ranges. After a group's run the notification compares the sum of the single values with what the group drew when switched together.

**Suggestions:** WattHound suggests a calibration for a device that is enabled for it, has switched at least 10 times and still has a confidence below 60 %. Lamps too small for the meter's noise are left out, and so is a device calibrated in the last 30 days. You see the reason in the attribute `calibration_suggested` and in the dashboard, and get a notification at 10:00, at most once a week and only if there is something new. Nothing starts until you press the button and confirm the plan.

---

## Energy Dashboard

Add the **Estimated Energy** sensors under **Settings → Energy → Individual devices**. No helper or YAML is needed.

The energy is an estimate: the learned power times the on-time. Do not use the *Learned Power* sensor for energy: it keeps its value while the device is off.

**Energy only from confidence** under *Configure* (default 0 = always): energy counts only once a device's confidence reaches this value. Counting starts at that moment; the time before is not added afterwards, so the Energy Dashboard gets no jump.

---

## Dashboard

[`docs/dashboard.yaml`](docs/dashboard.yaml) is a ready-made dashboard built from standard cards.

![WattHound dashboard with a Shelly 3EM: house power, devices switched on, devices still learning, and all devices with phase, energy and on-time](https://raw.githubusercontent.com/korkfabrik/watt-hound/main/docs/dashboard.png)

It shows:

- house power, how much of it WattHound explains, and the unexplained rest
- which tracked devices are on right now, at their current brightness
- devices that are still learning, with confidence and sample counts
- all devices with learned power, confidence, phase, energy and on-time

To add it: **Settings → Dashboards → Add dashboard → New dashboard from scratch**. Open the new dashboard, choose *⋮ → Edit dashboard → ⋮ → Raw configuration editor*, paste the file and save.

**Only one view in a dashboard you already have:** use [`docs/dashboard_view.yaml`](docs/dashboard_view.yaml). Open the dashboard, choose ✏️ → **+** (add view) → *⋮ → Edit in YAML*, paste the file and save.

Copy the file from its *Raw* view (or the raw link) so the indentation stays intact. On a phone, copying from the normal GitHub page often breaks it.

The cards find all WattHound sensors on their own. Only the two *Unexplained power* cards name `sensor.watthound_unexplained_power`. Change it there if you renamed that sensor.

---

## Tips

- **First few days**: Many measurements will be dirty. This is normal. Confidence rises as your devices get isolated switch events. Learning from history gives a head start.
- **Dimmer devices**: Only off→on and on→off transitions are measured, at the brightness the light is switched at. Dimming while on is not measured itself; the estimate follows it using the per-range values.
- **Light groups**: Groups are skipped automatically. Groups that HA cannot recognise as such (e.g. Zigbee2MQTT or deCONZ groups) switch together with their members, so those events are always dirty: exclude them in step 3.
- **Debugging**: Add `logger: logs: custom_components.watt_hound: debug` to `configuration.yaml` to see every measurement in the log.
- **Devices with own meters**: Skipped automatically when their device has a power sensor (Shelly Plug, 1PM, ...), unless the accuracy check is on. Exclude others in step 3.
- **Reporting a problem**: Open a WattHound device and choose *⋮ → Download diagnostics*. On the device **WattHound** the file holds everything that was learned, on other devices only their part. There are no passwords in it, but names, entity IDs, on-times and when your nights began and ended: look through it before you attach it to a public issue.
- **Standby loads**: The delta measures the difference between whatever state the device was in before and after. If a TV draws 5 W in standby, the "on" delta will reflect the step from 5 W to active power.

---

## License

MIT
