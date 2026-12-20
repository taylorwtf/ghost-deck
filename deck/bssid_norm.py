#!/usr/bin/env python3
"""Shared canonicalization helpers for Wi-Fi BSSIDs and contact keys.

Trims whitespace and lowercases Wi-Fi BSSIDs and ``w:<bssid>`` contact keys
while leaving non-Wi-Fi keys (such as LTE ``L:<pci>:<earfcn>``) unchanged.
"""

import re

_MAC_RE = re.compile(r"(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:])")


def norm_bssid(bssid):
    """Trim whitespace and lowercase a Wi-Fi BSSID string."""
    if not isinstance(bssid, str):
        return bssid
    return bssid.strip().lower()


def is_wifi_key(key):
    """Return True if key is a Wi-Fi contact key (``w:<bssid>``, case-insensitive prefix)."""
    if not isinstance(key, str):
        return False
    stripped = key.strip()
    return len(stripped) >= 2 and stripped[0] in ("w", "W") and stripped[1] == ":"


def norm_contact_key(key):
    """Canonicalize ``w:<bssid>`` contact keys; leave non-Wi-Fi keys unchanged."""
    if not is_wifi_key(key):
        return key
    stripped = key.strip()
    return "w:" + stripped[2:].strip().lower()


def norm_cipher_evt_key(key):
    """Canonicalize ``<bssid>|<cipher>`` keys used in watchdog ``cipher_evt``."""
    if not isinstance(key, str) or "|" not in key:
        return key
    raw_bssid, cipher = key.split("|", 1)
    return norm_bssid(raw_bssid) + "|" + cipher


def norm_wifi_event_data(src, kind, data):
    """Canonicalize Wi-Fi BSSIDs inside event ``data`` without altering SSIDs or non-Wi-Fi events."""
    if not isinstance(data, str):
        return data
    if kind == "NEW_BSSID":
        return norm_bssid(data)
    if kind == "WATCHLIST_SEEN":
        return norm_contact_key(data)
    if kind == "new_bss":
        stripped = data.strip()
        if not stripped:
            return data
        if " " in stripped:
            first, rest = stripped.split(" ", 1)
            if ":" in first:
                return first.lower() + " " + rest
            return data
        if ":" in stripped:
            return stripped.lower()
        return data
    is_wifi_evt = (
        src == "wifi"
        or kind == "EVIL_TWIN"
        or (isinstance(kind, str) and kind.startswith("CIPHER_"))
    )
    if is_wifi_evt:
        return _MAC_RE.sub(lambda m: m.group(0).lower(), data)
    return data
