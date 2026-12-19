#!/usr/bin/env python3
"""Shared zero-dependency configuration loader for Ghost Deck.

Loads optional KEY=VALUE entries from DECK_CONFIG (default /etc/ghost-deck.env)
using only the Python standard library, then applies os.environ overrides with
higher precedence, falling back to canonical tablet chroot defaults.
"""

import os

DEFAULT_CONFIG_PATH = "/etc/ghost-deck.env"

DEFAULTS = {
    "DECK_DIR": "/root/deck",
    "DECK_DATA_DIR": "/data/local",
    "DECK_STATE_DIR": "/data/adb/edge-core",
    "DECK_CHROOT_DIR": "/data/local/linux",
    "DECK_HA_URL": "http://192.168.137.1:8123",
    "DECK_HEARTBEAT_HOST": "192.168.0.103",
    "DECK_HEARTBEAT_PORT": "18080",
    "DECK_HERMES_URL": "http://172.20.10.5:8321",
    "DECK_NTP_HOST": "129.6.1.1",
    "DECK_RNDIS_CIDR": "10.77.77.2/24",
}


def parse_env_file(path):
    """Parse plain KEY=VALUE lines from an env file without executing code."""
    parsed = {}
    if not path:
        return parsed
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return parsed

    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        if not key or not (key[0].isalpha() or key[0] == "_"):
            continue
        if not all(ch.isalnum() or ch == "_" for ch in key):
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        parsed[key] = val
    return parsed


def load_config(config_path=None, environ=None):
    """Resolve configuration with precedence: environ > config file > DEFAULTS."""
    env = os.environ if environ is None else environ
    cfg_path = config_path if config_path is not None else env.get("DECK_CONFIG", DEFAULT_CONFIG_PATH)

    values = dict(DEFAULTS)
    file_vals = parse_env_file(cfg_path)
    for key, val in file_vals.items():
        if val != "":
            values[key] = val

    for key in list(values.keys()):
        env_val = env.get(key)
        if env_val is not None and env_val != "":
            values[key] = env_val

    return values


def _parse_port(raw_val, default=18080):
    try:
        port = int(str(raw_val).strip())
        if 1 <= port <= 65535:
            return port
    except (TypeError, ValueError):
        pass
    return default


def reload(config_path=None, environ=None):
    """(Re)load module-level configuration attributes."""
    global CONFIG_FILE
    global DECK_DIR, DECK_DATA_DIR, DECK_STATE_DIR, DECK_CHROOT_DIR
    global DECK_HA_URL, HA_URL
    global DECK_HEARTBEAT_HOST, HEARTBEAT_HOST
    global DECK_HEARTBEAT_PORT, HEARTBEAT_PORT, HEARTBEAT_TARGET
    global DECK_HERMES_URL, HERMES_URL
    global DECK_NTP_HOST, NTP_HOST
    global DECK_RNDIS_CIDR, RNDIS_CIDR, RNDIS_IP
    global RFDB, LOG_DIR, DECK_LOG, DATA_LOG
    global LTE_DIR, RING_DIR, USB_RING_DIR, QCS_DIR, PYLIBS_DIR
    global HA_TOKEN_FILE, OUI_FILE, SIDE_STATE
    global WIFI_SOCKETS_DIR, CHROOT_WIFI_SOCKETS_DIR

    env = os.environ if environ is None else environ
    CONFIG_FILE = config_path if config_path is not None else env.get("DECK_CONFIG", DEFAULT_CONFIG_PATH)
    cfg = load_config(config_path=CONFIG_FILE, environ=env)

    DECK_DIR = cfg["DECK_DIR"]
    DECK_DATA_DIR = cfg["DECK_DATA_DIR"]
    DECK_STATE_DIR = cfg["DECK_STATE_DIR"]
    DECK_CHROOT_DIR = cfg["DECK_CHROOT_DIR"]

    DECK_HA_URL = cfg["DECK_HA_URL"]
    HA_URL = DECK_HA_URL

    DECK_HEARTBEAT_HOST = cfg["DECK_HEARTBEAT_HOST"]
    HEARTBEAT_HOST = DECK_HEARTBEAT_HOST
    HEARTBEAT_PORT = _parse_port(cfg["DECK_HEARTBEAT_PORT"], 18080)
    DECK_HEARTBEAT_PORT = HEARTBEAT_PORT
    HEARTBEAT_TARGET = (HEARTBEAT_HOST, HEARTBEAT_PORT)

    DECK_HERMES_URL = cfg["DECK_HERMES_URL"]
    HERMES_URL = DECK_HERMES_URL

    DECK_NTP_HOST = cfg["DECK_NTP_HOST"]
    NTP_HOST = DECK_NTP_HOST

    DECK_RNDIS_CIDR = cfg["DECK_RNDIS_CIDR"]
    RNDIS_CIDR = DECK_RNDIS_CIDR
    RNDIS_IP = RNDIS_CIDR.split("/", 1)[0]

    RFDB = os.path.join(DECK_DIR, "rf.db")
    LOG_DIR = os.path.join(DECK_DIR, "logs")
    DECK_LOG = os.path.join(LOG_DIR, "deck.log")
    DATA_LOG = os.path.join(DECK_DATA_DIR, "deck.log")
    LTE_DIR = os.path.join(DECK_DIR, "lte")
    RING_DIR = os.path.join(LTE_DIR, "ring")
    USB_RING_DIR = os.path.join(LTE_DIR, "usb_ring")
    QCS_DIR = os.path.join(LTE_DIR, "qcsuper")
    PYLIBS_DIR = os.path.join(DECK_DIR, "pylibs")
    HA_TOKEN_FILE = os.path.join(DECK_DIR, "ha_token")
    OUI_FILE = os.path.join(DECK_DIR, "oui.txt")
    SIDE_STATE = os.path.join(DECK_DATA_DIR, "tmp", "rf_state.json")
    WIFI_SOCKETS_DIR = "/data/misc/wifi/sockets"
    CHROOT_WIFI_SOCKETS_DIR = os.path.join(DECK_CHROOT_DIR, "data", "misc", "wifi", "sockets")
    return cfg


def deck_path(*parts):
    return os.path.join(DECK_DIR, *parts)


def data_path(*parts):
    return os.path.join(DECK_DATA_DIR, *parts)


def state_path(*parts):
    return os.path.join(DECK_STATE_DIR, *parts)


def chroot_path(*parts):
    return os.path.join(DECK_CHROOT_DIR, *parts)


reload()
