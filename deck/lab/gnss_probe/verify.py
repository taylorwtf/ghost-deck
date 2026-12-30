#!/usr/bin/env python3
"""Offline verification script for the isolated dual-path GNSS lab probe.

Validates recorded artifacts under ``deck/lab/gnss_probe/out/``:
1. Gate 1 real-signal outdoor fixes: >= 10 consecutive valid 3D fixes with
   non-null ``lat``, ``lon``, ``alt``, ``sats >= 4``, and ``cn0 > 0``.
2. Unplug-replug recovery: ``LIVE_USB_NMEA`` (or ``LIVE_USB_UBX``) ->
   ``STANDBY_NO_USB_SERIAL`` -> ``LIVE_USB_NMEA`` (or ``LIVE_USB_UBX``) in ``events.jsonl``.
3. ZERO-MOCK compliance: ``synthetic_rows == 0`` and ``null`` coordinates for any
   ``STANDBY_*`` status snapshot.
4. Read-only modem audit integrity: ``diag_opened == False``, QMI LOC + DIAG GNSS
   log codes (``0x1476``–``0x1478``) recorded cleanly.
5. In-memory SQLite ``gnss(ts,lat,lon,alt,sats,cn0)`` -> GeoJSON ``Point``
   ``FeatureCollection`` dry-run (matching ``deck/deck_server.py:L1310-L1318``).
6. Clean shutdown: ``flock`` lockfile is not held.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gates import (
    as_finite_number,
    as_non_negative_int,
    as_strict_int,
    is_strict_false,
    is_strict_true,
)
from deck.lab.gnss_probe import (
    DEFAULT_EVENTS_PATH,
    DEFAULT_JSONL_PATH,
    DEFAULT_LOCK_PATH,
    DEFAULT_MODEM_AUDIT_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_STATUS_PATH,
    DIAG_GNSS_LOG_CODES,
    LIVE_STATES,
    STANDBY_STATES,
    STATE_STANDBY_NO_USB_SERIAL,
)
from deck.lab.gnss_probe.io_utils import is_lock_held
from deck.lab.runtime import (
    load_json_opt,
    load_jsonl as _runtime_load_jsonl,
)

MIN_CONSECUTIVE_3D_FIXES = 10
MIN_SATS_3D = 4


def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    return _runtime_load_jsonl(path, skip_invalid=True)


def is_valid_3d_fix(rec: Dict[str, Any]) -> bool:
    """Return True iff ``rec`` is a valid 3D fix meeting Gate 1 field constraints."""
    if not isinstance(rec, dict):
        return False
    if not is_strict_true(rec.get("fix_valid")):
        return False
    lat_f = as_finite_number(rec.get("lat"))
    lon_f = as_finite_number(rec.get("lon"))
    alt_f = as_finite_number(rec.get("alt"))
    sats_i = as_strict_int(rec.get("sats"))
    cn0_f = as_finite_number(rec.get("cn0"))
    if (
        lat_f is None
        or lon_f is None
        or alt_f is None
        or sats_i is None
        or cn0_f is None
    ):
        return False
    if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
        return False
    if sats_i < MIN_SATS_3D or cn0_f <= 0.0:
        return False
    return True


def verify_consecutive_fixes(
    records: Sequence[Dict[str, Any]],
    min_consecutive: int = MIN_CONSECUTIVE_3D_FIXES,
) -> Dict[str, Any]:
    """Verify at least ``min_consecutive`` consecutive valid 3D fixes in ``records``."""
    best_run = 0
    current_run = 0
    valid_total = 0

    for rec in records:
        if is_valid_3d_fix(rec):
            valid_total += 1
            current_run += 1
            if current_run > best_run:
                best_run = current_run
        else:
            current_run = 0

    passed = best_run >= min_consecutive
    return {
        "passed": passed,
        "reason": (
            f"verified {best_run} consecutive valid 3D fixes (required >= {min_consecutive})"
            if passed
            else f"max consecutive valid 3D fixes is {best_run} < required {min_consecutive}"
        ),
        "total_records": len(records),
        "valid_3d_fixes": valid_total,
        "max_consecutive_3d_fixes": best_run,
        "required_consecutive_3d_fixes": min_consecutive,
    }


def verify_unplug_replug_recovery(events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Verify LIVE_USB_* -> STANDBY_NO_USB_SERIAL -> LIVE_USB_* recovery sequence."""
    states = [str(ev.get("state", "")) for ev in events if ev.get("state")]
    stage = 0  # 0: waiting LIVE, 1: saw LIVE waiting STANDBY_NO_USB_SERIAL, 2: saw STANDBY waiting LIVE
    for st in states:
        if stage == 0 and st in LIVE_STATES:
            stage = 1
        elif stage == 1 and st == STATE_STANDBY_NO_USB_SERIAL:
            stage = 2
        elif stage == 2 and st in LIVE_STATES:
            stage = 3
            break

    passed = stage == 3
    return {
        "passed": passed,
        "reason": (
            "verified clean unplug-replug recovery (LIVE -> STANDBY_NO_USB_SERIAL -> LIVE)"
            if passed
            else f"unplug-replug recovery incomplete (stage={stage}/3)"
        ),
        "event_count": len(events),
        "stage_reached": stage,
    }


def verify_zero_mock_status(status: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Verify status.json obeys ZERO-MOCK rules."""
    if status is None:
        return {"passed": False, "reason": "status.json missing or unreadable"}
    if not isinstance(status, dict):
        return {"passed": False, "reason": "status.json payload is not a JSON object"}

    raw_synthetic = status.get("synthetic_rows", 0)
    synthetic_rows = as_non_negative_int(raw_synthetic)
    if synthetic_rows is None:
        return {
            "passed": False,
            "reason": f"synthetic_rows is invalid: {raw_synthetic!r}",
        }
    if synthetic_rows != 0:
        return {"passed": False, "reason": "synthetic_rows is non-zero"}

    state = str(status.get("state", ""))
    if state in STANDBY_STATES:
        for coord_field in ("lat", "lon", "alt"):
            if status.get(coord_field) is not None:
                return {
                    "passed": False,
                    "reason": f"STANDBY state {state} has non-null {coord_field}",
                }

    return {"passed": True, "reason": f"zero-mock status valid (state={state})"}


def verify_modem_audit_artifact(audit: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Verify modem_audit.json is read-only, never opened /dev/diag, and covers 0x1476-0x1478."""
    if audit is None:
        return {"passed": False, "reason": "modem_audit.json missing or unreadable"}
    if not isinstance(audit, dict):
        return {"passed": False, "reason": "modem_audit.json payload is not a JSON object"}
    if audit.get("audit_mode") != "READ_ONLY" or not is_strict_false(audit.get("diag_opened")):
        return {"passed": False, "reason": "modem audit was not strictly read-only"}

    raw_synthetic = audit.get("synthetic_rows", 0)
    synthetic_rows = as_non_negative_int(raw_synthetic)
    if synthetic_rows is None:
        return {
            "passed": False,
            "reason": f"modem audit synthetic_rows is invalid: {raw_synthetic!r}",
        }
    if synthetic_rows != 0:
        return {"passed": False, "reason": "modem audit reported synthetic_rows != 0"}

    diag = audit.get("diag_gnss")
    if not isinstance(diag, dict):
        return {
            "passed": False,
            "reason": "modem audit diag_gnss section is missing or not a JSON object",
        }
    qmi_loc = audit.get("qmi_loc")
    if not isinstance(qmi_loc, dict):
        return {
            "passed": False,
            "reason": "modem audit qmi_loc section is missing or not a JSON object",
        }

    raw_log_codes = diag.get("log_codes")
    if not isinstance(raw_log_codes, list):
        return {
            "passed": False,
            "reason": "modem audit diag_gnss.log_codes is missing or not a list",
        }
    codes = set()
    for entry in raw_log_codes:
        if isinstance(entry, dict):
            code_int = as_strict_int(entry.get("code_int"))
            if code_int is not None:
                codes.add(code_int)
    expected = set(DIAG_GNSS_LOG_CODES.keys())
    if not expected.issubset(codes):
        return {
            "passed": False,
            "reason": f"missing DIAG GNSS log codes: {sorted(expected - codes)}",
        }
    if diag.get("diag_busy") and diag.get("probe_allowed_now"):
        return {
            "passed": False,
            "reason": "diag_busy=True but probe_allowed_now=True (unsafe contention)",
        }

    return {
        "passed": True,
        "reason": f"read-only modem audit verified (diag_state={diag.get('state')})",
        "diag_state": diag.get("state"),
        "qmi_loc_readiness": qmi_loc.get("readiness"),
    }


def verify_geojson_projection(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Project verified lab rows into in-memory ``gnss(ts,lat,lon,alt,sats,cn0)`` and validate GeoJSON.

    Mirrors ``deck/rf_collector.py:L43`` and ``deck/deck_server.py:L1310-L1318`` without
    touching production ``rf.db``.
    """
    valid_rows = [r for r in records if is_valid_3d_fix(r)]
    if not valid_rows:
        return {
            "passed": False,
            "reason": "no verified 3D fix rows available for GeoJSON export dry-run",
            "feature_count": 0,
        }

    validated_tuples = []
    for r in valid_rows:
        ts_f = as_finite_number(r.get("ts"))
        lat_f = as_finite_number(r.get("lat"))
        lon_f = as_finite_number(r.get("lon"))
        alt_f = as_finite_number(r.get("alt"))
        sats_i = as_strict_int(r.get("sats"))
        cn0_f = as_finite_number(r.get("cn0"))
        if ts_f is None:
            return {
                "passed": False,
                "reason": "verified 3D fix row is missing or has non-finite ts field",
                "feature_count": 0,
            }
        if (
            lat_f is None
            or lon_f is None
            or alt_f is None
            or sats_i is None
            or cn0_f is None
        ):
            return {
                "passed": False,
                "reason": "verified 3D fix row has non-finite numeric fields",
                "feature_count": 0,
            }
        validated_tuples.append((ts_f, lat_f, lon_f, alt_f, sats_i, cn0_f))

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL)"
        )
        for row_tuple in validated_tuples:
            conn.execute("INSERT INTO gnss VALUES(?,?,?,?,?,?)", row_tuple)
        conn.commit()

        features: List[Dict[str, Any]] = []
        for ts, lat, lon, alt, sats, cn0 in conn.execute("SELECT ts,lat,lon,alt,sats,cn0 FROM gnss"):
            features.append(
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [lon, lat]},
                    "properties": {"ts": ts, "alt": alt, "sats": sats, "cn0": cn0},
                }
            )
    finally:
        conn.close()

    fc = {
        "type": "FeatureCollection",
        "features": features,
        "meta": {"note": "coordinates only from live GNSS fixes; empty until fix feed exists"},
    }

    def _is_valid_feature(feat: Dict[str, Any]) -> bool:
        if feat.get("type") != "Feature":
            return False
        geom = feat.get("geometry")
        props = feat.get("properties")
        if not isinstance(geom, dict) or not isinstance(props, dict):
            return False
        if geom.get("type") != "Point":
            return False
        coords = geom.get("coordinates")
        if not isinstance(coords, list) or len(coords) != 2:
            return False
        lon_v = as_finite_number(coords[0])
        lat_v = as_finite_number(coords[1])
        ts_v = as_finite_number(props.get("ts"))
        alt_v = as_finite_number(props.get("alt"))
        sats_v = as_strict_int(props.get("sats"))
        cn0_v = as_finite_number(props.get("cn0"))
        if (
            lon_v is None
            or lat_v is None
            or ts_v is None
            or alt_v is None
            or sats_v is None
            or cn0_v is None
        ):
            return False
        return (
            -180.0 <= lon_v <= 180.0
            and -90.0 <= lat_v <= 90.0
            and sats_v >= MIN_SATS_3D
            and cn0_v > 0.0
        )

    valid_feats = all(_is_valid_feature(f) for f in fc["features"])
    if not valid_feats or not fc["features"]:
        return {
            "passed": False,
            "reason": "projected GeoJSON features failed structural validation",
            "feature_count": len(fc["features"]),
        }

    try:
        json.dumps(fc, allow_nan=False)
    except (TypeError, ValueError) as exc:
        return {
            "passed": False,
            "reason": f"projected GeoJSON failed strict JSON serialization: {exc}",
            "feature_count": len(fc["features"]),
        }

    return {
        "passed": True,
        "reason": f"projected {len(fc['features'])} valid GeoJSON Point feature(s) via gnss table schema",
        "feature_count": len(fc["features"]),
        "sample_feature": fc["features"][0],
    }


def verify_run(
    out_dir: Path = DEFAULT_OUT_DIR,
    min_consecutive_fixes: int = MIN_CONSECUTIVE_3D_FIXES,
    require_recovery: bool = True,
) -> Dict[str, Any]:
    """Run all offline verification checks on ``out_dir``."""
    out_path = Path(out_dir)
    records = load_jsonl(out_path / DEFAULT_JSONL_PATH.name)
    events = load_jsonl(out_path / DEFAULT_EVENTS_PATH.name)
    status = load_json_opt(out_path / DEFAULT_STATUS_PATH.name)
    audit = load_json_opt(out_path / DEFAULT_MODEM_AUDIT_PATH.name)
    lock_held = is_lock_held(out_path / DEFAULT_LOCK_PATH.name)

    fixes_res = verify_consecutive_fixes(records, min_consecutive=min_consecutive_fixes)
    recovery_res = verify_unplug_replug_recovery(events)
    zero_mock_res = verify_zero_mock_status(status)
    modem_res = verify_modem_audit_artifact(audit)
    geojson_res = verify_geojson_projection(records)
    lock_res = {
        "passed": not lock_held,
        "reason": "lockfile cleanly released" if not lock_held else "lockfile is still held",
    }

    checks = {
        "consecutive_3d_fixes": fixes_res,
        "unplug_replug_recovery": recovery_res,
        "zero_mock_status": zero_mock_res,
        "modem_audit": modem_res,
        "geojson_projection": geojson_res,
        "lockfile_released": lock_res,
    }
    required_keys = [
        "consecutive_3d_fixes",
        "zero_mock_status",
        "modem_audit",
        "geojson_projection",
        "lockfile_released",
    ]
    if require_recovery:
        required_keys.append("unplug_replug_recovery")

    passed = all(checks[k]["passed"] for k in required_keys)
    return {
        "out_dir": str(out_path),
        "passed": passed,
        "checks": checks,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline verification for deck/lab/gnss_probe/ recorded runs."
    )
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--min-consecutive-fixes", type=int, default=MIN_CONSECUTIVE_3D_FIXES)
    parser.add_argument(
        "--no-require-recovery",
        action="store_true",
        help="Do not require unplug-replug recovery events for pass.",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    result = verify_run(
        out_dir=args.out_dir,
        min_consecutive_fixes=args.min_consecutive_fixes,
        require_recovery=not args.no_require_recovery,
    )
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"[GNSS-LAB VERIFY] passed={result['passed']}")
        for name, chk in result["checks"].items():
            print(f"  {name}: {'PASS' if chk['passed'] else 'FAIL'} — {chk['reason']}")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
