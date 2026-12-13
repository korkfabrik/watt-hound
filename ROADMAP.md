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

## Next – PowerCalc seed values
- On first setup, check if PowerCalc is installed
- If a PowerCalc estimate exists for a device, use it as the Bayesian prior (starting value before real measurements exist)
- Speeds up cold-start significantly for known devices (Philips Hue, IKEA, etc.)

## Later – WattHound Analyst (MCP)
- Separate standalone MCP server (~100 lines Python) that exposes HA history data as a tool
- Claude reads weeks of switch events + power time series and analyses them freely
- Can detect patterns that fixed algorithms miss: inrush currents, dimmer stages, devices that always switch together, appliance aging
- Outputs structured JSON that can be imported directly into WattHound's learned storage
- Runs on-demand or on a schedule (e.g. weekly deep analysis)

## Backlog / Ideas
- MQTT publishing of learned values for external use
