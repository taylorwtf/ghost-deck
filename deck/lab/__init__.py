"""Offline-first, zero-mock RF and motion dataset capture & export subsystem."""

DEFAULT_LAB_DB = "/root/deck/lab/datasets.db"
DEFAULT_EXPORT_DIR = "/data/adb/edge-core/export"
DEFAULT_DECODE_STATE = "/data/adb/edge-core/decode_state.json"
DEFAULT_RF_DB = "/root/deck/rf.db"
DEFAULT_MODEM_JSONL = "/data/local/modem.jsonl"
DEFAULT_GNSS_JSONL = "/data/local/gnss.jsonl"
DEFAULT_SENSORS_JSONL = "/data/local/sensors.jsonl"
DEFAULT_RING_DIRS = ("/root/deck/lte/usb_ring", "/root/deck/lte/ring")
DEFAULT_LOCK_PATH = "/tmp/lab_capture_daemon.lock"
DEFAULT_BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"

TABLE_NAMES = (
    "sessions",
    "clock_anchors",
    "label_events",
    "wifi_scans",
    "lte_phy",
    "lte_mib",
    "gnss_obs",
    "imu_ticks",
)
