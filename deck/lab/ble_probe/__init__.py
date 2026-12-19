"""Isolated multi-backend BLE capability probe and passive scanner lab spike.

Strictly isolated under ``deck/lab/ble_probe/``:
- Default mode is read-only capability discovery (< 5s, zero radio state changes).
- Passive BLE scanning requires explicit opt-in (``DECK_LAB_BLE_PROBE=1`` plus ``--scan``)
  and a non-blocking exclusive ``flock`` on ``/data/adb/edge-core/ble_lab.lock``.
- Continuous WCN3680B Wi-Fi coexistence health checks sample ``wpa_supplicant`` and
  ``deck_state.json`` without modifying ``wlan0``, aborting immediately to ``STANDBY``
  on any Wi-Fi drop or backend disconnect.
- Strict ZERO-MOCK: never emits synthetic MACs, fake RSSI, or mock tracker alerts.
"""

from __future__ import annotations

from pathlib import Path

ENV_OPT_IN = "DECK_LAB_BLE_PROBE"

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = PACKAGE_DIR / "out"
DEFAULT_MATRIX_PATH = DEFAULT_OUT_DIR / "capability_matrix.json"
DEFAULT_ADS_JSONL_PATH = DEFAULT_OUT_DIR / "ble_ads.jsonl"
DEFAULT_EVENTS_JSONL_PATH = DEFAULT_OUT_DIR / "events.jsonl"
DEFAULT_STATUS_PATH = DEFAULT_OUT_DIR / "status.json"
DEFAULT_SOAK_REPORT_PATH = DEFAULT_OUT_DIR / "latest_soak.json"

DEFAULT_LOCKFILE = "/data/adb/edge-core/ble_lab.lock"
DEFAULT_DECK_STATE_PATH = "/data/adb/edge-core/deck_state.json"
DEFAULT_WPA_SOCK_PATH = "/data/misc/wifi/sockets/wlan0"
DEFAULT_SYS_BT_DIR = "/sys/class/bluetooth"
DEFAULT_SYS_USB_DIR = "/sys/bus/usb/devices"
DEFAULT_SMD_NODES = ("/dev/smd2", "/dev/smd3")

# Bounded local ring defaults (5 MiB for advertisements, 1 MiB for events)
DEFAULT_ADS_RING_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_EVENTS_RING_MAX_BYTES = 1 * 1024 * 1024

# Coexistence & graduation thresholds
DEFAULT_WIFI_FRESHNESS_SEC = 45.0
DEFAULT_COEX_POLL_SEC = 2.0
DEFAULT_DISCOVERY_CMD_TIMEOUT_SEC = 2.0
RSS_BUDGET_MB = 350.0
MIN_SOAK_DURATION_SEC = 30 * 60.0  # 1800s (30 minutes)
RSSI_MIN_DBM = -110
RSSI_MAX_DBM = -20

# Candidate backend identifiers (in preferred passive-scan selection order)
BACKEND_USB_OTG = "usb_otg"
BACKEND_LINUX_HCI = "linux_hci"
BACKEND_ANDROID_CLI = "android_cli"
BACKEND_WCNSS_SMD = "wcnss_smd"
ALL_BACKENDS = (
    BACKEND_ANDROID_CLI,
    BACKEND_LINUX_HCI,
    BACKEND_WCNSS_SMD,
    BACKEND_USB_OTG,
)
SCAN_PRIORITY_ORDER = (
    BACKEND_USB_OTG,
    BACKEND_LINUX_HCI,
    BACKEND_ANDROID_CLI,
    BACKEND_WCNSS_SMD,
)

# Discovery status taxonomy
BACKEND_VERIFIED = "verified"
BACKEND_UNAVAILABLE = "unavailable"
BACKEND_PERMISSION_DENIED = "permission_denied"

PROBE_PASS = "pass"
PROBE_FAIL = "fail"
PROBE_PERMISSION_DENIED = "permission_denied"

# Runtime state codes (ZERO-MOCK: explicit STANDBY whenever inactive or faulted)
STATE_DISCOVERY_ONLY = "DISCOVERY_ONLY"
STATE_SCANNING = "SCANNING"
STATE_STANDBY = "STANDBY"
STANDBY_OPT_IN_REQUIRED = "STANDBY_OPT_IN_REQUIRED"
STANDBY_LOCK_CONTENDED = "STANDBY_LOCK_CONTENDED"
STANDBY_LOCK_UNAVAILABLE = "STANDBY_LOCK_UNAVAILABLE"
STANDBY_NO_VERIFIED_BACKEND = "STANDBY_NO_VERIFIED_BACKEND"
STANDBY_WIFI_DROPPED = "STANDBY_WIFI_DROPPED"
STANDBY_WPA_UNRESPONSIVE = "STANDBY_WPA_UNRESPONSIVE"
STANDBY_BACKEND_DISCONNECTED = "STANDBY_BACKEND_DISCONNECTED"
STANDBY_PERMISSION_DENIED = "STANDBY_PERMISSION_DENIED"
STANDBY_SCAN_COMPLETE = "STANDBY_SCAN_COMPLETE"
STANDBY_SIGNAL_STOP = "STANDBY_SIGNAL_STOP"

# Process patterns for combined production + lab RSS accounting
PRODUCTION_PROC_PATTERNS = (
    "deck_server.py",
    "rf_collector.py",
    "rf_watchdog.py",
    "lte_watch.py",
    "lte_decode.py",
    "modem_log.py",
    "gnss_log.py",
    "qcsuper",
)
LAB_PROC_PATTERNS = (
    "ble_probe",
    "btmon",
)

UNVERIFIED_HARDWARE_ASSUMPTIONS = (
    "Android 11 cmd bluetooth_manager and dumpsys bluetooth_manager access from Ubuntu chroot",
    "Qualcomm WCNSS SMD channels /dev/smd2 and /dev/smd3 presence, permissions, and contention",
    "Kernel 3.18.140 AF_BLUETOOTH / raw HCI socket and hci0 support",
    "USB-C OTG external Bluetooth adapter enumeration (USB class e0 and hci*)",
    "2.4 GHz coexistence with wlan0 on the shared WCN3680B combo chip over a 30-minute soak",
)
