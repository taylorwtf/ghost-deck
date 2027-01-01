#!/usr/bin/env python3
"""scout_ingest.py — Pull-based wireless adb Scout cellular + GNSS collector.

Polls a configured Scout Android handset (e.g. LineageOS 22.2 with rooted
wireless adb) over `adb connect` + `adb -s <target> shell dumpsys ...` with
zero Scout-side deployment:
  * `dumpsys telephony.registry` -> LTE serving/neighbor CellIdentity + signal
  * `dumpsys location` -> freshest valid GNSS fix (reusing gnss_log.parse_fixes
    plus Android 12-15 `Location Providers:` -> `last location=` support)

Fused survey records are written to a size-bounded rotating JSONL log
(/data/local/scout.jsonl). Valid GPS fixes are inserted into rf.db `gnss`
(serving /api/export/gnss and /api/export/geojson), valid cellular snapshots
into rf.db `cells` (serving deck_server.lte_truth()), and state/cell transitions
into rf.db `events` with src='scout_ingest'.

Zero synthetic telemetry: when Scout is unconfigured, disconnected, unreachable,
or omits fields, absent fields stay null and zero `gnss`/`cells` rows are written.
"""

import contextlib
import errno
import fcntl
import json
import math
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time

for _p in (os.path.dirname(os.path.abspath(__file__)), "/root/deck"):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)

import gnss_log
import heartbeat
import trusted_io
from state_io import RotatingJsonlWriter
try:
    from rfdb_fleet import get_local_node_id, table_has_column
except ImportError:  # pragma: no cover - package import path
    from deck.rfdb_fleet import get_local_node_id, table_has_column

CADENCE_S = 10.0
MIN_CADENCE_S = 1.0
MAX_CADENCE_S = 3600.0
ADB_CONNECT_TIMEOUT_S = 10.0
ADB_CMD_TIMEOUT_S = 15.0
MAX_BACKOFF_S = 120.0
PROVIDER_FRESHNESS_WINDOW_MS = 30000
HEARTBEAT_S = 600.0

OUT = "/data/local/scout.jsonl"
MAX_LOG_BYTES = 10 * 1024 * 1024
LOG_BACKUPS = 1
LOCK = "/root/deck/scout_ingest.lock"
RFDB = "/root/deck/rf.db"
CONFIG_PATH = "/data/adb/edge-core/scout_config.json"

SRC_NAME = "scout_ingest"

# Android CellInfo.UNAVAILABLE == Integer.MAX_VALUE (2147483647)
ANDROID_UNAVAILABLE = 2147483647
ANDROID_MIN_INT = -2147483648

# 3GPP TS 36.101 Table 5.7.3-1 downlink EARFCN bands:
# (N_Offs_DL, N_DL_high, F_DL_low_MHz, band_label)
_LTE_EARFCN_BANDS = (
    (0, 599, 2110.0, "B1"),
    (600, 1199, 1930.0, "B2"),
    (1200, 1949, 1805.0, "B3"),
    (1950, 2399, 2110.0, "B4"),
    (2400, 2649, 869.0, "B5"),
    (2750, 3449, 2620.0, "B7"),
    (3450, 3799, 925.0, "B8"),
    (5010, 5179, 729.0, "B12"),
    (5180, 5279, 746.0, "B13"),
    (5280, 5379, 758.0, "B14"),
    (5730, 5849, 734.0, "B17"),
    (6150, 6449, 791.0, "B20"),
    (8040, 8689, 1930.0, "B25"),
    (8690, 9039, 859.0, "B26"),
    (9210, 9659, 758.0, "B28"),
    (9770, 9869, 2350.0, "B30"),
    (37750, 38249, 2570.0, "B38"),
    (39650, 41589, 2496.0, "B41"),
    (41590, 43589, 3400.0, "B42"),
    (43590, 45589, 3600.0, "B43"),
    (55240, 56739, 3550.0, "B48"),
    (66436, 67335, 2110.0, "B66"),
    (68586, 68935, 617.0, "B71"),
)

_TARGET_RE = re.compile(r"^(?:\[[0-9A-Fa-f:]+\]|[A-Za-z0-9][A-Za-z0-9._-]*)(?::(\d{1,5}))?$")

_ADB_ERROR_MARKERS = (
    "cannot connect",
    "failed to connect",
    "unable to connect",
    "connection refused",
    "no route to host",
    "network is unreachable",
    "device offline",
    "not found",
    "unauthorized",
    "error:",
    "protocol fault",
)

_PROVIDER_PRIORITY = {
    "gps": 4,
    "fused": 3,
    "network": 2,
    "passive": 1,
}

_STOP_REQUESTED = False


def _handle_stop_signal(_signum, _frame):
    global _STOP_REQUESTED
    _STOP_REQUESTED = True


def _parse_positive_float(raw, default, min_val=0.1, max_val=None):
    if raw is None:
        return default
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val) or val < min_val:
        return default
    if max_val is not None and val > max_val:
        return max_val
    return val


def validate_adb_target(raw):
    """Return normalized wireless adb target (e.g. '192.168.43.1:5555') or None."""
    if not isinstance(raw, str):
        return None
    target = raw.strip()
    if not target or target.startswith("-"):
        return None
    m = _TARGET_RE.match(target)
    if not m:
        return None
    port_str = m.group(1)
    if port_str is not None:
        port = int(port_str)
        if not (1 <= port <= 65535):
            return None
    return target


def resolve_adb_bin(configured=None):
    if isinstance(configured, str) and configured.strip():
        return configured.strip()
    env_bin = os.environ.get("SCOUT_ADB_BIN", "").strip()
    if env_bin:
        return env_bin
    found = shutil.which("adb")
    if found:
        return found
    for candidate in ("/usr/bin/adb", "/system/bin/adb"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return "adb"


def load_scout_config(config_path=None, require_root_owner=None):
    """Load Scout collector config from env vars and/or root-owned trusted JSON.

    Returns dict:
        {
            "target": str or None,
            "cadence_s": float,
            "adb_timeout_s": float,
            "adb_connect_timeout_s": float,
            "adb_bin": str,
            "source": "env" | "config_file" | "unconfigured",
            "error": str or None,
        }
    """
    cfg_path = config_path or os.environ.get("SCOUT_CONFIG") or CONFIG_PATH
    file_data = {}
    config_err = None

    if cfg_path and os.path.lexists(cfg_path):
        try:
            loaded = trusted_io.read_trusted_json(
                cfg_path, require_root_owner=require_root_owner
            )
            if isinstance(loaded, dict):
                file_data = loaded
            else:
                config_err = "config root must be a JSON object"
        except Exception as exc:
            config_err = "trusted config rejected (%s): %s" % (cfg_path, exc)

    env_target_raw = os.environ.get("SCOUT_ADB_TARGET")
    target = None
    source = "unconfigured"
    if env_target_raw is not None and env_target_raw.strip():
        target = validate_adb_target(env_target_raw)
        if target is not None:
            source = "env"
        else:
            config_err = "invalid SCOUT_ADB_TARGET value"
    elif "target" in file_data:
        target = validate_adb_target(file_data.get("target"))
        if target is not None:
            source = "config_file"
        elif file_data.get("target"):
            config_err = "invalid target in %s" % cfg_path

    cadence_raw = os.environ.get("SCOUT_CADENCE_S")
    if cadence_raw is None or not str(cadence_raw).strip():
        cadence_raw = file_data.get("cadence_s")
    cadence_s = _parse_positive_float(
        cadence_raw, CADENCE_S, min_val=MIN_CADENCE_S, max_val=MAX_CADENCE_S
    )

    timeout_raw = os.environ.get("SCOUT_ADB_TIMEOUT_S")
    if timeout_raw is None or not str(timeout_raw).strip():
        timeout_raw = file_data.get("adb_timeout_s")
    adb_timeout_s = _parse_positive_float(
        timeout_raw, ADB_CMD_TIMEOUT_S, min_val=1.0, max_val=120.0
    )

    connect_timeout_raw = os.environ.get("SCOUT_ADB_CONNECT_TIMEOUT_S")
    if connect_timeout_raw is None or not str(connect_timeout_raw).strip():
        connect_timeout_raw = file_data.get("adb_connect_timeout_s")
    adb_connect_timeout_s = _parse_positive_float(
        connect_timeout_raw, ADB_CONNECT_TIMEOUT_S, min_val=1.0, max_val=60.0
    )

    adb_bin = resolve_adb_bin(file_data.get("adb_bin"))

    return {
        "target": target,
        "cadence_s": cadence_s,
        "adb_timeout_s": adb_timeout_s,
        "adb_connect_timeout_s": adb_connect_timeout_s,
        "adb_bin": adb_bin,
        "source": source,
        "error": config_err,
    }


def earfcn_to_band(earfcn):
    if isinstance(earfcn, bool) or not isinstance(earfcn, int):
        return None
    for lo, hi, _f_low, band in _LTE_EARFCN_BANDS:
        if lo <= earfcn <= hi:
            return band
    return None


def earfcn_to_mhz(earfcn):
    if isinstance(earfcn, bool) or not isinstance(earfcn, int):
        return None
    for lo, hi, f_low, _band in _LTE_EARFCN_BANDS:
        if lo <= earfcn <= hi:
            return round(f_low + 0.1 * (earfcn - lo), 1)
    return None


def _iter_braced_blocks(text, prefix):
    """Yield (start_idx, end_idx, body_str) for each `prefix{...}` balanced block."""
    if not text:
        return
    idx = 0
    plen = len(prefix)
    n = len(text)
    while idx < n:
        pos = text.find(prefix, idx)
        if pos == -1:
            break
        brace_start = text.find("{", pos + plen)
        if brace_start == -1:
            break
        # Allow only optional whitespace between prefix and '{'
        between = text[pos + plen : brace_start]
        if between.strip():
            idx = pos + plen
            continue
        depth = 0
        end = -1
        for i in range(brace_start, n):
            ch = text[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        if end == -1:
            # Unterminated block at EOF; yield remainder so partial dumps still parse safely
            yield (pos, n, text[brace_start + 1 :])
            break
        yield (pos, end + 1, text[brace_start + 1 : end])
        idx = end + 1


def _parse_bounded_int(raw, min_val, max_val):
    if raw is None:
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    if val == ANDROID_UNAVAILABLE or val == ANDROID_MIN_INT:
        return None
    if val < min_val or val > max_val:
        return None
    return val


def _extract_int(pat, text, min_val, max_val):
    m = re.search(pat, text)
    if not m:
        return None
    return _parse_bounded_int(m.group(1), min_val, max_val)


def _extract_plmn_part(pat, text):
    m = re.search(pat, text)
    if not m:
        return None
    val = m.group(1).strip()
    if not val or not val.isdigit() or len(val) not in (2, 3):
        return None
    return val


def _extract_band_from_identity(text):
    m = re.search(r"\bmBands=\[([^\]]*)\]", text)
    if not m:
        return None
    nums = re.findall(r"\d+", m.group(1))
    for raw in nums:
        try:
            b = int(raw)
        except ValueError:
            continue
        if 1 <= b <= 256:
            return "B%d" % b
    return None


def _parse_cell_identity_lte(body):
    pci = _extract_int(r"\bmPci=\s*(-?\d+)", body, 0, 503)
    earfcn = _extract_int(r"\bmEarfcn=\s*(-?\d+)", body, 0, 262143)
    ci = _extract_int(r"\bmCi=\s*(-?\d+)", body, 0, 268435455)
    tac = _extract_int(r"\bmTac=\s*(-?\d+)", body, 0, 65535)
    mcc = _extract_plmn_part(r"\bmMcc(?:Str)?=\s*([0-9]{3})\b", body)
    mnc = _extract_plmn_part(r"\bmMnc(?:Str)?=\s*([0-9]{2,3})\b", body)
    band = _extract_band_from_identity(body) or earfcn_to_band(earfcn)
    dl_mhz = earfcn_to_mhz(earfcn)
    return {
        "pci": pci,
        "earfcn": earfcn,
        "band": band,
        "dl_mhz": dl_mhz,
        "ci": ci,
        "tac": tac,
        "mcc": mcc,
        "mnc": mnc,
    }


def _parse_signal_strength_lte(text):
    if not text:
        return {"rsrp": None, "rsrq": None, "rssi": None}
    rsrp = _extract_int(r"\brsrp=\s*(-?\d+)", text, -140, -43)
    rsrq = _extract_int(r"\brsrq=\s*(-?\d+)", text, -34, 3)
    rssi = _extract_int(r"\brssi=\s*(-?\d+)", text, -140, -20)
    return {"rsrp": rsrp, "rsrq": rsrq, "rssi": rssi}


def _parse_registered_flag(header_text):
    m = re.search(r"\bmRegistered=\s*(YES|NO|true|false)\b", header_text, re.IGNORECASE)
    if m:
        return m.group(1).lower() in ("yes", "true")
    conn_m = re.search(r"\bmCellConnectionStatus=\s*(\d+)", header_text)
    if conn_m:
        return int(conn_m.group(1)) in (1, 2)
    return None


def _cell_richness(cell):
    return sum(
        1
        for k in ("pci", "earfcn", "ci", "tac", "mcc", "mnc", "rsrp", "rsrq", "rssi", "band")
        if cell.get(k) is not None
    )


_LIVE_STATE_STOP_RE = re.compile(r"^[ \t]*(?:Local Logs|mListenLog):", re.MULTILINE)
_PHONE_SECTION_RE = re.compile(r"^[ \t]*Phone Id=\d+\b", re.MULTILINE)
_REG_STATE_FIELD_RE = re.compile(r"\bm(?:Voice|Data)RegState=")
_REG_STATE_IN_SERVICE_RE = re.compile(
    r"\bm(?:Voice|Data)RegState=\s*0\b(?:\s*\(\s*IN_SERVICE\s*\))?"
)
_NRI_REG_STATE_RE = re.compile(r"\bregistrationState=\s*([A-Z_]+)")
_ACTIVE_REG_STATES = ("HOME", "ROAMING")
_LEGACY_SERVICE_IN_SERVICE_RE = re.compile(r"\bmServiceState=\s*(?:0\s+\d+|\d+\s+0)\b")


def _extract_live_telephony_state(text):
    """Return only the live-state prefix before historical Local Logs / mListenLog."""
    if not text or not isinstance(text, str):
        return ""
    m = _LIVE_STATE_STOP_RE.search(text)
    if m:
        return text[: m.start()]
    return text


def _split_phone_sections(live_text):
    """Split live telephony state into per-phone chunks on line-leading `Phone Id=<n>`."""
    if not live_text:
        return []
    matches = list(_PHONE_SECTION_RE.finditer(live_text))
    if not matches:
        return [live_text]
    sections = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(live_text)
        sections.append(live_text[m.start() : end])
    return sections


def _iter_active_fallback_identities(phone_section):
    """Yield CellIdentityLte block bodies from a phone section only when actively registered."""
    ss_blocks = list(_iter_braced_blocks(phone_section, "mServiceState="))
    if ss_blocks:
        for _s, _e, ss_body in ss_blocks:
            has_reg_field = bool(_REG_STATE_FIELD_RE.search(ss_body))
            in_service = bool(_REG_STATE_IN_SERVICE_RE.search(ss_body))
            if has_reg_field and not in_service:
                continue

            nri_blocks = list(_iter_braced_blocks(ss_body, "NetworkRegistrationInfo"))
            if nri_blocks:
                for _ns, _ne, nri_body in nri_blocks:
                    reg_m = _NRI_REG_STATE_RE.search(nri_body)
                    if reg_m:
                        if reg_m.group(1) not in _ACTIVE_REG_STATES:
                            continue
                    elif not in_service:
                        continue
                    for _is, _ie, id_body in _iter_braced_blocks(nri_body, "CellIdentityLte:"):
                        yield id_body
            else:
                reg_states = _NRI_REG_STATE_RE.findall(ss_body)
                if reg_states:
                    if not any(st in _ACTIVE_REG_STATES for st in reg_states):
                        continue
                elif not in_service:
                    continue
                for _is, _ie, id_body in _iter_braced_blocks(ss_body, "CellIdentityLte:"):
                    yield id_body
        return

    # Non-braced fallback (e.g. legacy mServiceState line): require explicit active service
    has_reg_field = bool(_REG_STATE_FIELD_RE.search(phone_section))
    in_service = bool(
        _REG_STATE_IN_SERVICE_RE.search(phone_section)
        or _LEGACY_SERVICE_IN_SERVICE_RE.search(phone_section)
    )
    if has_reg_field and not in_service:
        return
    reg_states = _NRI_REG_STATE_RE.findall(phone_section)
    if reg_states:
        if not any(st in _ACTIVE_REG_STATES for st in reg_states):
            return
    elif not in_service:
        return
    for _is, _ie, id_body in _iter_braced_blocks(phone_section, "CellIdentityLte:"):
        yield id_body


def parse_telephony_cells(text):
    """Parse LTE serving and neighbor cells from `dumpsys telephony.registry`.

    Returns a list of cell dicts. Absent or Android UNAVAILABLE (2147483647)
    fields stay None. Never fabricates values.
    """
    live_text = _extract_live_telephony_state(text)
    if not live_text:
        return []

    parsed = []

    for section in _split_phone_sections(live_text):
        section_cells = []

        # 1. Primary path: CellInfoLte:{ ... CellIdentityLte:{...} CellSignalStrengthLte:... }
        for _start, _end, info_body in _iter_braced_blocks(section, "CellInfoLte:"):
            id_blocks = list(_iter_braced_blocks(info_body, "CellIdentityLte:"))
            if not id_blocks:
                continue
            id_start, id_end, id_body = id_blocks[0]
            header = info_body[:id_start]
            tail = info_body[id_end:]

            ident = _parse_cell_identity_lte(id_body)
            if ident["pci"] is None and ident["earfcn"] is None:
                continue

            sig_idx = tail.find("CellSignalStrengthLte:")
            sig_text = tail[sig_idx:] if sig_idx != -1 else tail
            sig = _parse_signal_strength_lte(sig_text)

            cell = {
                "pci": ident["pci"],
                "earfcn": ident["earfcn"],
                "band": ident["band"],
                "dl_mhz": ident["dl_mhz"],
                "ci": ident["ci"],
                "tac": ident["tac"],
                "mcc": ident["mcc"],
                "mnc": ident["mnc"],
                "rsrp": sig["rsrp"],
                "rsrq": sig["rsrq"],
                "rssi": sig["rssi"],
                "registered": _parse_registered_flag(header),
                "src": SRC_NAME,
            }
            section_cells.append(cell)

        # 2. Fallback path: active mServiceState CellIdentityLte:{...} paired with per-phone mLte signal
        if not section_cells:
            lte_sig_m = re.search(
                r"mLte=CellSignalStrengthLte:([^,\}\n]+)",
                section,
            )
            fallback_sig = (
                _parse_signal_strength_lte(lte_sig_m.group(1))
                if lte_sig_m
                else {"rsrp": None, "rsrq": None, "rssi": None}
            )
            for id_body in _iter_active_fallback_identities(section):
                ident = _parse_cell_identity_lte(id_body)
                if ident["pci"] is None and ident["earfcn"] is None:
                    continue
                cell = {
                    "pci": ident["pci"],
                    "earfcn": ident["earfcn"],
                    "band": ident["band"],
                    "dl_mhz": ident["dl_mhz"],
                    "ci": ident["ci"],
                    "tac": ident["tac"],
                    "mcc": ident["mcc"],
                    "mnc": ident["mnc"],
                    "rsrp": fallback_sig["rsrp"],
                    "rsrq": fallback_sig["rsrq"],
                    "rssi": fallback_sig["rssi"],
                    "registered": True,
                    "src": SRC_NAME,
                }
                section_cells.append(cell)

        parsed.extend(section_cells)

    # Deduplicate by (pci, earfcn, ci, tac), keeping the richest/registered entry
    dedup = {}
    order = []
    for cell in parsed:
        key = (cell["pci"], cell["earfcn"], cell["ci"], cell["tac"])
        existing = dedup.get(key)
        if existing is None:
            dedup[key] = cell
            order.append(key)
        else:
            if (bool(cell["registered"]), _cell_richness(cell)) > (
                bool(existing["registered"]),
                _cell_richness(existing),
            ):
                dedup[key] = cell

    # Serving/registered cells first
    result = [dedup[k] for k in order]
    result.sort(key=lambda c: (not bool(c.get("registered")), c.get("pci") is None, c.get("pci") or 0))
    return result


def parse_sim_state_from_telephony(text, cells):
    """Extract SIM/registration label for rf.db cells.sim without fabricating."""
    live_text = _extract_live_telephony_state(text)
    if live_text:
        m = re.search(r"\bmSimState=\s*([A-Z_]+)", live_text)
        if m and m.group(1) in trusted_io.ALLOWED_SIM_STATES:
            return m.group(1)
    if any(c.get("registered") for c in cells):
        return "READY"
    return "UNKNOWN"


def _parse_location_line(s, default_provider=None):
    loc_m = re.search(
        r"Location\[\s*([A-Za-z0-9_.\-]+)\s+([^\s,\]]+),\s*([^\s\]]+)",
        s,
    )
    if not loc_m:
        return None
    lat = gnss_log._parse_float(loc_m.group(2))
    lon = gnss_log._parse_float(loc_m.group(3))
    if lat is None or lon is None:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    provider = default_provider or loc_m.group(1)
    body = s[loc_m.end() :]
    et_m = re.search(r"\bet[:=]\s*([+\-]?\d[^\s\]\}]*)", body)
    tm = re.search(r"\btime[:=]\s*([0-9][0-9:\- ]*(?:GMT[+\-]\d{4})?)", body)
    reported_time = (
        et_m.group(1).strip() if et_m else (tm.group(1).strip() if tm else None)
    )
    return {
        "provider": provider,
        "reported_time": reported_time,
        "lat": lat,
        "lon": lon,
        "alt_m": gnss_log.num(r"\b(?:alt|altitude)[:=]\s*(-?\d+(?:\.\d+)?)", body),
        "speed_mps": gnss_log.num(r"\b(?:vel|speed)[:=]\s*(-?\d+(?:\.\d+)?)", body),
        "accuracy_m": gnss_log.num(r"\b(?:hAcc|acc|accuracy)[:=]\s*(-?\d+(?:\.\d+)?)", body),
    }


def _parse_android12_location_providers(text):
    """Parse Android 12-15 (LineageOS 22.2) `Location Providers:` -> `last location=` lines.

    Explicitly ignores `last coarse location=` lines so coarse/fuzzed coordinates
    never pollute high-accuracy GNSS fixes.
    """
    fixes = []
    in_providers = False
    providers_indent = None
    current_provider = None

    for ln in text.splitlines():
        s = ln.strip()
        if not s:
            continue
        expanded = ln.expandtabs()
        indent = len(expanded) - len(expanded.lstrip(" "))
        if in_providers and indent <= providers_indent:
            in_providers = False
            providers_indent = None
            current_provider = None
        if s.startswith("Location Providers:"):
            in_providers = True
            providers_indent = indent
            current_provider = None
            continue
        if not in_providers:
            continue
        prov_m = re.match(r"^([A-Za-z0-9_.\-]+)\s+provider:$", s)
        if prov_m:
            current_provider = prov_m.group(1)
            continue
        if s.startswith("last coarse location="):
            continue
        if s.startswith("last location=") and "Location[" in s:
            fix = _parse_location_line(s, default_provider=current_provider)
            if fix is not None:
                fixes.append(fix)
    return fixes


def parse_scout_fixes(text):
    """Parse GNSS fixes from Scout `dumpsys location` output.

    Reuses `gnss_log.parse_fixes()` for `Last Known Locations:` and falls back to
    Android 12-15 `Location Providers:` -> `last location=` blocks.
    """
    if not text or not isinstance(text, str):
        return []
    fixes = gnss_log.parse_fixes(text)
    if not fixes:
        fixes = _parse_android12_location_providers(text)
    valid = []
    for f in fixes:
        lat = f.get("lat")
        lon = f.get("lon")
        if (
            isinstance(lat, (int, float))
            and isinstance(lon, (int, float))
            and math.isfinite(lat)
            and math.isfinite(lon)
            and -90.0 <= lat <= 90.0
            and -180.0 <= lon <= 180.0
        ):
            valid.append(f)
    return valid


def _parse_elapsed_time_ms(raw):
    """Parse Android elapsed-time string like '+1d2h3m4s567ms' into milliseconds."""
    if not isinstance(raw, str) or not raw:
        return None
    m = re.match(
        r"^[+]?(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m(?!s))?(?:(\d+)s)?(?:(\d+)ms)?$",
        raw.strip(),
    )
    if not m or not any(m.groups()):
        return None
    days, hours, mins, secs, ms = (int(g) if g else 0 for g in m.groups())
    return ((((days * 24 + hours) * 60 + mins) * 60) + secs) * 1000 + ms


def select_freshest_fix(fixes, freshness_window_ms=PROVIDER_FRESHNESS_WINDOW_MS):
    """Pick the best/freshest valid GNSS fix to pair with cellular observations.

    Computes ``max_et_ms`` across candidates with parseable elapsed time (``et``)
    and ranks candidates within ``freshness_window_ms`` of ``max_et_ms`` ahead of
    older candidates, breaking ties by provider priority (``gps`` > ``fused`` >
    ``network`` > ``passive``), ``et_ms``, and list index. If no candidate has a
    parseable ``et``, falls back to provider priority and list order.
    """
    if not fixes:
        return None
    parsed_ets = [_parse_elapsed_time_ms(f.get("reported_time")) for f in fixes]
    valid_ets = [et for et in parsed_ets if et is not None]
    max_et_ms = max(valid_ets) if valid_ets else None

    best = None
    best_key = None
    for idx, f in enumerate(fixes):
        prov = (f.get("provider") or "").lower()
        prio = _PROVIDER_PRIORITY.get(prov, 0)
        et_ms = parsed_ets[idx]
        if max_et_ms is not None:
            is_fresh = (
                1
                if (et_ms is not None and (max_et_ms - et_ms) <= freshness_window_ms)
                else 0
            )
        else:
            is_fresh = 0
        key = (is_fresh, prio, et_ms if et_ms is not None else -1, idx)
        if best_key is None or key > best_key:
            best_key = key
            best = f
    return best


def _adb_output_has_error(stdout, stderr):
    combined = ((stdout or "") + "\n" + (stderr or "")).lower()
    for marker in _ADB_ERROR_MARKERS:
        if marker in combined:
            return True
    return False


def _is_adb_transport_error(err):
    if not err:
        return False
    if _adb_output_has_error("", err):
        return True
    return "adb exec failed" in err.lower()


def adb_connect(target, adb_bin="adb", timeout_s=ADB_CONNECT_TIMEOUT_S):
    """Connect to wireless adb target with bounded timeout. Returns (ok, detail)."""
    try:
        r = subprocess.run(
            [adb_bin, "connect", target],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, "adb connect timed out after %.1fs" % timeout_s
    except OSError as exc:
        return False, "adb exec failed: %s" % exc

    out = (r.stdout or "").strip()
    err = (r.stderr or "").strip()
    if r.returncode != 0 or _adb_output_has_error(out, err):
        return False, (err or out or ("adb connect rc=%d" % r.returncode))
    return True, out or "connected"


def adb_shell(target, remote_args, adb_bin="adb", timeout_s=ADB_CMD_TIMEOUT_S):
    """Run an `adb -s <target> shell ...` command with bounded timeout.

    Returns (ok, stdout, error_detail).
    """
    cmd = [adb_bin, "-s", target, "shell"] + list(remote_args)
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, "", "adb shell %s timed out after %.1fs" % (" ".join(remote_args), timeout_s)
    except OSError as exc:
        return False, "", "adb exec failed: %s" % exc

    out = r.stdout or ""
    err = (r.stderr or "").strip()
    if r.returncode != 0 or _adb_output_has_error("", err):
        return False, "", (err or out.strip() or ("adb shell rc=%d" % r.returncode))
    if not out.strip() and err:
        return False, "", err
    return True, out, ""


def poll_scout(target, adb_bin="adb", timeout_s=ADB_CMD_TIMEOUT_S, connect_timeout_s=ADB_CONNECT_TIMEOUT_S, connected=False):
    """Poll Scout over wireless adb for telephony and location dumps.

    Returns dict:
        {
            "ok": bool,
            "connected": bool,
            "error": str or None,
            "location_error": str or None,
            "telephony_raw": str,
            "location_raw": str,
            "cells": list[dict],
            "sim": str,
            "fixes": list[dict],
            "gnss": dict or None,
        }
    """
    if not connected:
        ok_conn, conn_detail = adb_connect(target, adb_bin=adb_bin, timeout_s=connect_timeout_s)
        if not ok_conn:
            return {
                "ok": False,
                "connected": False,
                "error": conn_detail,
                "location_error": None,
                "telephony_raw": "",
                "location_raw": "",
                "cells": [],
                "sim": "UNKNOWN",
                "fixes": [],
                "gnss": None,
            }

    ok_tel, tel_out, tel_err = adb_shell(
        target, ["dumpsys", "telephony.registry"], adb_bin=adb_bin, timeout_s=timeout_s
    )
    if not ok_tel:
        return {
            "ok": False,
            "connected": False,
            "error": tel_err,
            "location_error": None,
            "telephony_raw": "",
            "location_raw": "",
            "cells": [],
            "sim": "UNKNOWN",
            "fixes": [],
            "gnss": None,
        }

    cells = parse_telephony_cells(tel_out)
    sim = parse_sim_state_from_telephony(tel_out, cells)

    ok_loc, loc_out, loc_err = adb_shell(
        target, ["dumpsys", "location"], adb_bin=adb_bin, timeout_s=timeout_s
    )
    if not ok_loc:
        return {
            "ok": True,
            "connected": not _is_adb_transport_error(loc_err),
            "error": None,
            "location_error": loc_err,
            "telephony_raw": tel_out,
            "location_raw": "",
            "cells": cells,
            "sim": sim,
            "fixes": [],
            "gnss": None,
        }

    fixes = parse_scout_fixes(loc_out)
    best_fix = select_freshest_fix(fixes)

    return {
        "ok": True,
        "connected": True,
        "error": None,
        "location_error": None,
        "telephony_raw": tel_out,
        "location_raw": loc_out,
        "cells": cells,
        "sim": sim,
        "fixes": fixes,
        "gnss": best_fix,
    }


def _open_rfdb(db_path=None):
    path = RFDB if db_path is None else db_path
    conn = sqlite3.connect(path, timeout=15)
    try:
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA journal_mode=WAL")
    except Exception:
        conn.close()
        raise
    return conn


def db_insert_fix(ts, fix, db_path=None):
    """Insert a valid GPS fix into rf.db `gnss` table. Never fabricates sats/cn0."""
    if not fix or fix.get("lat") is None or fix.get("lon") is None:
        return False
    target_db = RFDB if db_path is None else db_path
    try:
        node_id = get_local_node_id()
        with contextlib.closing(_open_rfdb(db_path)) as conn:
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS gnss("
                f"ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL,"
                f"node_id TEXT NOT NULL DEFAULT '{node_id}')"
            )
            if table_has_column(conn, "gnss", "node_id"):
                conn.execute(
                    "INSERT INTO gnss(ts,lat,lon,alt,sats,cn0,node_id) VALUES(?,?,?,?,?,?,?)",
                    (ts, fix.get("lat"), fix.get("lon"), fix.get("alt_m"), None, None, node_id),
                )
            else:
                conn.execute(
                    "INSERT INTO gnss(ts,lat,lon,alt,sats,cn0) VALUES(?,?,?,?,?,?)",
                    (ts, fix.get("lat"), fix.get("lon"), fix.get("alt_m"), None, None),
                )
            conn.commit()
        return True
    except Exception as exc:
        print(f"[scout_ingest] db_insert_fix failed ({target_db}): {exc}", file=sys.stderr)
        return False


def _extract_lte_rssi_hist_entries(cells):
    items = [cells] if isinstance(cells, dict) else (cells if isinstance(cells, list) else [])
    dedup = {}
    order = []
    for cell in items:
        if not isinstance(cell, dict):
            continue
        raw_pci = cell.get("pci")
        if isinstance(raw_pci, bool):
            continue
        if isinstance(raw_pci, int):
            pci = raw_pci if 0 <= raw_pci <= 503 else None
        elif isinstance(raw_pci, str) and raw_pci.isascii() and raw_pci.isdigit():
            val = int(raw_pci)
            pci = val if 0 <= val <= 503 else None
        else:
            pci = None
        if pci is None:
            continue
        sig = None
        for field in ("rsrp", "rssi"):
            val = cell.get(field)
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                continue
            if math.isfinite(val) and -140 <= val <= -20:
                sig = val
                break
        if sig is None:
            continue
        key = "c:" + str(pci)
        prev = dedup.get(key)
        if prev is None:
            dedup[key] = sig
            order.append(key)
        elif sig > prev:
            dedup[key] = sig
    return [(k, dedup[k]) for k in order]


def db_insert_cells(ts, sim, cells, db_path=None):
    """Insert valid Scout cellular observations into rf.db `cells` table."""
    if not cells:
        return False
    target_db = RFDB if db_path is None else db_path
    try:
        node_id = get_local_node_id()
        hist_entries = _extract_lte_rssi_hist_entries(cells)
        with contextlib.closing(_open_rfdb(db_path)) as conn:
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS cells("
                f"ts REAL,sim TEXT,data TEXT,node_id TEXT NOT NULL DEFAULT '{node_id}')"
            )
            if table_has_column(conn, "cells", "node_id"):
                conn.execute(
                    "INSERT INTO cells(ts,sim,data,node_id) VALUES(?,?,?,?)",
                    (ts, sim or "UNKNOWN", json.dumps(cells, sort_keys=True), node_id),
                )
            else:
                conn.execute(
                    "INSERT INTO cells(ts,sim,data) VALUES(?,?,?)",
                    (ts, sim or "UNKNOWN", json.dumps(cells, sort_keys=True)),
                )
            if hist_entries:
                conn.execute(
                    f"CREATE TABLE IF NOT EXISTS rssi_hist("
                    f"key TEXT,ts REAL,v REAL,node_id TEXT NOT NULL DEFAULT '{node_id}')"
                )
                if table_has_column(conn, "rssi_hist", "node_id"):
                    conn.executemany(
                        "INSERT INTO rssi_hist(key,ts,v,node_id) VALUES(?,?,?,?)",
                        [(k, ts, v, node_id) for k, v in hist_entries],
                    )
                else:
                    conn.executemany(
                        "INSERT INTO rssi_hist(key,ts,v) VALUES(?,?,?)",
                        [(k, ts, v) for k, v in hist_entries],
                    )
            conn.commit()
        return True
    except Exception as exc:
        print(f"[scout_ingest] db_insert_cells failed ({target_db}): {exc}", file=sys.stderr)
        return False


def db_insert_event(ts, kind, data, db_path=None):
    """Insert a Scout ingest event into rf.db `events` table with src='scout_ingest'."""
    target_db = RFDB if db_path is None else db_path
    try:
        node_id = get_local_node_id()
        with contextlib.closing(_open_rfdb(db_path)) as conn:
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS events("
                f"ts REAL,src TEXT,kind TEXT,data TEXT,node_id TEXT NOT NULL DEFAULT '{node_id}')"
            )
            if table_has_column(conn, "events", "node_id"):
                conn.execute(
                    "INSERT INTO events(ts,src,kind,data,node_id) VALUES(?,?,?,?,?)",
                    (ts, SRC_NAME, kind, json.dumps(data, sort_keys=True), node_id),
                )
            else:
                conn.execute(
                    "INSERT INTO events(ts,src,kind,data) VALUES(?,?,?,?)",
                    (ts, SRC_NAME, kind, json.dumps(data, sort_keys=True)),
                )
            conn.commit()
        return True
    except Exception as exc:
        print(f"[scout_ingest] db_insert_event failed ({target_db}): {exc}", file=sys.stderr)
        return False


def open_log_writer(path=None, max_bytes=None, backup_count=None):
    return RotatingJsonlWriter(
        path or OUT,
        max_bytes=MAX_LOG_BYTES if max_bytes is None else max_bytes,
        backup_count=LOG_BACKUPS if backup_count is None else backup_count,
    )


def emit(fh, rec):
    rec["ts"] = rec.get("ts", time.time())
    if hasattr(fh, "write_record"):
        fh.write_record(rec)
    else:
        fh.write(json.dumps(rec, sort_keys=True) + "\n")
        fh.flush()


def acquire_lock(lock_path=None):
    path = LOCK if lock_path is None else lock_path
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        raise OSError(errno.ENOENT, "Lockfile directory does not exist", parent)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        lf = os.fdopen(fd, "r+")
    except Exception:
        os.close(fd)
        raise
    try:
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        lf.close()
        if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
            return None
        raise
    lf.seek(0)
    lf.truncate(0)
    lf.write(str(os.getpid()))
    lf.flush()
    return lf


def compute_backoff_s(cadence_s, failures, max_backoff_s=MAX_BACKOFF_S):
    if failures <= 0:
        return max(MIN_CADENCE_S, cadence_s)
    exp = min(failures - 1, 6)
    delay = cadence_s * (2 ** exp)
    return max(MIN_CADENCE_S, min(float(max_backoff_s), float(delay)))


def _cell_signature(cells):
    return tuple(
        (c.get("pci"), c.get("earfcn"), c.get("ci"), c.get("tac"), c.get("registered"))
        for c in cells
    )


def main():
    global _STOP_REQUESTED
    _STOP_REQUESTED = False
    try:
        signal.signal(signal.SIGTERM, _handle_stop_signal)
        signal.signal(signal.SIGINT, _handle_stop_signal)
    except ValueError:
        pass

    try:
        lf = acquire_lock(LOCK)
    except OSError as e:
        print("[scout_ingest] failed to open lockfile %s: %s" % (LOCK, e), file=sys.stderr, flush=True)
        sys.exit(1)
    if lf is None:
        print("[scout_ingest] another instance holds %s — exiting" % LOCK, flush=True)
        sys.exit(0)

    cfg = load_scout_config()
    print(
        "[scout_ingest] start pid=%d cadence=%.1fs target=%s out=%s"
        % (os.getpid(), cfg["cadence_s"], cfg["target"] or "UNCONFIGURED", OUT),
        flush=True,
    )
    fh = open_log_writer()
    emit(
        fh,
        {
            "type": "init",
            "src": SRC_NAME,
            "pid": os.getpid(),
            "cadence_s": cfg["cadence_s"],
            "target": cfg["target"],
            "config_source": cfg["source"],
            "config_error": cfg["error"],
            "mode": "pull_wireless_adb",
        },
    )

    connected = False
    status_state = None  # "online" | "offline" | "unconfigured"
    consecutive_failures = 0
    last_fix_key = None
    last_cell_sig = None
    cycles = 0
    n_samples = 0
    n_fixes = 0
    n_cells_writes = 0
    last_hb = time.monotonic()

    try:
        while not _STOP_REQUESTED:
            t0 = time.time()
            mono_t0 = time.monotonic()
            cfg = load_scout_config()
            target = cfg["target"]
            cadence_s = cfg["cadence_s"]

            if not target:
                connected = False
                consecutive_failures += 1
                if status_state != "unconfigured":
                    status_state = "unconfigured"
                    rec = {
                        "type": "standby",
                        "src": SRC_NAME,
                        "status": "unconfigured",
                        "reason": cfg["error"] or "SCOUT_ADB_TARGET not configured",
                    }
                    emit(fh, rec)
                    db_insert_event(t0, "scout_standby", rec)
                sleep_s = compute_backoff_s(cadence_s, consecutive_failures)
            else:
                try:
                    res = poll_scout(
                        target,
                        adb_bin=cfg["adb_bin"],
                        timeout_s=cfg["adb_timeout_s"],
                        connect_timeout_s=cfg["adb_connect_timeout_s"],
                        connected=connected,
                    )
                except Exception as exc:
                    res = {
                        "ok": False,
                        "connected": False,
                        "error": repr(exc),
                        "location_error": None,
                        "cells": [],
                        "sim": "UNKNOWN",
                        "fixes": [],
                        "gnss": None,
                    }

                if not res["ok"]:
                    connected = False
                    consecutive_failures += 1
                    err_msg = res.get("error") or "unreachable"
                    if status_state != "offline":
                        status_state = "offline"
                        rec = {
                            "type": "standby",
                            "src": SRC_NAME,
                            "status": "offline",
                            "target": target,
                            "reason": err_msg,
                        }
                        emit(fh, rec)
                        db_insert_event(t0, "scout_offline", rec)
                    sleep_s = compute_backoff_s(cadence_s, consecutive_failures)
                else:
                    connected = bool(res.get("connected", True))
                    consecutive_failures = 0
                    if status_state != "online":
                        status_state = "online"
                        online_rec = {
                            "type": "status",
                            "src": SRC_NAME,
                            "status": "online",
                            "target": target,
                        }
                        emit(fh, online_rec)
                        db_insert_event(t0, "scout_online", online_rec)

                    cells = res["cells"]
                    sim = res["sim"]
                    gnss_fix = res["gnss"]
                    location_error = res.get("location_error")

                    fkey = None
                    gnss_fresh = False
                    if gnss_fix is not None:
                        fkey = (
                            gnss_fix.get("provider"),
                            gnss_fix.get("lat"),
                            gnss_fix.get("lon"),
                            gnss_fix.get("alt_m"),
                            gnss_fix.get("speed_mps"),
                            gnss_fix.get("reported_time"),
                        )
                        gnss_fresh = fkey != last_fix_key

                    sample_rec = {
                        "type": "sample",
                        "src": SRC_NAME,
                        "target": target,
                        "sim": sim,
                        "gnss": gnss_fix,
                        "fix": 1 if gnss_fix is not None else 0,
                        "gnss_fresh": gnss_fresh,
                        "location_error": location_error,
                        "cells": cells,
                        "cell_count": len(cells),
                    }
                    emit(fh, sample_rec)
                    n_samples += 1

                    if gnss_fix is not None and gnss_fresh:
                        if db_insert_fix(t0, gnss_fix):
                            n_fixes += 1
                            last_fix_key = fkey

                    if cells:
                        if db_insert_cells(t0, sim, cells):
                            n_cells_writes += 1
                        sig = _cell_signature(cells)
                        if sig != last_cell_sig:
                            serving = [c for c in cells if c.get("registered")]
                            evt_data = {
                                "target": target,
                                "sim": sim,
                                "cell_count": len(cells),
                                "serving": serving[:4],
                                "gnss": gnss_fix,
                            }
                            if db_insert_event(t0, "scout_cell_change", evt_data):
                                last_cell_sig = sig

                    dt = time.monotonic() - mono_t0
                    sleep_s = max(MIN_CADENCE_S, cadence_s - max(0.0, dt))

            cycles += 1
            now_mono = time.monotonic()
            if now_mono - last_hb >= HEARTBEAT_S:
                print(
                    "[scout_ingest] heartbeat pid=%d status=%s cycles=%d samples=%d fixes=%d cells_writes=%d"
                    % (os.getpid(), status_state or "init", cycles, n_samples, n_fixes, n_cells_writes),
                    flush=True,
                )
                last_hb = now_mono

            heartbeat.touch_heartbeat("scout_ingest.py")
            if _STOP_REQUESTED:
                break
            time.sleep(sleep_s)
    finally:
        try:
            fh.close()
        except Exception:
            pass
        try:
            lf.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
