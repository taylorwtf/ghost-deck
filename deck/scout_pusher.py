#!/usr/bin/env python3
"""scout_pusher.py — Standalone Scout-side LTE + GNSS pusher agent.

Runs directly on Scout (e.g. LineageOS 22.2 handset via Termux, chroot, or
Android Python) with zero third-party dependencies:
  1. Samples `dumpsys telephony.registry` (LTE CellIdentity + signal strength)
     and `dumpsys location` (freshest valid GNSS fix) locally on Scout.
  2. Appends non-empty samples to a size-bounded FIFO local queue file
     (dropping oldest records on rollover so extended outages cannot fill
     phone storage).
  3. POSTs batches to Ghost Deck `POST /api/fleet/ingest` with
     `Authorization: Bearer <token>` and exponential backoff, flushing queued
     samples in order without duplication once connectivity returns.

Transport options between Scout and TB-X704V:
  * Explicit LAN / hotspot / USB RNDIS interface:
      On TB-X704V: DECK_BIND_HOST=10.77.77.2 DECK_AUTH_TOKEN=<tok> python3 deck_server.py
      On Scout:    python3 scout_pusher.py --url http://10.77.77.2:8400/api/fleet/ingest --token <tok>
  * USB adb reverse tunnel (keeps deck_server.py bound to 127.0.0.1):
      On host/TB-X704V: adb reverse tcp:8400 tcp:8400
      On Scout:         python3 scout_pusher.py --url http://127.0.0.1:8400/api/fleet/ingest --token <tok>

Zero synthetic telemetry: absent GNSS or signal fields remain null, and
cycles with neither valid cells nor a valid GNSS fix are not enqueued.
"""

import argparse
import contextlib
import errno
import fcntl
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

DEFAULT_URL = "http://127.0.0.1:8400/api/fleet/ingest"
DEFAULT_NODE_ID = "scout-01"
DEFAULT_QUEUE_PATH = "/data/local/tmp/scout_queue.jsonl"
DEFAULT_MAX_QUEUE_BYTES = 2 * 1024 * 1024  # 2 MiB bounded offline ring buffer
DEFAULT_CADENCE_S = 10.0
MIN_CADENCE_S = 1.0
MAX_CADENCE_S = 3600.0
DEFAULT_BATCH_SIZE = 50
DEFAULT_MAX_BATCH_BYTES = 256 * 1024  # well under server MAX_POST_BYTES (1 MiB)
DEFAULT_HTTP_TIMEOUT_S = 15.0
DEFAULT_DUMPSYS_TIMEOUT_S = 15.0
DEFAULT_MAX_BACKOFF_S = 120.0
PROVIDER_FRESHNESS_WINDOW_MS = 30000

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

_PROVIDER_PRIORITY = {
    "gps": 4,
    "fused": 3,
    "network": 2,
    "passive": 1,
}

_ALLOWED_SIM_STATES = frozenset((
    "ABSENT", "READY", "LOADED", "PIN_REQUIRED", "PUK_REQUIRED",
    "NETWORK_LOCKED", "NOT_READY", "PERM_DISABLED", "CARD_IO_ERROR",
    "CARD_RESTRICTED", "UNKNOWN",
))

_LIVE_STATE_STOP_RE = re.compile(r"^[ \t]*(?:Local Logs|mListenLog):", re.MULTILINE)
_PHONE_SECTION_RE = re.compile(r"^[ \t]*Phone Id=\d+\b", re.MULTILINE)
_REG_STATE_FIELD_RE = re.compile(r"\bm(?:Voice|Data)RegState=")
_REG_STATE_IN_SERVICE_RE = re.compile(
    r"\bm(?:Voice|Data)RegState=\s*0\b(?:\s*\(\s*IN_SERVICE\s*\))?"
)
_NRI_REG_STATE_RE = re.compile(r"\bregistrationState=\s*([A-Z_]+)")
_ACTIVE_REG_STATES = ("HOME", "ROAMING")
_LEGACY_SERVICE_IN_SERVICE_RE = re.compile(r"\bmServiceState=\s*(?:0\s+\d+|\d+\s+0)\b")
_NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_STOP_REQUESTED = False


def _handle_stop_signal(_signum, _frame):
    global _STOP_REQUESTED
    _STOP_REQUESTED = True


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
    for raw in re.findall(r"\d+", m.group(1)):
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
    return {
        "rsrp": _extract_int(r"\brsrp=\s*(-?\d+)", text, -140, -43),
        "rsrq": _extract_int(r"\brsrq=\s*(-?\d+)", text, -34, 3),
        "rssi": _extract_int(r"\brssi=\s*(-?\d+)", text, -140, -20),
    }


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


def _extract_live_telephony_state(text):
    if not text or not isinstance(text, str):
        return ""
    m = _LIVE_STATE_STOP_RE.search(text)
    return text[: m.start()] if m else text


def _split_phone_sections(live_text):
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
    """Parse LTE serving/neighbor cells from `dumpsys telephony.registry`.

    Absent or Android UNAVAILABLE (2147483647) fields stay None.
    """
    live_text = _extract_live_telephony_state(text)
    if not live_text:
        return []
    parsed = []
    for section in _split_phone_sections(live_text):
        section_cells = []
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
            section_cells.append({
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
            })

        if not section_cells:
            lte_sig_m = re.search(r"mLte=CellSignalStrengthLte:([^,\}\n]+)", section)
            fallback_sig = (
                _parse_signal_strength_lte(lte_sig_m.group(1))
                if lte_sig_m
                else {"rsrp": None, "rsrq": None, "rssi": None}
            )
            for id_body in _iter_active_fallback_identities(section):
                ident = _parse_cell_identity_lte(id_body)
                if ident["pci"] is None and ident["earfcn"] is None:
                    continue
                section_cells.append({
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
                })
        parsed.extend(section_cells)

    dedup = {}
    order = []
    for cell in parsed:
        key = (cell["pci"], cell["earfcn"], cell["ci"], cell["tac"])
        existing = dedup.get(key)
        if existing is None:
            dedup[key] = cell
            order.append(key)
        elif (bool(cell["registered"]), _cell_richness(cell)) > (
            bool(existing["registered"]),
            _cell_richness(existing),
        ):
            dedup[key] = cell

    result = [dedup[k] for k in order]
    result.sort(
        key=lambda c: (not bool(c.get("registered")), c.get("pci") is None, c.get("pci") or 0)
    )
    return result


def parse_sim_state(text, cells):
    live_text = _extract_live_telephony_state(text)
    if live_text:
        m = re.search(r"\bmSimState=\s*([A-Z_]+)", live_text)
        if m and m.group(1) in _ALLOWED_SIM_STATES:
            return m.group(1)
    if any(c.get("registered") for c in cells):
        return "READY"
    return "UNKNOWN"


def _parse_float(raw):
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _extract_num(pat, text):
    m = re.search(pat, text)
    if not m:
        return None
    return _parse_float(m.group(1))


def _parse_location_line(s, default_provider=None):
    loc_m = re.search(
        r"Location\[\s*([A-Za-z0-9_.\-]+)\s+([^\s,\]]+),\s*([^\s\]]+)",
        s,
    )
    if not loc_m:
        return None
    lat = _parse_float(loc_m.group(2))
    lon = _parse_float(loc_m.group(3))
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
        "alt_m": _extract_num(r"\b(?:alt|altitude)[:=]\s*(-?\d+(?:\.\d+)?)", body),
        "speed_mps": _extract_num(r"\b(?:vel|speed)[:=]\s*(-?\d+(?:\.\d+)?)", body),
        "accuracy_m": _extract_num(r"\b(?:hAcc|acc|accuracy)[:=]\s*(-?\d+(?:\.\d+)?)", body),
    }


def parse_location_fixes(text):
    """Parse GNSS fixes from `dumpsys location` (Android 11 `Last Known Locations:`
    and Android 12-15 `Location Providers:` -> `last location=`, ignoring coarse)."""
    if not text or not isinstance(text, str):
        return []

    fixes = []
    in_block = False
    header_indent = None
    for ln in text.splitlines():
        s = ln.strip()
        if not s:
            continue
        expanded = ln.expandtabs()
        indent = len(expanded) - len(expanded.lstrip(" "))
        if in_block and indent <= header_indent:
            in_block = False
            header_indent = None
        if s.startswith("Last Known Locations:"):
            in_block = True
            header_indent = indent
            continue
        if s.startswith(("Last Known Locations Coarse", "Geofences:")):
            in_block = False
            header_indent = None
            continue
        if not in_block:
            continue
        if "Location[" in s:
            outer_m = re.match(r"([A-Za-z0-9_.\-]+):\s*Location\[", s)
            fix = _parse_location_line(
                s, default_provider=outer_m.group(1) if outer_m else None
            )
            if fix is not None:
                fixes.append(fix)

    if not fixes:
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


def _parse_elapsed_time_ms(raw):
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


def run_dumpsys(service, dumpsys_bin=None, timeout_s=DEFAULT_DUMPSYS_TIMEOUT_S):
    """Run local `dumpsys <service>` without shell interpolation."""
    candidates = []
    if dumpsys_bin:
        candidates.append([dumpsys_bin, service])
    else:
        candidates.append(["/system/bin/dumpsys", service])
        candidates.append(["dumpsys", service])

    last_err = ""
    for cmd in candidates:
        try:
            r = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                shell=False,
            )
            if r.returncode == 0 and r.stdout:
                return True, r.stdout, ""
            last_err = (r.stderr or r.stdout or ("rc=%d" % r.returncode)).strip()
        except subprocess.TimeoutExpired:
            return False, "", "dumpsys %s timed out after %.1fs" % (service, timeout_s)
        except OSError as exc:
            last_err = str(exc)
            continue
    return False, "", last_err or ("dumpsys %s failed" % service)


def sample_once(
    now=None,
    dumpsys_runner=run_dumpsys,
    dumpsys_bin=None,
    timeout_s=DEFAULT_DUMPSYS_TIMEOUT_S,
):
    """Sample local telephony and location services into a single survey sample.

    Returns a sample dict ready for `POST /api/fleet/ingest`, or None if
    neither valid LTE cells nor a valid GNSS fix were observed (zero synthetic
    telemetry).
    """
    ts = time.time() if now is None else float(now)
    ok_tel, tel_out, _tel_err = dumpsys_runner(
        "telephony.registry", dumpsys_bin=dumpsys_bin, timeout_s=timeout_s
    )
    cells = parse_telephony_cells(tel_out) if ok_tel else []
    sim = parse_sim_state(tel_out, cells) if ok_tel else "UNKNOWN"

    ok_loc, loc_out, _loc_err = dumpsys_runner(
        "location", dumpsys_bin=dumpsys_bin, timeout_s=timeout_s
    )
    fixes = parse_location_fixes(loc_out) if ok_loc else []
    best_fix = select_freshest_fix(fixes)

    if not cells and best_fix is None:
        return None

    return {
        "sample_id": uuid.uuid4().hex,
        "ts": round(ts, 3),
        "sim": sim,
        "cells": cells,
        "gnss": best_fix,
    }


class BoundedSampleQueue:
    """File-backed FIFO JSONL queue with strict byte cap and atomic rollover."""

    def __init__(self, path, max_bytes=DEFAULT_MAX_QUEUE_BYTES):
        if int(max_bytes) <= 0:
            raise ValueError("max_bytes must be positive")
        self.path = os.path.abspath(os.fspath(path))
        self.lock_path = self.path + ".lock"
        self.max_bytes = int(max_bytes)

    def _ensure_parent(self):
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)

    @contextlib.contextmanager
    def _locked(self):
        self._ensure_parent()
        with open(self.lock_path, "a+", encoding="utf-8") as lfh:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)

    def _read_lines_unlocked(self):
        if not os.path.isfile(self.path) or os.path.islink(self.path):
            return []
        try:
            with open(self.path, "rb") as fh:
                return [ln for ln in fh.read().splitlines(keepends=True) if ln.strip()]
        except OSError:
            return []

    def _atomic_write_lines_unlocked(self, lines):
        self._ensure_parent()
        parent = os.path.dirname(self.path)
        base = os.path.basename(self.path)
        tmp = os.path.join(parent, ".%s.%d.tmp" % (base, os.getpid()))
        try:
            with open(tmp, "wb") as fh:
                for ln in lines:
                    fh.write(ln)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def enqueue(self, sample):
        """Append one sample dict, dropping oldest entries if needed to stay <= max_bytes.

        Returns (accepted: bool, dropped_count: int).
        """
        raw = (
            json.dumps(sample, sort_keys=True, separators=(",", ":"), allow_nan=False)
            + "\n"
        ).encode("utf-8")
        if len(raw) > self.max_bytes:
            return False, 0

        with self._locked():
            lines = self._read_lines_unlocked()
            total = sum(len(ln) for ln in lines)
            dropped = 0
            if total + len(raw) <= self.max_bytes and os.path.isfile(self.path) and not os.path.islink(self.path):
                with open(self.path, "ab") as fh:
                    fh.write(raw)
                    fh.flush()
                    os.fsync(fh.fileno())
                return True, 0

            lines.append(raw)
            total += len(raw)
            while lines and total > self.max_bytes:
                oldest = lines.pop(0)
                total -= len(oldest)
                dropped += 1
            self._atomic_write_lines_unlocked(lines)
            return True, dropped

    def peek_batch(self, max_samples=DEFAULT_BATCH_SIZE, max_bytes=DEFAULT_MAX_BATCH_BYTES):
        """Return (samples: list[dict], raw_line_count: int) from the front of the queue.

        Malformed lines at the front are counted in raw_line_count so they are
        skipped without blocking valid samples behind them.
        """
        limit_n = max(1, int(max_samples))
        limit_b = max(256, int(max_bytes))
        with self._locked():
            lines = self._read_lines_unlocked()
        samples = []
        consumed = 0
        used_bytes = 0
        for ln in lines:
            if len(samples) >= limit_n:
                break
            if samples and used_bytes + len(ln) > limit_b:
                break
            consumed += 1
            try:
                obj = json.loads(ln.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(obj, dict):
                samples.append(obj)
                used_bytes += len(ln)
        return samples, consumed

    def ack(self, count):
        """Atomically remove the oldest `count` lines from the queue."""
        n = int(count)
        if n <= 0:
            return 0
        with self._locked():
            lines = self._read_lines_unlocked()
            removed = min(n, len(lines))
            remaining = lines[removed:]
            self._atomic_write_lines_unlocked(remaining)
            return removed

    def count(self):
        with self._locked():
            return len(self._read_lines_unlocked())

    def size_bytes(self):
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0


def compute_backoff_s(base_s, failures, max_backoff_s=DEFAULT_MAX_BACKOFF_S):
    if failures <= 0:
        return max(MIN_CADENCE_S, float(base_s))
    exp = min(int(failures) - 1, 7)
    delay = float(base_s) * (2 ** exp)
    return max(MIN_CADENCE_S, min(float(max_backoff_s), delay))


def post_batch(
    url,
    token,
    node_id,
    samples,
    batch_id=None,
    timeout_s=DEFAULT_HTTP_TIMEOUT_S,
):
    """POST a survey batch to Ghost Deck with `Authorization: Bearer <token>`.

    Returns (ok: bool, status_code: int, detail: str).
    """
    if not token or not isinstance(token, str) or not token.strip():
        return False, 0, "missing_bearer_token"
    if not samples:
        return True, 200, "empty"

    payload = {
        "node_id": node_id,
        "role": "scout",
        "batch_id": batch_id or uuid.uuid4().hex,
        "samples": samples,
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + token.strip(),
            "User-Agent": "ghost-deck-scout-pusher/1",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=float(timeout_s)) as resp:
            status = int(getattr(resp, "status", 200))
            resp_body = resp.read().decode("utf-8", errors="replace")
            return 200 <= status < 300, status, resp_body
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            err_body = str(exc)
        return False, int(exc.code), err_body
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, 0, str(exc)


def flush_queue(
    queue,
    url,
    token,
    node_id,
    batch_size=DEFAULT_BATCH_SIZE,
    max_batch_bytes=DEFAULT_MAX_BATCH_BYTES,
    timeout_s=DEFAULT_HTTP_TIMEOUT_S,
    poster=post_batch,
    max_batches=20,
):
    """Drain queued batches in FIFO order until empty or an upload error occurs.

    Returns dict: {"flushed_samples": int, "batches": int, "ok": bool, "status": int, "error": str or None}
    """
    flushed = 0
    batches = 0
    eff_batch_size = max(1, int(batch_size))

    for _ in range(max(1, int(max_batches))):
        samples, consumed = queue.peek_batch(
            max_samples=eff_batch_size,
            max_bytes=max_batch_bytes,
        )
        if consumed == 0:
            return {
                "flushed_samples": flushed,
                "batches": batches,
                "ok": True,
                "status": 200,
                "error": None,
            }
        if not samples:
            # Only malformed lines were at the head; drop them so queue can progress
            queue.ack(consumed)
            continue

        ok, status, detail = poster(
            url,
            token,
            node_id,
            samples,
            timeout_s=timeout_s,
        )
        if ok:
            queue.ack(consumed)
            flushed += len(samples)
            batches += 1
            eff_batch_size = max(1, int(batch_size))
            continue

        if status == 413 and eff_batch_size > 1:
            eff_batch_size = max(1, eff_batch_size // 2)
            continue

        return {
            "flushed_samples": flushed,
            "batches": batches,
            "ok": False,
            "status": status,
            "error": detail,
        }

    return {
        "flushed_samples": flushed,
        "batches": batches,
        "ok": True,
        "status": 200,
        "error": None,
    }


def resolve_token(cli_token=None, token_file=None):
    if cli_token and str(cli_token).strip():
        return str(cli_token).strip()
    env_tok = (
        os.environ.get("SCOUT_INGEST_TOKEN", "").strip()
        or os.environ.get("DECK_FLEET_INGEST_TOKEN", "").strip()
        or os.environ.get("DECK_AUTH_TOKEN", "").strip()
    )
    if env_tok:
        return env_tok
    tf = token_file or os.environ.get("SCOUT_TOKEN_FILE", "").strip()
    if tf:
        with open(tf, "r", encoding="utf-8") as fh:
            tok = fh.read().strip()
        if tok:
            return tok
    return None


def build_arg_parser():
    p = argparse.ArgumentParser(
        description="Scout-side LTE + GNSS telemetry pusher for Ghost Deck POST /api/fleet/ingest."
    )
    p.add_argument(
        "--url",
        default=os.environ.get("SCOUT_INGEST_URL", DEFAULT_URL),
        help="Ghost Deck fleet ingest URL (default: %(default)s)",
    )
    p.add_argument(
        "--node-id",
        default=os.environ.get("SCOUT_NODE_ID", DEFAULT_NODE_ID),
        help="Node ID attributed to this Scout handset (default: %(default)s)",
    )
    p.add_argument(
        "--token",
        default=None,
        help="Bearer token (or set SCOUT_INGEST_TOKEN / DECK_FLEET_INGEST_TOKEN / DECK_AUTH_TOKEN)",
    )
    p.add_argument(
        "--token-file",
        default=None,
        help="Path to file containing bearer token (or set SCOUT_TOKEN_FILE)",
    )
    p.add_argument(
        "--queue-file",
        default=os.environ.get("SCOUT_QUEUE_PATH", DEFAULT_QUEUE_PATH),
        help="Bounded local store-and-forward JSONL queue file (default: %(default)s)",
    )
    p.add_argument(
        "--max-queue-bytes",
        type=int,
        default=int(os.environ.get("SCOUT_MAX_QUEUE_BYTES", str(DEFAULT_MAX_QUEUE_BYTES))),
        help="Maximum queue file size in bytes before oldest-first rollover (default: %(default)s)",
    )
    p.add_argument(
        "--cadence",
        type=float,
        default=float(os.environ.get("SCOUT_CADENCE_S", str(DEFAULT_CADENCE_S))),
        help="Sampling cadence in seconds (default: %(default)s)",
    )
    p.add_argument(
        "--batch-size",
        type=int,
        default=int(os.environ.get("SCOUT_BATCH_SIZE", str(DEFAULT_BATCH_SIZE))),
        help="Maximum samples per HTTP POST batch (default: %(default)s)",
    )
    p.add_argument(
        "--max-batch-bytes",
        type=int,
        default=int(os.environ.get("SCOUT_MAX_BATCH_BYTES", str(DEFAULT_MAX_BATCH_BYTES))),
        help="Maximum JSON payload bytes per HTTP POST batch (default: %(default)s)",
    )
    p.add_argument(
        "--http-timeout",
        type=float,
        default=DEFAULT_HTTP_TIMEOUT_S,
        help="HTTP POST timeout in seconds (default: %(default)s)",
    )
    p.add_argument(
        "--max-backoff",
        type=float,
        default=float(os.environ.get("SCOUT_MAX_BACKOFF_S", str(DEFAULT_MAX_BACKOFF_S))),
        help="Maximum upload retry backoff in seconds (default: %(default)s)",
    )
    p.add_argument(
        "--once",
        action="store_true",
        help="Sample once, attempt one flush pass, and exit",
    )
    return p


def main(argv=None):
    global _STOP_REQUESTED
    _STOP_REQUESTED = False
    args = build_arg_parser().parse_args(argv)

    node_id = (args.node_id or "").strip()
    if not _NODE_ID_RE.match(node_id):
        print("[scout_pusher] invalid --node-id: %r" % (args.node_id,), file=sys.stderr)
        return 2

    try:
        token = resolve_token(cli_token=args.token, token_file=args.token_file)
    except OSError as exc:
        print("[scout_pusher] failed to read token file: %s" % exc, file=sys.stderr)
        return 2
    if not token:
        print(
            "[scout_pusher] refusing to start without bearer token "
            "(pass --token, --token-file, or set SCOUT_INGEST_TOKEN)",
            file=sys.stderr,
        )
        return 2

    cadence_s = max(MIN_CADENCE_S, min(MAX_CADENCE_S, float(args.cadence)))
    queue = BoundedSampleQueue(args.queue_file, max_bytes=args.max_queue_bytes)

    try:
        signal.signal(signal.SIGTERM, _handle_stop_signal)
        signal.signal(signal.SIGINT, _handle_stop_signal)
    except ValueError:
        pass

    consecutive_failures = 0
    next_push_mono = 0.0

    print(
        "[scout_pusher] start pid=%d node_id=%s url=%s queue=%s max_queue_bytes=%d cadence=%.1fs"
        % (os.getpid(), node_id, args.url, queue.path, queue.max_bytes, cadence_s),
        flush=True,
    )

    while not _STOP_REQUESTED:
        cycle_start = time.monotonic()
        sample = sample_once()
        if sample is not None:
            ok_q, dropped = queue.enqueue(sample)
            if dropped:
                print(
                    "[scout_pusher] queue rollover: dropped %d oldest sample(s) (cap=%d B)"
                    % (dropped, queue.max_bytes),
                    flush=True,
                )
            elif not ok_q:
                print("[scout_pusher] sample exceeded max_queue_bytes; skipped", file=sys.stderr)

        now_mono = time.monotonic()
        if now_mono >= next_push_mono and queue.count() > 0:
            res = flush_queue(
                queue,
                url=args.url,
                token=token,
                node_id=node_id,
                batch_size=args.batch_size,
                max_batch_bytes=args.max_batch_bytes,
                timeout_s=args.http_timeout,
            )
            if res["ok"]:
                consecutive_failures = 0
                next_push_mono = 0.0
                if res["flushed_samples"]:
                    print(
                        "[scout_pusher] flushed %d sample(s) in %d batch(es); remaining=%d"
                        % (res["flushed_samples"], res["batches"], queue.count()),
                        flush=True,
                    )
            else:
                consecutive_failures += 1
                backoff_s = compute_backoff_s(
                    cadence_s, consecutive_failures, max_backoff_s=args.max_backoff
                )
                next_push_mono = time.monotonic() + backoff_s
                print(
                    "[scout_pusher] upload failed (status=%d, queued=%d, backoff=%.1fs): %s"
                    % (res["status"], queue.count(), backoff_s, res["error"]),
                    file=sys.stderr,
                    flush=True,
                )

        if args.once:
            return 0 if consecutive_failures == 0 else 1

        elapsed = time.monotonic() - cycle_start
        sleep_s = max(0.1, cadence_s - max(0.0, elapsed))
        if not _STOP_REQUESTED:
            time.sleep(sleep_s)

    return 0


if __name__ == "__main__":
    sys.exit(main())
