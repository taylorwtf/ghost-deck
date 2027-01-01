#!/usr/bin/env python3
"""Shared watch-key parser and validator for deck_server.py and rf_watchdog.py.

Supported formats:
- ``w:<bssid>``: Wi-Fi BSSID watch key (normalized to lowercase BSSID)
- ``c:<pci>:<earfcn>``: frequency-qualified LTE cell watch key
- ``c:<pci>``: legacy PCI-only LTE cell watch key
- ``L:<pci>:<earfcn>``: field waterfall / legacy LTE track key
"""


def parse_lte_pci(raw):
    """Parse an LTE Physical Cell Identity (0..503) or return None."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 <= raw <= 503 else None
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned and cleaned.isascii() and cleaned.isdigit():
            val = int(cleaned)
            return val if 0 <= val <= 503 else None
    return None


def parse_lte_earfcn(raw):
    """Parse a non-negative LTE EARFCN integer or return None."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned and cleaned.isascii() and cleaned.isdigit():
            return int(cleaned)
    return None


def parse_watch_key(raw_key):
    """Parse and validate a watch key.

    Returns a dict with keys ``kind``, ``canonical``, ``bssid``, ``pci``,
    ``earfcn``, and ``legacy``, or ``None`` if invalid.
    """
    parsed, _ = validate_watch_key(raw_key)
    return parsed


def validate_watch_key(raw_key):
    """Validate and parse a watch key.

    Returns ``(parsed_dict, None)`` on success, or ``(None, error_message)``
    on failure.
    """
    if not isinstance(raw_key, str):
        return None, "invalid watch key: must be a non-empty string"
    k = raw_key.strip()
    if not k:
        return None, "invalid watch key: empty key"

    if k.startswith("w:"):
        bssid = k[2:].strip().lower()
        if not bssid or bssid == "?" or any(ch.isspace() for ch in bssid):
            return None, f"invalid Wi-Fi watch key: {k!r}"
        return (
            {
                "kind": "wifi",
                "canonical": f"w:{bssid}",
                "bssid": bssid,
                "pci": None,
                "earfcn": None,
                "legacy": False,
            },
            None,
        )

    if k.startswith("c:"):
        parts = k.split(":")
        if len(parts) == 2:
            pci = parse_lte_pci(parts[1])
            if pci is None:
                return None, f"invalid LTE PCI in watch key: {k!r}"
            return (
                {
                    "kind": "lte_pci",
                    "canonical": f"c:{pci}",
                    "bssid": None,
                    "pci": pci,
                    "earfcn": None,
                    "legacy": True,
                },
                None,
            )
        if len(parts) == 3:
            pci = parse_lte_pci(parts[1])
            earfcn = parse_lte_earfcn(parts[2])
            if pci is None or earfcn is None:
                return None, f"invalid LTE composite watch key: {k!r}"
            return (
                {
                    "kind": "lte_exact",
                    "canonical": f"c:{pci}:{earfcn}",
                    "bssid": None,
                    "pci": pci,
                    "earfcn": earfcn,
                    "legacy": False,
                },
                None,
            )
        return None, f"invalid LTE watch key format: {k!r}"

    if k.startswith("L:"):
        parts = k.split(":")
        if len(parts) == 3:
            pci = parse_lte_pci(parts[1])
            earfcn = parse_lte_earfcn(parts[2])
            if pci is not None and earfcn is not None:
                return (
                    {
                        "kind": "lte_track",
                        "canonical": f"L:{pci}:{earfcn}",
                        "bssid": None,
                        "pci": pci,
                        "earfcn": earfcn,
                        "legacy": False,
                    },
                    None,
                )
        return None, f"invalid LTE track watch key: {k!r}"

    return None, f"unsupported watch key prefix: {k!r}"
