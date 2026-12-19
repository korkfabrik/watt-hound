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

## Done in 0.8.2
- Options: input boxes instead of sliders (seconds, samples, confidence), so nothing moves by accident
- What to track: lights and switches only from selected integrations (keeps AdGuard & co. out), entities picked by hand, and "only the picked ones" to start small

## Done in 0.8.1
- Calibration waits for the meter after each switch action (up to 15 s) instead of a fixed delay: meters like the Shelly 3EM sometimes report 5–6 s late
- Measuring points and phases are shown by the power sensor's name instead of a made-up L1/L2/L3 (WattHound cannot know which phase a sensor is)
- The notification counts learned measurements also when a run stops, and says why measurements failed (no change on the meter, other devices switching, with their names)

## Done in 0.8.0
- Calibration: button per enabled light (opt-in list in the options), started by pressing twice within 2 minutes after the plan notification; synced partners are calibrated in the same run
- Always starts at 100 % with 60 s warm-up; dimmable lights optionally in all ranges (dimming chain 100/65/40/15 % plus on/off checks at 15 %), `transition: 0`
- Selected sync automations are paused and always switched back on; full state (on/off, brightness, colour) restored, also after an HA restart mid-run
- Stops on manual operation, unavailable light or meter, too many spoilt measurements, stop button and limits (8 lights, 160 actions, 45 min); every action in the logbook
- CI guard: the only service-call site is the calibration, and no service is called while learning
- Open: suggest calibration at low confidence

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

## Next – Timing suggestions from history
- During "Learn from history", measure for each clean switch event how long the meter takes to reach and hold the new value
- Suggest `measure_delay` (e.g. 90th percentile + margin) and `clean_window` from that, as notification and pre-filled values in the options. Never applied silently
- Also detect the meter's update interval and say so when it is too coarse for a meaningful suggestion
- Note: recorder keeps raw states 10 days by default, usually enough samples
- The accuracy check (0.5.0) gives a second, independent signal: learned vs. own power sensor

## Then – Cleaner measurements
- Subtract metered loads: devices with their own power sensor (heat pump, wallbox, washing machine, Shelly plugs) are subtracted from the measuring point before every measurement, so their fluctuations no longer spoil measurements
- Untracked switches count as disturbance: switch events of excluded devices and devices with their own meter go into the dirty detection too (today they are invisible, so a measurement during them can learn a wrong value)
- Background noise: learn how much a measuring point moves on its own (fridge compressor, pumps) and reject measurements within that noise; helps small lamps (< 5 W) most

## Then – Base load watchdog
- Goal: catch devices without a switch in HA that were left running at night (heater, basement light) and show slow drift of the base load over months
- Signal: Unexplained Power, so learned lights that are on are already subtracted. Per measuring point if available, so the message says where ("L2 about 120 W above base load since 01:30")
- Needs consumption, not grid import: with a battery the inverter regulates night loads away, grid import stays near 0. README: how to build consumption per phase (grid import per phase + inverter output per phase, or the inverter's own load sensors) and that slow sensors (e.g. 30–60 s polling) are fine for the watchdog but not for learning lights
- Learn: every night 2–5 am the low value (10 % quantile) of Unexplained Power; base load = median of the last 2–4 weeks. Bootstrap from recorder history (read only). Sensor `sensor.watthound_base_load`, per point as attributes
- Watch only at night (default 23–5 am, adjustable). Compare the low value of the last hour (10 % quantile) with the base load: fridge/freezer compressor cycles and defrosting fall back to base load in their pauses and do not trigger, a load running through does
- Threshold e.g. +100 W for 1 h (both adjustable) → `binary_sensor` (problem), `watt_hound_base_load_high` event
- Notifications, no alarm at night:
  - Morning summary: was the night normal, or how much above base load, on which point, from when to when
  - 22:00 info: is consumption unusually high right now compared to a typical evening (e.g. median of the last weeks at that time), so things can be switched off before bed
- Meter unavailable or implausible: pause, no false message (see safety principles)

## Then – More device types
- `fan` (speeds, handled like brightness ranges)
- `media_player` (TV on vs. standby)
- `humidifier`, `input_boolean` (for sockets without metering)
- Observe only, like everything else (see safety principles)

## Then – Comfort
- Cost per device: price as a number or a tariff entity, sensor in € per device
- Translated entity names ("Gelernte Leistung", …) via translation keys; entity IDs stay
- Diagnostics download (device → ⋮ → Download diagnostics) with all learned values, for support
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
