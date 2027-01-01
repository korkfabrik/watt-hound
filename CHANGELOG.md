# Changelog

Short notes per version, shown as release notes in the Marketplace. Each
release takes its section from here (the Validate workflow checks that the
version in `manifest.json` has one). Older versions: see `ROADMAP.md`.

## 0.14.0
- German names: with Home Assistant set to German, the sensors and buttons are called "Gelernte Leistung", "Kalibrieren" and so on. Entity IDs stay as they are, also for new devices, so dashboards, automations and the Energy Dashboard keep working. Names you chose yourself are kept.
- Messages name the buttons the way your Home Assistant shows them.
- Diagnostics download with all learned values, for bug reports: on a WattHound device *⋮ → Download diagnostics*. The file shows how long your lights were on and when the night began and ended, so look through it before you post it publicly.

## 0.13.0
- Groups: lights and switches that switch together at least 80 % of the time, both ways, now get a WattHound device of their own, e.g. "Group Entrance, Wardrobe", with the sum of their learned power. WattHound finds them by itself.
- *Calibrate* on a group calibrates all its enabled members in one run. The plan names who is left out and why, and the result compares the single values with what the group drew together.
- WattHound suggests a calibration for enabled devices it is less than 60 % sure about: attribute `calibration_suggested`, a list in the dashboard and at most one notification a week. It never starts one by itself.
- `synced_with` forgets old habits: after you change an automation, it is right again after about 20 switch actions instead of possibly hundreds.
- If the lights do not fit into one calibration, the plan takes as many as fit and names the others, instead of refusing or leaving them out silently.
- The dashboard has a new list; copy `docs/dashboard.yaml` again to get it.

## 0.12.0
- Night consumption: WattHound finds the night from your lights and shows how much the house uses per hour in it (`sensor.watthound_night_consumption`). Unlike the base load, this shows devices that run longer than they used to, like an iced-up freezer.
- The morning summary tells you once when the night consumption rose compared with some weeks ago. The threshold (20 W) can be changed under *Configure → Base load watchdog*. The first comparison needs 21 nights.

## 0.11.2
- Calibration is confirmed in a dialog: *Calibrate* shows the plan under *Settings → Repairs*, and the run starts when an administrator confirms it there within 10 minutes. The second press is gone.
- Automations and add-ons can no longer press *Calibrate*, only signed-in Home Assistant users.
- Fix: a light that was unreachable when a calibration ended, or after a restart in the middle of one, was reported as restored although nothing had happened. WattHound now names the light and its previous state and tells you when it is back. It does not switch the light later by itself.

## 0.11.1
- Fix: the settings of the base load watchdog were empty when opening *Configure*, although they were saved. The section now shows the saved values (or the defaults) and is open from the start.

## 0.11.0
- Base load watchdog: learns what the house draws at night and notices loads left running that have no switch in Home Assistant, including the phase or sub-meter they are on.
- Every morning at 7:00 a summary of the night, at 22:00 a hint if consumption is unusually high. No messages at night. Both also come as events, e.g. for your phone.
- New: `sensor.watthound_base_load` and `binary_sensor.watthound_base_load_high`. Settings under *Configure → Base load watchdog*, where it can also be turned off.

## 0.10.0
- Cleaner measurements: untracked lights and switches, and metered devices (Shelly plug, 1PM, ...) whose power moves, now spoil a measurement instead of falsifying the learned value.
- WattHound learns how much each meter moves on its own. Measurements that start while the meter is already moving are discarded, and lamps smaller than that noise get a lower confidence. With a minimum confidence for energy set, very small lamps may stop counting energy.
- New attributes: `last_rejected` (why the last measurement was discarded) and `background_noise` on *Unexplained Power*.

## 0.9.0
- New button *Check timing* on the WattHound device: reads the last 10 days of history and shows how late your meter reports switch actions, how often it reports and which measure delay and clean window fit. Only a suggestion, nothing is changed automatically; it also appears at the top of the settings.

## 0.8.2
- Settings: input boxes instead of sliders, so nothing moves by accident.
- Choose what to track: lights and switches only from selected integrations (keeps AdGuard, Pi-hole & co. out), pick single lights and switches by hand, or track only the picked ones to start small. Learned values of devices that drop out are kept.

## 0.8.1
- Calibration waits for the meter after each switch action (up to 15 s) instead of a fixed delay. Meters like the Shelly 3EM sometimes report 5–6 s late.
- The calibration notification shows the right number of learned measurements also when a run stops, and why measurements failed.
- Measuring points and phases are shown by the name of your power sensor instead of a made-up L1/L2/L3. Templates checking `phase == "L1"` need the sensor name now.

## 0.8.0
- Calibration: a *Calibrate* button for lights you enable in the settings. Press twice to start; WattHound warms the light up at 100 %, switches it on and off alone (dimmable lights optionally at 100/65/40/15 %), pauses selected sync automations and restores everything afterwards, also after a restart. *Stop calibration* aborts at once.

## 0.7.0
- Measuring points: sub-meters in the settings; each device is read from the smallest meter it shows up on. Multi-phase loads are summed over their phases.
- New diagnostic sensor *Measuring Point* per device.

## 0.6.0
- Lights switched together (same moment or same automation) are measured as a group instead of being thrown away.
- Confidence takes spread and age of the measurements into account; option to count energy only from a minimum confidence.
