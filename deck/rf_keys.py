#!/usr/bin/env python3
"""Shared canonical key normalization helpers for Wi-Fi BSSIDs and contact keys."""


def normalize_bssid(bssid):
    """Normalize a Wi-Fi BSSID to stripped lowercase; return '' for non-strings."""
    if not isinstance(bssid, str):
        return ""
    return bssid.strip().lower()


def normalize_contact_key(key):
    """Normalize Wi-Fi ('w:') contact keys to stripped lowercase; preserve other keys."""
    if not isinstance(key, str):
        return key
    stripped = key.strip()
    if stripped.startswith("w:"):
        return "w:" + stripped[2:].strip().lower()
    return key


def normalize_cipher_evt_key(key):
    """Normalize the BSSID prefix of a watchdog cipher_evt key ('<bssid>|<cipher>')."""
    if not isinstance(key, str) or "|" not in key:
        return key
    bssid, rest = key.split("|", 1)
    return f"{bssid.strip().lower()}|{rest}"
