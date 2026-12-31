DOMAIN = "watt_hound"

# Config entry keys
CONF_POWER_SENSOR = "power_sensor"
CONF_PHASE_SENSORS = "phase_sensors"
CONF_MEASURE_DELAY = "measure_delay"
CONF_CLEAN_WINDOW = "clean_window"
CONF_MIN_SAMPLES = "min_samples"
CONF_MAX_SAMPLES = "max_samples"
CONF_TRACK_LIGHTS = "track_lights"
CONF_TRACK_SWITCHES = "track_switches"
CONF_EXCLUDED_ENTITIES = "excluded_entities"
CONF_INCLUDED_ENTITIES = "included_entities"  # always tracked (besides the filters)
CONF_ONLY_INCLUDED = "only_included"  # track nothing but the included entities
CONF_LIGHT_INTEGRATIONS = "light_integrations"  # empty: lights of every integration
CONF_SWITCH_INTEGRATIONS = "switch_integrations"  # empty: switches of every integration
CONF_HISTORY_DAYS = "history_days"
CONF_VALIDATE_METERED = "validate_metered"
CONF_ENERGY_MIN_CONFIDENCE = "energy_min_confidence"
CONF_SUB_METERS = "sub_meters"
CONF_CAL_ENTITIES = "calibration_entities"
CONF_CAL_AUTOMATIONS = "calibration_automations"
CONF_CAL_LEVELS = "calibration_levels"
CAL_LEVELS_FULL = "full"  # dimmable lights: 100 % only
CAL_LEVELS_ALL = "all"  # dimmable lights: every brightness range
CONF_PARENTS = "sub_meter_parents"
CONF_WATCHDOG = "watchdog"  # section of the options, holds the CONF_WD_ keys
CONF_WD_ENABLED = "enabled"
CONF_WD_THRESHOLD = "threshold"
CONF_WD_DURATION = "duration"
CONF_WD_NIGHT_START = "night_start"
CONF_WD_NIGHT_END = "night_end"
CONF_WD_MORNING = "morning_time"
CONF_WD_EVENING = "evening_time"
CONF_WD_RISE = "night_rise"

# Defaults – tuned for a Shelly 3EM reporting every ~2s
DEFAULT_MEASURE_DELAY = 4       # seconds to wait before sampling after a switch event
DEFAULT_CLEAN_WINDOW = 6        # seconds – no other events allowed within this window
DEFAULT_MIN_SAMPLES = 3         # minimum clean measurements before exposing a value
DEFAULT_MAX_SAMPLES = 30        # rolling window size for the estimator
DEFAULT_HISTORY_DAYS = 30       # how far back "Learn from history" reads

# Plausibility limits for a single measured delta (W)
MIN_VALID_DELTA = 0.5
MAX_VALID_DELTA = 20000

# Storage
STORAGE_KEY = "watt_hound.learned"
STORAGE_VERSION = 1
SAVE_DELAY = 30  # seconds – batch writes to disk

# Sensor attribute keys
ATTR_ESTIMATED_POWER = "estimated_power"
ATTR_ON_DELTA_AVG = "on_delta_avg"
ATTR_OFF_DELTA_AVG = "off_delta_avg"
ATTR_SAMPLE_COUNT = "sample_count"
ATTR_CONFIDENCE = "confidence"
ATTR_LAST_CLEAN = "last_clean_measurement"
ATTR_DIRTY_COUNT = "dirty_count"
ATTR_PHASE = "phase"
ATTR_PHASE_SENSOR = "phase_sensor"
ATTR_POWER_BY_BRIGHTNESS = "power_by_brightness"
ATTR_REFERENCE_POWER = "reference_power"
ATTR_REFERENCE_SENSOR = "reference_sensor"
ATTR_ACCURACY = "accuracy"
ATTR_SOURCE = "source"
ATTR_SYNCED_WITH = "synced_with"
ATTR_CALIBRATION_SUGGESTED = "calibration_suggested"
ATTR_GROUP_COUNT = "group_measurements"
ATTR_MEASURING_POINT = "measuring_point"

# Usage accounting (energy / on-time): interval for running devices
USAGE_INTERVAL = 60  # seconds

# Measuring points (phases, sub-meters): a point "sees" a device's change if
# it shows at least SEE_SHARE of the house change. A device is located at the
# points that saw at least POINT_MIN_SHARE of its POINT_MIN_VOTES+ measurements.
SEE_SHARE = 0.25
POINT_MIN_VOTES = 2
POINT_MIN_SHARE = 0.6

# Dimmable lights: power is learned separately in this many brightness ranges
BRIGHTNESS_BUCKETS = 4

# Changed device: this many clean measurements in a row that are more than
# CHANGE_SHARE (and CHANGE_MIN_W) off the learned value, and within
# CHANGE_SPREAD of each other, replace the learned value.
CHANGE_CONFIRM = 3
CHANGE_SHARE = 0.3
CHANGE_MIN_W = 3.0
CHANGE_SPREAD = 1.25
EVENT_POWER_CHANGED = "watt_hound_power_changed"

# Synced lights: switch events of several devices this close together (s), or
# of one automation run / scene up to the clean window apart, are measured as
# one group. Partners shown as "synced_with" switch together at least this
# share of the time.
SYNC_GAP = 2.0
SYNC_SHARE = 0.8
SYNC_MIN_EVENTS = 3
SYNC_WINDOW = 50  # counts are halved here, so old habits fade
# Groups (see synced.py): a pair that is one stays one down to this share
SYNC_LEAVE_SHARE = 0.6

# Where a device's power comes from
SOURCE_MEASURED = "measured"  # switched alone often enough
SOURCE_SOLVED = "solved"  # from group measurements and the other members
SOURCE_ESTIMATED = "estimated"  # share of a group sum, members never seen apart
SOLVED_CONFIDENCE = 0.8  # confidence factor for solved values
ESTIMATED_CONFIDENCE = 0.3  # confidence cap for estimated shares

# Confidence: measurements older than AGE_FULL_DAYS count less, down to
# AGE_MIN_FACTOR at AGE_ZERO_DAYS
AGE_FULL_DAYS = 30
AGE_ZERO_DAYS = 180
AGE_MIN_FACTOR = 0.5

# Loads that are not learned but disturb (see disturb.py)
LOAD_MOVE_MIN_W = 3.0  # a metered device moving less than this is ignored ...
LOAD_MOVE_SHARE = 0.1  # ... or less than this share of the measured change
COMPANION_SHARE = 0.8  # something that moves with a device this often belongs to it
COMPANION_MIN_EVENTS = 3  # ... seen in at least this many measurements
COMPANION_WINDOW = 50  # counts are halved here, so old habits fade
NOISE_QUANTILE = 0.9  # background noise: 90 % of the quiet samples move less
NOISE_MIN_SAMPLES = 30  # one per minute without switch actions
NOISE_MAX_SAMPLES = 240
UNREST_MIN_W = 3.0  # movement before a switch action below this never matters
UNREST_SHARE = 0.1  # ... nor below this share of the measured change

# Base load watchdog (see watchdog.py)
WD_DEFAULTS = {
    CONF_WD_ENABLED: True,
    CONF_WD_THRESHOLD: 100,  # W above the base load
    CONF_WD_DURATION: 60,  # minutes
    CONF_WD_NIGHT_START: "23:00:00",
    CONF_WD_NIGHT_END: "05:00:00",
    CONF_WD_MORNING: "07:00:00",
    CONF_WD_EVENING: "22:00:00",
    CONF_WD_RISE: 20,  # W more per hour of the night than weeks ago
}
EVENT_BASE_LOAD_HIGH = f"{DOMAIN}_base_load_high"
EVENT_NIGHT_SUMMARY = f"{DOMAIN}_night_summary"
EVENT_EVENING_HIGH = f"{DOMAIN}_evening_high"
EVENT_NIGHT_RISE = f"{DOMAIN}_night_consumption_high"
WD_LOW_QUANTILE = 0.1  # low value: 10 % of the minutes are at or below it
WD_LEARN_MINUTES = 180  # the last hours of the night give the base load
WD_NIGHTS = 14  # base load = median of this many nights
WD_MIN_NIGHTS = 3
WD_EVENING_MINUTES = 30  # evening value: median of the half hour before
WD_EVENINGS = 28
WD_MIN_EVENINGS = 5
WD_EVENING_QUANTILE = 0.9  # "high" also means: above 90 % of the past evenings
WD_COVERAGE = 0.8  # share of the minutes that need a value
WD_END_SHARE = 0.7  # over once the excess is below this share of the threshold
WD_POINT_SHARE = 0.6  # a point is named if it shows this share of the excess
WD_STALE_MINUTES = 15  # no report of any mains sensor for this long: stuck

# Night consumption (see nights.py)
NC_EARLIEST = "20:00:00"  # the night never begins before this, nor before sunset
NC_MIDDLE = "03:00:00"  # lamps on at this time in most nights are always on
NC_DARK_MINUTES = 30  # lights off for this long: the night has begun
NC_ACTIVITY_MINUTES = 10  # something stays on for this long: someone is up
NC_MIN_HOURS = 3
NC_STALE_MINUTES = 60  # recorded value unchanged for this long: meter stuck
NC_CATCH_UP_DAYS = 14  # nights read from the recorder at most
NC_KEEP_DAYS = 60
NC_RECENT_DAYS = 7
NC_MIN_RECENT = 4
NC_REFERENCE_FROM = 28  # compared with the nights this many days ago ...
NC_REFERENCE_TO = 56  # ... to this many
NC_REFERENCE_NIGHTS = 28
NC_MIN_REFERENCE = 14
NC_SHARE = 0.1  # report at least this share above the reference

# Timing check (reads the recorder history, suggests, never changes anything)
TIMING_DAYS = 10  # recorder keeps raw states 10 days by default
TIMING_ISOLATION_BEFORE = 10  # s without other switch actions before ...
TIMING_ISOLATION_AFTER = 30  # ... and after an action that is looked at
TIMING_SETTLE_FROM = 15  # s after the action: the meter has settled from here ...
TIMING_SETTLE_TO = 25  # ... to here
TIMING_MIN_STEP = 3.0  # W: smaller changes cannot be timed
TIMING_REACH_SHARE = 0.8  # the change counts as arrived at this share ...
TIMING_HOLD_SHARE = 0.6  # ... if it stays above this share afterwards
TIMING_MARGIN = 1.0  # s added to the 90 % quantile of the reaction times
TIMING_MIN_EVENTS = 8  # clear switch actions needed for a suggestion

# Calibration (the only time WattHound switches anything, started by hand)
CAL_WARMUP = 60  # s at 100 % before the first measurement (LED drivers drift)
CAL_FULL_MEASUREMENTS = 5  # off/on measurements at 100 % after the warm-up
CAL_DIM_STEPS = (65, 40, 15)  # % after 100 %, one per lower brightness range
CAL_CHAIN_RUNS = 2  # dimming chains 100 → 65 → 40 → 15 → off
CAL_CHECK_RUNS = 2  # direct on/off at the lowest step, as a check
CAL_MIN_PAUSE = 5.0  # s between two switch actions of one light, at least
CAL_MAX_ENTITIES = 8  # lights per run
CAL_MAX_SWITCHES = 160  # switch actions per run
CAL_TIME_LIMIT = 45 * 60  # s for the whole run
CAL_MAX_DISTURBED = 6  # failed measurements before giving up
CAL_METER_TIMEOUT = 15.0  # s to wait for the meter to show a switch action
CAL_SETTLE = 2.0  # s after the meter showed it, for late phases and drivers
CAL_STEP_ESTIMATE = 8.0  # s per measured step, for the plan's duration
CAL_CONFIRM_SECONDS = 600  # the plan can be confirmed in the dialog this long
CAL_BRIGHTNESS_TOLERANCE = 13  # of 255: a light reporting this close is fine

# Suggesting a calibration (see suggest.py), never started by itself
SUGGEST_CONFIDENCE = 0.6  # below this, as in the dashboard's "Still learning"
SUGGEST_MIN_SWITCHES = 10  # the device had its chance to be learned
SUGGEST_QUIET_DAYS = 30  # after a calibration
SUGGEST_EVERY_DAYS = 7  # at most one notification in this time
SUGGEST_HOUR = 10  # local time of the daily check

# Accuracy check: learned/reference outside this band hints at the timing
TIMING_HINT_LOW = 0.85
TIMING_HINT_HIGH = 1.15


def power_sensors(config: dict) -> list[str]:
    """Power sensor(s) of an entry: a list since 0.2, a single id before."""
    value = config.get(CONF_POWER_SENSOR)
    if isinstance(value, str):
        return [value]
    return list(value or [])
