"""Shared configuration, mutable runtime paths, and low-level helpers for Ghost Deck."""

from collections import deque
import os
import sqlite3
import threading
import time

from .logging_util import RateLimitedLogger

_LOG = RateLimitedLogger("deck.config", interval=60.0)

B = "/sys/class/power_supply/battery"
Z = "/sys/block/zram0"
SENT = "/data/adb/edge-core"
DECK_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(DECK_DIR, "static")
LOGTAIL = [f"{SENT}/guard.log", "/root/deck/logs/deck.log"]
HEARTBEAT_TARGET = ("192.168.0.103", 18080)  # SUNSETSTATION brain via Mac tunnel
WEBHOOK_URL = os.environ.get("DECK_WEBHOOK_URL", "")
HA_URL = "http://192.168.137.1:8123"  # operator-authoritative; old HA IPs are banned, do not reintroduce
HA_MAP_PATH = "/map/?kiosk=1"
HA_TOKEN_FILE = f"{DECK_DIR}/ha_token"
MAP_CORE = f"{DECK_DIR}/amap_es56.js"  # apt-map core transpiled to chrome56 (esbuild); redeploy on HA core updates

DEFAULT_BIND_HOST = "127.0.0.1"
DEFAULT_PORT = 8400
DECK_TOKEN_FILE = os.environ.get("DECK_TOKEN_FILE", os.path.join(DECK_DIR, "deck_token"))
AUTH_TOKEN = None
AUTH_LOCK = threading.Lock()

RFDB = "/root/deck/rf.db"
RING_DIR = "/root/deck/lte/ring"
USB_RING = "/root/deck/lte/usb_ring"
ACKS_FILE = "/data/local/acks.json"

STATE = {
    "gov": "interactive",
    "guard": "unknown",
    "hb_ms": None,
    "hb_ok": False,
    "last_evt": deque(maxlen=12),
}
LOCK = threading.Lock()
LAST_KIOSK_TS = [0.0]


def rd(path, default=None):
    """Read and strip a text file, returning default on I/O errors."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError as exc:
        _LOG.debug("rd", exc, context=path)
        return default


def evt(src, msg):
    """Record a short operational event in the in-memory ring buffer."""
    with LOCK:
        STATE["last_evt"].append(
            {"t": time.strftime("%H:%M:%S", time.gmtime()), "src": src, "msg": msg}
        )


def s2_db():
    """Open the RF SQLite database in read-only URI mode."""
    return sqlite3.connect(f"file:{RFDB}?mode=ro", uri=True)


def wr_db():
    """Open the RF SQLite database for writing."""
    return sqlite3.connect(RFDB)
