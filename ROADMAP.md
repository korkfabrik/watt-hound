# WattHound – Roadmap

## Done in 0.2.0
- Phase-aware measurement: one power sensor per phase (e.g. Shelly 3EM), phase detection per device, phase-scoped dirty detection
- Energy (kWh) and on-time sensor per device, ready for the Energy Dashboard without YAML
- Unexplained Power sensor: house power minus all learned devices that are on

## Done in 0.2.1
- Ready-made dashboard (`docs/dashboard.yaml`)

## Done in 0.3.0
- Dimmable lights: power learned per brightness range (0–25/25–50/50–75/75–100 %), estimate and energy follow the current brightness, dimming counts as a disturbance for other measurements

## Done in 0.4.0
- History bootstrap: on first setup, switch events and meter readings from the recorder are replayed with the live rules (clean/dirty, phases, brightness); on-time and energy too. "Learn from history" button for later runs, lookback in the options. Only the time before setup is read, so nothing is counted twice.

## Done in 0.5.0
- Reset button per device (also for automations)
- Changed devices: three consistent clean measurements far off the learned value replace it; notification and `watt_hound_power_changed` event
- Accuracy check: optionally learn devices with their own power sensor too, compare (attributes, Accuracy sensor) and give timing hints

## Done in 0.5.1
- Fix: dimmable lights learned before 0.3.0 were reported as changed (their old average was compared with one brightness range)

## Done in 0.5.2
- Fix: no energy jumps in the Energy Dashboard. History is used to learn power only; Estimated Energy and On Time count from setup onwards. On-time from before a power was learned is no longer credited afterwards (`uncounted_hours` removed)

## Done in 0.6.0
- Synced lights: devices switched in the same moment (within 2 s, or one automation run/scene by HA context) are measured as a group instead of dirty. Group measurements are solved by least squares together with the members' own measurements; members on different known phases are measured separately right away
- Members flagged `measured`, `solved` or `estimated` (attribute `source`), `synced_with` and `group_measurements` attributes, ≈ marker in the dashboard
- Confidence includes the spread around the median (per brightness range) and the age of the last measurement; solved/estimated values are capped
- Option "Energy only from confidence": energy counts from the moment a device reaches it, no backfill
- Learning from history uses the same group rules

## Done in 0.7.0
- Measuring points: every clean measurement records which points (phases, sub-meters) saw the change; each device is read from the deepest point(s) it shows up on
- Multi-phase loads: power is the sum over all phases they show up on (`phase`: L1+L2+L3), dirty detection against all of them
- Sub-meters in the options, with the meter each hangs off; automatic from the Energy Dashboard's upstream devices, else all phases. Devices on unrelated points neither disturb each other nor get mixed in a group measurement; a sub-meter that is down only pauses its devices
- Diagnostic sensor *Measuring Point* per device with the share of measurements each point saw
- Learning from history uses the same rules

## Done in 0.14.0
- Translated entity names (German) via translation keys; entity IDs stay, and new devices get the same IDs in every language (Home Assistant would translate them otherwise)
- Diagnostics download with all learned values: everything on the WattHound device, else the part of that device or group

## Done in 0.13.0
- Groups of synced devices, found by WattHound (pairs from 80 % both ways, apart below 60 %, connected pairs form a group): own device with the sum of the learned power, no energy sensor (would count twice)
- Calibration button per group: all enabled members in one run, least known first, the plan names who is left out; result compared with the group's measured sum
- Calibration suggested below 60 % confidence (enabled devices, 10+ switch actions, not if the noise is the reason, not within 30 days after a run): attribute, dashboard, one notification a week at most; no event, nothing starts by itself
- Counts behind `synced_with` fade, so changed automations show after about 20 switch actions

## Done in 0.12.0
- Night consumption: the night is found from the lights (between sunset and sunrise), its value is the typical hour, sensor `sensor.watthound_night_consumption`
- Slow rise: the last 7 nights against nights 4 to 8 weeks ago, reported once with the morning summary
- Open: check the threshold (20 W, 10 %) against real nights; heat pumps and night charging cannot be told apart

## Done in 0.11.0
- Base load watchdog: base load from the last 14 nights (unexplained power, recorder history as a start), binary sensor and event for loads left running at night, with the measuring point
- Morning summary (7:00) and evening check (22:00, whole house consumption against the last 28 evenings) as notification and event; all times and limits in the options
- Slow drift of the base load: visible in the long-term statistics of `sensor.watthound_base_load`; message since 0.12.0 (night consumption)

## Done in 0.10.0
- Untracked lights/switches count as disturbance (not: unselected integrations, config, hidden)
- Metered devices with a switch disturb when their power moves. Not subtracted as first planned: house meter and plug report seconds apart (3EM 2–6 s), so subtracting would add jumps, and their phase is unknown
- What moves with a device nearly always (≥ 3 times, ≥ 80 %) belongs to it and does not block learning
- Background noise per measuring point: discards measurements that start while the meter is moving (judged only before the switch action, so no bias), caps the confidence of loads smaller than twice the noise
- Open: the same rules when learning from history

## Done in 0.9.0
- Timing check (button on the WattHound device): reads the last 10 days of recorder history, times how late the meter shows each switch action that happened alone, reports typical/90 %/max reaction, the meter's report interval and actions that never showed up; suggests measure delay (90 % + 1 s) and clean window. Notification plus hint at the top of the options, never applied silently
- Open: run it automatically after the first history learning; use the accuracy check as a second signal

## Done in 0.8.2
- Options: input boxes instead of sliders (seconds, samples, confidence), so nothing moves by accident
- What to track: lights and switches only from selected integrations (keeps AdGuard & co. out), entities picked by hand, and "only the picked ones" to start small

## Done in 0.8.1
- Calibration waits for the meter after each switch action (up to 15 s) instead of a fixed delay: meters like the Shelly 3EM sometimes report 5–6 s late
- Measuring points and phases are shown by the power sensor's name instead of a made-up L1/L2/L3 (WattHound cannot know which phase a sensor is)
- The notification counts learned measurements also when a run stops, and says why measurements failed (no change on the meter, other devices switching, with their names)

## Done in 0.8.0
- Calibration: button per enabled light (opt-in list in the options), started by confirming the plan in a dialog under Repairs (since 0.11.2, before: pressing twice); synced partners are calibrated in the same run
- Always starts at 100 % with 60 s warm-up; dimmable lights optionally in all ranges (dimming chain 100/65/40/15 % plus on/off checks at 15 %), `transition: 0`
- Selected sync automations are paused and always switched back on; full state (on/off, brightness, colour) restored, also after an HA restart mid-run
- Stops on manual operation, unavailable light or meter, too many spoilt measurements, stop button and limits (8 lights, 160 actions, 45 min); every action in the logbook
- CI guard: the only service-call site is the calibration, and no service is called while learning

## Safety principles (apply to every feature)
- WattHound observes only. It never switches anything on its own. The only exception is a calibration run started manually by the user
- Guard in CI: a test asserts that no service is called outside a calibration run
- Calibration only touches entities explicitly enabled for it, only `light` and `switch` domains. Covers, valves, locks, climate, fans are never switched. Critical loads (fridge, freezer, pumps, heating) can be locked out permanently
- Confirmation before start: list of entities, number of switch cycles, expected duration
- Limits: minimum pause between two switch actions per entity (relays, drivers, inrush current), max switch cycles per run, overall time limit for the run
- Abort immediately if anyone operates a light/switch manually during the run, plus an emergency stop button. Abort, error or time limit always restores the previous state
- Restore means full state: on/off, brightness, colour, and only re-enable the automations that were enabled before the run
- Calibration state is persisted. After a Home Assistant restart mid-run, paused automations and device states are restored first thing on startup
- Every switch action by WattHound is written to the logbook (what, when, why)
- Recorder database is read only. History learning never writes or deletes recorder data
- Energy sensors never go backwards and never jump. Reset or relearn must not break the Energy Dashboard statistics
- Meter unavailable or implausible (jumps, stale values): pause learning instead of learning garbage
- No network or cloud access, no telemetry, everything stays local (`iot_class: calculated`, no requirements)
- README note: estimated values, not for billing and not a protective function

## Next – More device types
- `fan` (speeds, handled like brightness ranges)
- `media_player` (TV on vs. standby)
- `humidifier`, `input_boolean` (for sockets without metering)
- Observe only, like everything else (see safety principles)

## Then – Comfort
- Cost per device: price as a number or a tariff entity, sensor in € per device
- Dashboard: accuracy, confidence, recent device changes, costs
- "Relearn everything": drop learned power values and replay the full history with the current rules, e.g. after an update that improved learning. On-time and energy are kept and not recomputed (no jumps)

## Later – WattHound Analyst (MCP)
- Separate standalone MCP server (~100 lines Python) that exposes HA history data as a tool
- Claude reads weeks of switch events + power time series and analyses them freely
- Can detect patterns that fixed algorithms miss: inrush currents, dimmer stages, devices that always switch together, appliance aging
- Outputs structured JSON that can be imported directly into WattHound's learned storage
- Runs on-demand or on a schedule (e.g. weekly deep analysis)

## Later – Marketplace default list
- Submit WattHound to the default Marketplace list once it has run stably for a few weeks

## Last – PowerCalc
- Revisit once the core concept is done: decide what is really worth taking over (e.g. estimates as starting value before real measurements exist, ratio to split synced lights)

## Backlog / Ideas
- Power factor fingerprint (optional, only if the meter provides reactive power / cos φ per phase): learn the reactive-power change per device next to the active power, use it to tell apart devices with similar wattage (e.g. LED driver vs. small motor) and rescue some overlapping (dirty) switch events
- MQTT publishing of learned values for external use
- Per-device switch delay (only useful with fast meters and slow devices, e.g. Zigbee/cloud): learn the offset between state change and power step per device, shift and narrow the measuring window accordingly
