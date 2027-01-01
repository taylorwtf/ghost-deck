#!/usr/bin/env python3
"""Graduation gate evaluator for promoting the 3D rfmap occupancy lab into production.

Reuses ``deck/lab/gates.py`` to evaluate Gates 1-4:
- Gate 1: Offline 8-room floorplan geometry parity (``amap_es56.js:L81-L92``),
          8-room attribution self-check, strict zero-mock standby verification,
          and production isolation audit.
- Gate 2: Real on-device calibration (``room_calibration.json``) and live
          atomic inference output (``occupancy_state.json``) with valid schema
          and zero-mock standby compliance.
- Gate 3: 20-minute soak test keeping combined production + lab RSS < 350 MB
          with zero OOM events (via ``deck.lab.gates.evaluate_soak_gate``).
- Gate 4: Production promotion into ``deck/deck_server.py`` (``/api/stage2``)
          and ``deck/amap_es56.js`` read-only floorplan overlay (BLOCKED until
          Gates 1-3 all PASS).
"""

from __future__ import annotations

import json
import math
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gates import (
    DEFAULT_MIN_SOAK_DURATION_SEC,
    assemble_gate_report,
    evaluate_soak_gate,
    run_gates_cli,
)
from deck.lab.rfmap import (
    DEFAULT_OUT_DIR,
    DEFAULT_SOAK_REPORT_PATH,
    REASON_OK,
    REASON_STALE_RF_INPUT,
    REASON_UNCALIBRATED,
    RSS_BUDGET_MB,
    STATE_OCCUPIED,
    STATE_QUIET,
    STATE_STANDBY,
)
from deck.lab.rfmap.floorplan import (
    APAnchor,
    DEFAULT_AMAP_ROOMS,
    FloorplanConfig,
    Point3D,
    ROOM_IDS,
)
from deck.lab.rfmap.model import (
    DEFAULT_MAX_STALE_SEC,
    RoomOccupancyScorer,
    SCHEMA_VERSION,
    _is_valid_schema_version,
    build_quiet_baseline,
    build_room_profile,
    is_room_calibrated,
    resolve_calibration_floorplan,
    validate_occupancy_state,
)
from deck.lab.runtime import (
    JSON_LOAD_MISSING,
    JSON_LOAD_OK,
    load_json_with_status,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
MIN_SOAK_DURATION_SEC = DEFAULT_MIN_SOAK_DURATION_SEC
AMAP_JS_REL_PATH = Path("deck") / "amap_es56.js"

PRODUCTION_ISOLATION_FILES: Sequence[str] = (
    "deck/deck_server.py",
    "deck/amap_es56.js",
    "deck/rf_collector.py",
    "deck/deck_watchdog.sh",
    "deck/deck_supervisor.py",
)


def _is_finite_number(value: Any) -> bool:
    """Return True if value is a finite JSON number (excluding bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _extract_balanced_block(
    text: str, start_idx: int, open_ch: str, close_ch: str
) -> Tuple[str, int]:
    """Extract balanced delimited JS block starting at ``start_idx``, skipping strings/comments."""
    if start_idx < 0 or start_idx >= len(text) or text[start_idx] != open_ch:
        raise ValueError(f"expected {open_ch!r} at offset {start_idx}")
    depth = 0
    in_quote: Optional[str] = None
    in_line_comment = False
    in_block_comment = False
    i = start_idx
    n = len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
            else:
                i += 1
            continue
        if in_quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch in ("'", '"'):
            in_quote = ch
            i += 1
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[start_idx : i + 1], i + 1
        i += 1
    raise ValueError(f"unterminated {open_ch}...{close_ch} block starting at offset {start_idx}")


def _parse_amap_js_rooms(amap_path: Path) -> List[Dict[str, Any]]:
    """Parse ``DEFAULT.rooms`` definitions from ``deck/amap_es56.js`` using stdlib only."""
    if not amap_path.is_file():
        raise ValueError(f"amap_es56.js not found at {amap_path}")
    try:
        text = amap_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"failed to read {amap_path}: {exc}") from exc

    default_match = re.search(r"\b(?:const|let|var)\s+DEFAULT\s*=\s*\{", text)
    if default_match is None:
        default_match = re.search(r"\bDEFAULT\s*=\s*\{", text)
    if default_match is None:
        raise ValueError("could not locate DEFAULT object in deck/amap_es56.js")

    default_block, _ = _extract_balanced_block(text, default_match.end() - 1, "{", "}")
    rooms_match = re.search(r"\brooms\s*:\s*\[", default_block)
    if rooms_match is None:
        raise ValueError("could not locate DEFAULT.rooms array in deck/amap_es56.js")

    rooms_array, _ = _extract_balanced_block(
        default_block, rooms_match.end() - 1, "[", "]"
    )

    rooms: List[Dict[str, Any]] = []
    idx = 1
    end = len(rooms_array) - 1
    while idx < end:
        ch = rooms_array[idx]
        if ch == "{":
            obj_text, next_idx = _extract_balanced_block(rooms_array, idx, "{", "}")
            id_match = re.search(r'\bid\s*:\s*(?:"([^"]+)"|\'([^\']+)\')', obj_text)
            if id_match is None:
                raise ValueError(f"room entry missing id in DEFAULT.rooms: {obj_text[:80]}")
            room_id = id_match.group(1) if id_match.group(1) is not None else id_match.group(2)

            poly_match = re.search(r"\bp\s*:\s*\[", obj_text)
            if poly_match is None:
                raise ValueError(f"room {room_id!r} missing polygon 'p' in DEFAULT.rooms")
            poly_text, _ = _extract_balanced_block(
                obj_text, poly_match.end() - 1, "[", "]"
            )
            # Strip trailing commas before closing brackets; JSON natively parses 1e3 etc.
            poly_json = re.sub(r",\s*\]", "]", poly_text)
            try:
                raw_poly = json.loads(poly_json)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"failed to parse polygon for room {room_id!r}: {exc}"
                ) from exc
            if not isinstance(raw_poly, list) or not raw_poly:
                raise ValueError(f"room {room_id!r} has empty or non-list polygon")
            coords: List[List[float]] = []
            for pt in raw_poly:
                if (
                    not isinstance(pt, list)
                    or len(pt) != 2
                    or not _is_finite_number(pt[0])
                    or not _is_finite_number(pt[1])
                ):
                    raise ValueError(
                        f"room {room_id!r} has invalid polygon vertex {pt!r}"
                    )
                coords.append([float(pt[0]), float(pt[1])])
            rooms.append({"id": room_id, "p": coords})
            idx = next_idx
        else:
            idx += 1

    return rooms


def _verify_amap_geometry_parity(repo_root: Path = REPO_ROOT) -> List[str]:
    """Compare ``deck/amap_es56.js`` DEFAULT.rooms against ``DEFAULT_AMAP_ROOMS``."""
    amap_path = repo_root / AMAP_JS_REL_PATH
    try:
        js_rooms = _parse_amap_js_rooms(amap_path)
    except ValueError as exc:
        return [f"amap_es56.js geometry parse error: {exc}"]

    failures: List[str] = []
    expected_ids = list(ROOM_IDS)
    js_ids = [r["id"] for r in js_rooms]
    if len(js_rooms) != len(DEFAULT_AMAP_ROOMS):
        failures.append(
            f"amap_es56.js room count mismatch: found {len(js_rooms)}, "
            f"expected {len(DEFAULT_AMAP_ROOMS)}"
        )
    if js_ids != expected_ids:
        failures.append(
            f"amap_es56.js room IDs mismatch: js={js_ids} != floorplan={expected_ids}"
        )
        return failures

    for js_room, exp_room in zip(js_rooms, DEFAULT_AMAP_ROOMS):
        rid = exp_room["id"]
        exp_poly = [[float(pt[0]), float(pt[1])] for pt in exp_room["p"]]
        js_poly = js_room["p"]
        if len(js_poly) != len(exp_poly):
            failures.append(
                f"amap_es56.js room '{rid}' vertex count mismatch: "
                f"js={len(js_poly)} != floorplan={len(exp_poly)}"
            )
            continue
        for v_idx, (js_pt, exp_pt) in enumerate(zip(js_poly, exp_poly)):
            if not (
                math.isclose(js_pt[0], exp_pt[0], rel_tol=0.0, abs_tol=1e-6)
                and math.isclose(js_pt[1], exp_pt[1], rel_tol=0.0, abs_tol=1e-6)
            ):
                failures.append(
                    f"amap_es56.js room '{rid}' vertex {v_idx} mismatch: "
                    f"js={js_pt} != floorplan={exp_pt}"
                )
    return failures


RFMAP_READONLY_BEGIN_MARKER = "# --- BEGIN READ-ONLY /api/rfmap STATUS ---"
RFMAP_READONLY_END_MARKER = "# --- END READ-ONLY /api/rfmap STATUS ---"


def _strip_allowlisted_rfmap_status_blocks(text: str) -> Tuple[str, Optional[str]]:
    """Strip explicitly delimited read-only ``/api/rfmap`` status blocks from ``deck_server.py``.

    Returns ``(stripped_text, error_reason)`` where ``error_reason`` is non-None
    if markers are unbalanced or if a delimited block touches ``/api/stage2`` or
    ``s2_bundle`` / ``get_s2_snapshot`` / ``meta_api``.
    """
    forbidden_in_block = re.compile(
        r"(/api/stage2\b|\bs2_bundle\b|\bget_s2_snapshot\b|\bmeta_api\b)"
    )
    out_parts: List[str] = []
    pos = 0
    while True:
        start = text.find(RFMAP_READONLY_BEGIN_MARKER, pos)
        if start == -1:
            if text.find(RFMAP_READONLY_END_MARKER, pos) != -1:
                return text, "unmatched END marker for read-only /api/rfmap status block"
            out_parts.append(text[pos:])
            break
        end = text.find(RFMAP_READONLY_END_MARKER, start + len(RFMAP_READONLY_BEGIN_MARKER))
        if end == -1:
            return text, "unclosed BEGIN marker for read-only /api/rfmap status block"
        block = text[start : end + len(RFMAP_READONLY_END_MARKER)]
        if forbidden_in_block.search(block):
            return (
                text,
                "read-only /api/rfmap status block must not reference /api/stage2, s2_bundle, get_s2_snapshot, or meta_api",
            )
        out_parts.append(text[pos:start])
        pos = end + len(RFMAP_READONLY_END_MARKER)
    return "".join(out_parts), None


def _check_production_isolation(repo_root: Path = REPO_ROOT) -> List[str]:
    """Verify production files do not wire ``deck.lab.rfmap`` into production paths prematurely.

    Read-only ``/api/rfmap`` gate-status & occupancy exposure in ``deck/deck_server.py``
    is explicitly allowlisted when enclosed in ``RFMAP_READONLY_BEGIN_MARKER`` /
    ``RFMAP_READONLY_END_MARKER`` and decoupled from ``/api/stage2`` and ``meta_api``.
    """
    violations: List[str] = []
    pattern = re.compile(r"(deck\.lab\.rfmap|lab/rfmap|room_calibration\.json|occupancy_state\.json)")
    for rel in PRODUCTION_ISOLATION_FILES:
        path = repo_root / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        scan_text = text
        if rel == "deck/deck_server.py":
            scan_text, marker_err = _strip_allowlisted_rfmap_status_blocks(text)
            if marker_err is not None:
                violations.append(f"{rel}: {marker_err}")
                continue
        if pattern.search(scan_text):
            violations.append(f"{rel} references rfmap lab before Gate 4 promotion")
    return violations


def _run_offline_self_check(repo_root: Path = REPO_ROOT) -> Dict[str, Any]:
    """Run deterministic offline geometry, zero-mock standby, and 8-room attribution checks."""
    failures: List[str] = []

    # 1. Verify all 8 rooms match deck/amap_es56.js polygon definitions and have positive 3D volume
    failures.extend(_verify_amap_geometry_parity(repo_root=repo_root))
    fp = FloorplanConfig.default()
    if fp.room_ids != ROOM_IDS or len(fp.rooms) != 8:
        failures.append(f"expected 8 rooms matching amap_es56.js, got {fp.room_ids}")
    for room in fp.rooms:
        if room.volume_m3 <= 0.0:
            failures.append(f"room {room.room_id} has non-positive 3D volume {room.volume_m3}")

    # 2. Verify strict ZERO-MOCK standby when uncalibrated
    now = 1_750_000_000.0
    uncal_scorer = RoomOccupancyScorer(floorplan=fp, calibration=None)
    uncal_res = uncal_scorer.score(
        {"aa:bb:cc:dd:ee:01": {"rssi_dbm": -55.0, "variance_dbm2": 0.5}},
        sample_ts=now,
        now=now,
    )
    if uncal_res["overall_state"] != STATE_STANDBY or uncal_res["reason"] != REASON_UNCALIBRATED:
        failures.append(
            f"uncalibrated scorer expected STANDBY/UNCALIBRATED, got "
            f"{uncal_res['overall_state']}/{uncal_res['reason']}"
        )
    if any(r["state"] != STATE_STANDBY or r["probability"] is not None for r in uncal_res["rooms"]):
        failures.append("uncalibrated scorer emitted non-STANDBY or non-null probability")

    # 3. Build deterministic 8-room calibration fixture (8 distinct BSSIDs, 1 primary per room)
    bssids = [f"aa:bb:cc:dd:ee:{i + 1:02x}" for i in range(8)]
    quiet_frames = [
        {"bssids": {b: -60.0 + ((s % 3) - 1) * 0.2 for b in bssids}}
        for s in range(6)
    ]
    quiet = build_quiet_baseline(quiet_frames)
    ap_anchors = {}
    rooms_cal: Dict[str, Any] = {}
    for idx, room in enumerate(fp.rooms):
        c = room.centroid_m
        ap_anchors[bssids[idx]] = APAnchor(
            bssid=bssids[idx],
            position=Point3D(x=c.x, y=c.y, z=2.2),
            freq_mhz=2437.0,
            label=room.room_id,
        )
        room_frames = []
        for s in range(6):
            obs = {}
            for b_idx, b in enumerate(bssids):
                if b_idx == idx:
                    obs[b] = -60.0 - 7.5 + ((s % 2) * 2 - 1) * 1.8
                else:
                    obs[b] = -60.0 + ((s % 3) - 1) * 0.2
            room_frames.append({"bssids": obs})
        rooms_cal[room.room_id] = build_room_profile(
            room.room_id,
            room_frames,
            quiet,
            tablet_anchor=fp.tablet_anchor.to_dict(),
            ceiling_z_m=fp.ceiling_z_m,
        )

    fp_with_aps = FloorplanConfig.default(ap_anchors=ap_anchors)
    cal = {
        "schema_version": SCHEMA_VERSION,
        "floorplan": fp_with_aps.to_dict(),
        "quiet_baseline": quiet,
        "rooms": rooms_cal,
    }
    scorer = RoomOccupancyScorer(floorplan=fp_with_aps, calibration=cal)

    # 4. Verify stale RF input -> STANDBY (STALE_RF_INPUT)
    stale_res = scorer.score(
        {b: {"rssi_dbm": -60.0, "variance_dbm2": 0.1} for b in bssids},
        sample_ts=now - 120.0,
        now=now,
    )
    if stale_res["overall_state"] != STATE_STANDBY or stale_res["reason"] != REASON_STALE_RF_INPUT:
        failures.append("stale RF input did not transition to STANDBY/STALE_RF_INPUT")

    # 5. Verify quiet scene -> QUIET
    quiet_res = scorer.score(
        {b: {"rssi_dbm": -60.0, "variance_dbm2": 0.04} for b in bssids},
        sample_ts=now,
        now=now,
    )
    if quiet_res["overall_state"] != STATE_QUIET:
        failures.append(f"quiet scene expected QUIET, got {quiet_res['overall_state']}")

    # 6. Verify attribution across all 8 rooms
    attributed = 0
    for idx, room in enumerate(fp_with_aps.rooms):
        live = {
            b: (
                {"rssi_dbm": -67.5, "variance_dbm2": 3.24}
                if b_idx == idx
                else {"rssi_dbm": -60.0, "variance_dbm2": 0.04}
            )
            for b_idx, b in enumerate(bssids)
        }
        res = scorer.score(live, sample_ts=now, now=now)
        if res["overall_state"] == STATE_OCCUPIED and res["active_room"] == room.room_id:
            attributed += 1
        else:
            failures.append(
                f"room attribution failed for {room.room_id}: "
                f"got state={res['overall_state']} active={res['active_room']}"
            )

    return {
        "passed": len(failures) == 0,
        "rooms_verified": attributed,
        "total_rooms": len(DEFAULT_AMAP_ROOMS),
        "failures": failures,
    }


def evaluate_gate_1(
    out_dir: Path,
    *,
    repo_root: Path = REPO_ROOT,
) -> Dict[str, Any]:
    """Gate 1: Offline model, 8-room geometry, zero-mock standby & production isolation."""
    self_check = _run_offline_self_check(repo_root=repo_root)
    isolation_violations = _check_production_isolation(repo_root=repo_root)

    failures = list(self_check["failures"]) + isolation_violations
    if failures:
        return {
            "gate": 1,
            "name": "offline_model_standby_and_isolation",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "rooms_verified": self_check["rooms_verified"],
            "isolation_violations": isolation_violations,
        }

    return {
        "gate": 1,
        "name": "offline_model_standby_and_isolation",
        "status": "PASS",
        "reason": (
            f"verified 8-room geometry parity, {self_check['rooms_verified']}/8 room "
            "attribution, zero-mock STANDBY, and production isolation"
        ),
        "rooms_verified": self_check["rooms_verified"],
        "isolation_violations": [],
    }


def evaluate_gate_2(
    out_dir: Path,
    *,
    now: Optional[float] = None,
    max_state_age_s: float = DEFAULT_MAX_STALE_SEC,
) -> Dict[str, Any]:
    """Gate 2: Real on-device calibration profile & live occupancy state verification."""
    if now is not None and (not _is_finite_number(now) or float(now) <= 0.0):
        raise ValueError(f"now must be a finite positive number, got {now!r}")
    if not _is_finite_number(max_state_age_s) or float(max_state_age_s) <= 0.0:
        raise ValueError(
            f"max_state_age_s must be a finite positive number, got {max_state_age_s!r}"
        )
    eval_now = time.time() if now is None else float(now)
    max_age_s = float(max_state_age_s)

    cal_path = out_dir / "room_calibration.json"
    state_path = out_dir / "occupancy_state.json"

    cal_res = load_json_with_status(cal_path)
    if cal_res.status == JSON_LOAD_MISSING:
        return {
            "gate": 2,
            "name": "on_device_calibration_and_zero_mock",
            "status": "PENDING",
            "reason": f"no calibration profile found at {cal_path}",
            "calibrated_rooms": 0,
        }
    if cal_res.status != JSON_LOAD_OK or cal_res.data is None:
        return {
            "gate": 2,
            "name": "on_device_calibration_and_zero_mock",
            "status": "FAIL",
            "reason": cal_res.reason or f"invalid calibration profile at {cal_path}",
            "calibrated_rooms": 0,
        }
    cal = cal_res.data

    failures: List[str] = []
    cal_ver = cal.get("schema_version")
    if not _is_valid_schema_version(cal_ver):
        failures.append(f"unexpected calibration schema_version={cal_ver}")
    quiet = cal.get("quiet_baseline")
    if not isinstance(quiet, dict) or not quiet:
        failures.append("quiet_baseline is empty or missing")

    quiet_baseline_epoch = cal.get("quiet_baseline_epoch")
    resolved_fp, floorplan_valid = resolve_calibration_floorplan(cal)
    if not floorplan_valid:
        failures.append("invalid floorplan in room_calibration.json")

    rooms_cal = cal.get("rooms")
    calibrated_ids: List[str] = []
    if floorplan_valid and isinstance(rooms_cal, dict) and isinstance(quiet, dict):
        expected_tablet_anchor = resolved_fp.tablet_anchor.to_dict()
        expected_ceiling_z_m = resolved_fp.ceiling_z_m
        for rid in resolved_fp.room_ids:
            entry = rooms_cal.get(rid)
            if is_room_calibrated(
                entry,
                quiet,
                quiet_baseline_epoch=quiet_baseline_epoch,
                expected_tablet_anchor=expected_tablet_anchor,
                expected_ceiling_z_m=expected_ceiling_z_m,
            ):
                calibrated_ids.append(rid)

    if not calibrated_ids:
        failures.append("zero calibrated rooms in room_calibration.json")

    state_res = load_json_with_status(state_path)
    if state_res.status == JSON_LOAD_MISSING:
        if failures:
            return {
                "gate": 2,
                "name": "on_device_calibration_and_zero_mock",
                "status": "FAIL",
                "reason": "; ".join(failures),
                "calibrated_rooms": len(calibrated_ids),
            }
        return {
            "gate": 2,
            "name": "on_device_calibration_and_zero_mock",
            "status": "PENDING",
            "reason": f"calibration present ({len(calibrated_ids)}/{len(resolved_fp.room_ids)} rooms) but no live state at {state_path}",
            "calibrated_rooms": len(calibrated_ids),
        }
    if state_res.status != JSON_LOAD_OK or state_res.data is None:
        failures.append(
            state_res.reason or f"invalid occupancy state at {state_path}"
        )
        return {
            "gate": 2,
            "name": "on_device_calibration_and_zero_mock",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "calibrated_rooms": len(calibrated_ids),
        }
    state = state_res.data

    overall_state = state.get("overall_state")

    sample_ts = state.get("sample_ts")
    state_ts = state.get("ts")
    valid_sample_ts = _is_finite_number(sample_ts) and float(sample_ts) > 0.0
    valid_state_ts = _is_finite_number(state_ts) and float(state_ts) > 0.0
    if not valid_sample_ts:
        failures.append(
            f"occupancy_state sample_ts={sample_ts} must be a finite positive number"
        )
    if not valid_state_ts:
        failures.append(
            f"occupancy_state ts={state_ts} must be a finite positive number"
        )
    if valid_state_ts:
        state_wall_delta = eval_now - float(state_ts)
        if state_wall_delta > max_age_s:
            failures.append(
                f"occupancy_state ts is stale "
                f"(wall-clock age {state_wall_delta:.3f}s > {max_age_s}s)"
            )
        elif state_wall_delta < -max_age_s:
            failures.append(
                f"occupancy_state ts is in the future "
                f"(wall-clock skew {-state_wall_delta:.3f}s > {max_age_s}s)"
            )
    if valid_sample_ts:
        sample_wall_delta = eval_now - float(sample_ts)
        if sample_wall_delta > max_age_s:
            failures.append(
                f"occupancy_state sample_ts is stale "
                f"(wall-clock age {sample_wall_delta:.3f}s > {max_age_s}s)"
            )
        elif sample_wall_delta < -max_age_s:
            failures.append(
                f"occupancy_state sample_ts is in the future "
                f"(wall-clock skew {-sample_wall_delta:.3f}s > {max_age_s}s)"
            )
    if valid_sample_ts and valid_state_ts:
        age_sec = float(state_ts) - float(sample_ts)
        if age_sec < 0.0:
            failures.append(
                f"occupancy_state sample_ts is in the future (ts - sample_ts = {age_sec:.3f}s)"
            )
        elif age_sec > max_age_s:
            failures.append(
                f"occupancy_state sample_ts is stale "
                f"(age {age_sec:.3f}s > {max_age_s}s)"
            )

    failures.extend(
        validate_occupancy_state(
            state,
            floorplan=resolved_fp if floorplan_valid else None,
            calibrated_room_ids=calibrated_ids,
            require_active=True,
        )
    )

    if failures:
        return {
            "gate": 2,
            "name": "on_device_calibration_and_zero_mock",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "calibrated_rooms": len(calibrated_ids),
        }

    return {
        "gate": 2,
        "name": "on_device_calibration_and_zero_mock",
        "status": "PASS",
        "reason": (
            f"verified on-device calibration ({len(calibrated_ids)}/{len(resolved_fp.room_ids)} rooms, "
            f"{len(quiet)} baseline BSSIDs) and zero-mock occupancy state"
        ),
        "calibrated_rooms": len(calibrated_ids),
        "baseline_bssids": len(quiet),
        "overall_state": overall_state,
    }


def evaluate_gate_3(out_dir: Path) -> Dict[str, Any]:
    """Gate 3: 20-minute soak keeps combined production + lab RSS < 350 MB, 0 OOM, 0 restarts."""
    return evaluate_soak_gate(
        out_dir,
        gate_number=3,
        gate_name="soak_20m_rss_under_350mb",
        soak_filename=DEFAULT_SOAK_REPORT_PATH.name,
        min_duration_sec=MIN_SOAK_DURATION_SEC,
        rss_budget_mb=RSS_BUDGET_MB,
        use_nominal_duration=False,
        require_positive_rss=True,
        max_production_restarts=0,
    )


def evaluate_all_gates(
    out_dir: Path = DEFAULT_OUT_DIR,
    *,
    repo_root: Path = REPO_ROOT,
    now: Optional[float] = None,
    max_state_age_s: float = DEFAULT_MAX_STALE_SEC,
) -> Dict[str, Any]:
    """Evaluate Gates 1-3 and assemble Gate 4 production promotion readiness."""
    g1 = evaluate_gate_1(out_dir, repo_root=repo_root)
    g2 = evaluate_gate_2(out_dir, now=now, max_state_age_s=max_state_age_s)
    g3 = evaluate_gate_3(out_dir)
    return assemble_gate_report(
        out_dir,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-3 passed; eligible for read-only production wiring into "
            "/api/stage2 and deck/amap_es56.js room occupancy overlay"
        ),
        targets=[
            "deck/deck_server.py:L2915-L2935 (/api/stage2)",
            "deck/deck_server.py:L3059-L3067 (meta_api)",
            "deck/amap_es56.js:L81-L92 (read-only 8-room occupancy overlay)",
        ],
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description="Evaluate 3D rfmap room occupancy lab graduation gates (Gates 1-4).",
        banner="RFMAP-LAB GATES",
        default_out_dir=DEFAULT_OUT_DIR,
        evaluate_fn=lambda args: evaluate_all_gates(args.out_dir),
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
