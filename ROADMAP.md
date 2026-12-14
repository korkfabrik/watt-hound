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

## Now – Bugfix: no energy jumps in the Energy Dashboard
- Problem: "Learn from history" adds the past on-time as kWh to the counter in one go. HA books the whole amount into the hour of setup (big bar, earlier days empty). Same on every manual "Learn from history" run
- Decision: history is used to learn power only. Estimated Energy and On Time start at 0 and count from setup onwards. No backfill of past kWh into the statistics (raw history is only 10 days anyway, `async_import_statistics` not worth the risk)
- Same for `uncounted_hours`: on-time from before a power was learned is no longer credited in one go. Energy counts from the moment a power is known
- Test: history run and first learned value must not change Estimated Energy / On Time

## Next – Measuring points (multi-phase, sub-meters, diagnostic entity)
- Diagnostic entity per device showing the deepest measuring point that saw the change (e.g. "UV OG" instead of "HV Keller L1" when the sub-meter also sees it), vote share per point as attributes. Today only `phase`/`phase_sensor` attributes on the power sensor
- Multi-phase loads: currently only the strongest phase is read, so a 3×1 kW device is learned as 1 kW and its phase never settles. Learn the set of affected phases (delta above threshold on each), power = sum over them, dirty detection against all of them
- Generalise "phase" to "measuring point" with a hierarchy (mains L1/L2/L3 → sub-meters). Device learns the deepest point it shows up on: less noise, fewer dirty overlaps between devices on different sub-meters
- Hierarchy source: Energy Dashboard "upstream device" relations where possible, fallback manual parent assignment in the options flow

## Then – Timing suggestions from history
- During "Learn from history", measure for each clean switch event how long the meter takes to reach and hold the new value
- Suggest `measure_delay` (e.g. 90th percentile + margin) and `clean_window` from that, as notification and pre-filled values in the options. Never applied silently
- Also detect the meter's update interval and say so when it is too coarse for a meaningful suggestion
- Note: recorder keeps raw states 10 days by default, usually enough samples
- The accuracy check (0.5.0) gives a second, independent signal: learned vs. own power sensor

## Then – Cleaner measurements
- Subtract metered loads: devices with their own power sensor (heat pump, wallbox, washing machine, Shelly plugs) are subtracted from the measuring point before every measurement, so their fluctuations no longer spoil measurements
- Untracked switches count as disturbance: switch events of excluded devices and devices with their own meter go into the dirty detection too (today they are invisible, so a measurement during them can learn a wrong value)
- Background noise: learn how much a measuring point moves on its own (fridge compressor, pumps) and reject measurements within that noise; helps small lamps (< 5 W) most

## Then – Synced lights, confidence and calibration
- Problem: lights switched together by a sync automation (e.g. entrance switch → wardrobe + hallway) always end up as dirty measurements
- Detect sets: HA `context` first (all state changes of one automation run or scene share it, so the set is known from the first event); fallback for Zigbee bindings etc.: devices that almost always switch together (e.g. > 90 % of events within ~2 s)
- Learn a set as a group, the group delta counts as a clean measurement
- Split the group sum by least squares when members occasionally switch alone (app, voice, different off times by motion timeout, different scene brightness). Every overlapping measurement is an equation, which also rescues random overlaps. With one sensor per phase, members on different phases separate right away
- Each member keeps its own sensors, flagged as measured, solved or estimated share
- Confidence per device (0–100 %): extend today's confidence (number of clean measurements, spread) by spread around the median and age of the last measurement. Dashboard shows least certain devices first, optionally feed the Energy Dashboard only above a threshold (counting starts at that moment, no backfill, see safety principles)
- Calibration button per group (manual only, see safety principles), suggested at low confidence: select the sync automations in the options, turn them off, switch each member alone ~5 times with settle time, dimmers at 100 %, only count runs without other load changes, always turn the automations back on (also on error/abort)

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
- Base load watchdog: learn the typical base load from Unexplained Power (e.g. lowest value 2–5 am over a few weeks, per measuring point if available). If it stays clearly above (e.g. +100 W for 1 h, both adjustable) fire a `watt_hound_base_load_high` event and a notification. Catches devices without a switch in HA left running (heater, basement light). Base load sensor also shows slow drift over months
- Power factor fingerprint (optional, only if the meter provides reactive power / cos φ per phase): learn the reactive-power change per device next to the active power, use it to tell apart devices with similar wattage (e.g. LED driver vs. small motor) and rescue some overlapping (dirty) switch events
- MQTT publishing of learned values for external use
- Per-device switch delay (only useful with fast meters and slow devices, e.g. Zigbee/cloud): learn the offset between state change and power step per device, shift and narrow the measuring window accordingly
