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
CONF_HISTORY_DAYS = "history_days"
CONF_VALIDATE_METERED = "validate_metered"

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

# Usage accounting (energy / on-time): interval for running devices
USAGE_INTERVAL = 60  # seconds

# Phase detection: votes needed, and share of votes the leading phase needs
PHASE_MIN_VOTES = 2
PHASE_MIN_SHARE = 0.6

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

# Accuracy check: learned/reference outside this band hints at the timing
TIMING_HINT_LOW = 0.85
TIMING_HINT_HIGH = 1.15


def power_sensors(config: dict) -> list[str]:
    """Power sensor(s) of an entry: a list since 0.2, a single id before."""
    value = config.get(CONF_POWER_SENSOR)
    if isinstance(value, str):
        return [value]
    return list(value or [])
