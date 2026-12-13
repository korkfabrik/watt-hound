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

## Next – Measurement quality

### Subtract metered loads
- Devices with their own power sensor (heat pump, wallbox, washing machine, Shelly plugs) are subtracted from the house power before every measurement
- Their fluctuations no longer spoil measurements: far fewer dirty ones

### Untracked switches count as disturbance
- Switch events of excluded devices and devices with their own meter are still added to the dirty detection (today they are invisible, so a measurement during them can learn a wrong value)

### Background noise
- Learn how much the house power moves on its own (fridge compressor, pumps)
- Reject measurements that are within that noise; helps small lamps (< 5 W) most

## Coupled lights (2–4 different lights switched together)
Typical case: one HA automation turns on several *different* lights at once. Today every such event is dirty, so they never learn.

**Detect the set**
- Primary: HA `context`. All state changes from one automation run (or scene) share it, so the set is known from the first event, no statistics needed
- Fallback for Zigbee bindings etc.: lights that switch together within ~2 s in ≥ 80 % of cases
- Manual: mark an HA light group as "learn together"
- The sum of a set is measured cleanly right away (one virtual "set" measurement)

**Split the sum (different lamps, so not equally)**
- Phases: with one sensor per phase (Shelly 3EM) each phase gives its own equation; lamps on different phases separate immediately
- Equations instead of discarding: every overlapping measurement is an equation ("lamp 1 + lamp 2 = 47 W"); single switches (app, voice, wall switch), different off times (motion timeout) and different scene brightness add equations; solve with non-negative least squares. Also helps with random overlaps
- Active calibration: on request or in a chosen quiet time window (night, nobody home), WattHound switches the lamps of a set one by one with a pause, only for lamps the user selected and only when nothing else switches and the base load is calm. Clean single values within a minute
- Fallback: split by PowerCalc/model ratio, marked "share estimated"
- Every lamp keeps its own sensors (power, energy) with a flag: measured, solved or estimated share

## More device types
- `fan` (speeds, handled like brightness ranges)
- `media_player` (TV on vs. standby)
- `humidifier`, `input_boolean` (for sockets without metering)

## Comfort
- Cost per device: price as a number or a tariff entity, sensor in € per device
- Translated entity names ("Gelernte Leistung", …) via translation keys; entity IDs stay
- Diagnostics download (device → ⋮ → Download diagnostics) with all learned values, for support
- Dashboard: accuracy, recent device changes, costs
- "Relearn everything": drop learned values (keep on-time/energy) and replay the full history with the current rules, e.g. after an update that improved learning

## Later – PowerCalc seed values
- On first setup, check if PowerCalc is installed
- If a PowerCalc estimate exists for a device, use it as the starting value before real measurements exist
- Also usable to split coupled lights by ratio

## Later – WattHound Analyst (MCP)
- Separate standalone MCP server (~100 lines Python) that exposes HA history data as a tool
- Claude reads weeks of switch events + power time series and analyses them freely
- Can detect patterns that fixed algorithms miss: inrush currents, dimmer stages, devices that always switch together, appliance aging
- Outputs structured JSON that can be imported directly into WattHound's learned storage
- Runs on-demand or on a schedule (e.g. weekly deep analysis)

## Later – Marketplace default list
- Submit WattHound to the default Marketplace list once it has run stably for a few weeks

## Backlog / Ideas
- MQTT publishing of learned values for external use
