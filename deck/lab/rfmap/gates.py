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
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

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
    REASON_STALE_RF_INPUT,
    REASON_UNCALIBRATED,
    RSS_BUDGET_MB,
    STATE_OCCUPIED,
    STATE_QUIET,
    STATE_STANDBY,
    VALID_ROOM_STATES,
)
from deck.lab.rfmap.floorplan import (
    APAnchor,
    DEFAULT_AMAP_ROOMS,
    FloorplanConfig,
    Point3D,
    ROOM_IDS,
)
from deck.lab.rfmap.model import (
    RoomOccupancyScorer,
    SCHEMA_VERSION,
    build_quiet_baseline,
    build_room_profile,
)
from deck.lab.runtime import load_json_opt

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
MIN_SOAK_DURATION_SEC = DEFAULT_MIN_SOAK_DURATION_SEC

PRODUCTION_ISOLATION_FILES: Sequence[str] = (
    "deck/deck_server.py",
    "deck/amap_es56.js",
    "deck/rf_collector.py",
    "deck/deck_watchdog.sh",
    "deck/deck_supervisor.py",
)


def _check_production_isolation(repo_root: Path = REPO_ROOT) -> List[str]:
    """Verify production files do not import or wire ``deck.lab.rfmap`` prematurely."""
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
        if pattern.search(text):
            violations.append(f"{rel} references rfmap lab before Gate 4 promotion")
    return violations


def _run_offline_self_check() -> Dict[str, Any]:
    """Run deterministic offline geometry, zero-mock standby, and 8-room attribution checks."""
    failures: List[str] = []

    # 1. Verify all 8 rooms match amap_es56.js polygon definitions and have positive 3D volume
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
        rooms_cal[room.room_id] = build_room_profile(room.room_id, room_frames, quiet)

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

    # 7. Verify Fresnel anchor weight polarity (intersecting room never penalized on equal residuals)
    living_room = fp.get_room("living_room")
    assert living_room is not None
    fresnel_bssid = "aa:bb:cc:dd:ff:01"
    fresnel_quiet = {
        fresnel_bssid: {
            "mean_rssi_dbm": -60.0,
            "variance_dbm2": 1.0,
            "std_dbm": 1.0,
            "sample_count": 6,
        }
    }
    identical_prof = {
        "calibrated": True,
        "sample_count": 6,
        "bssid_profiles": {
            fresnel_bssid: {
                "mean_rssi_dbm": -66.0,
                "variance_dbm2": 1.0,
                "std_dbm": 1.0,
                "delta_rssi_dbm": -6.0,
                "variance_ratio": 1.0,
                "perturbation_score": 6.0,
                "sample_count": 6,
            }
        },
    }
    fresnel_fp = FloorplanConfig.default(
        ap_anchors={
            fresnel_bssid: APAnchor(
                bssid=fresnel_bssid,
                position=Point3D(
                    x=living_room.centroid_m.x,
                    y=living_room.centroid_m.y,
                    z=2.2,
                ),
                freq_mhz=2437.0,
                label="living_room",
            )
        }
    )
    fresnel_scorer = RoomOccupancyScorer(
        floorplan=fresnel_fp,
        calibration={
            "schema_version": SCHEMA_VERSION,
            "floorplan": fresnel_fp.to_dict(),
            "quiet_baseline": fresnel_quiet,
            "rooms": {
                "living_room": dict(identical_prof, room_id="living_room"),
                "patio": dict(identical_prof, room_id="patio"),
            },
        },
    )
    fresnel_res = fresnel_scorer.score(
        {fresnel_bssid: {"rssi_dbm": -64.5, "variance_dbm2": 1.0}},
        sample_ts=now,
        now=now,
    )
    fresnel_by_id = {r["room_id"]: r for r in fresnel_res["rooms"]}
    lr_post = fresnel_by_id["living_room"]["bayesian_posterior"]
    patio_post = fresnel_by_id["patio"]["bayesian_posterior"]
    if lr_post is None or patio_post is None or lr_post < patio_post:
        failures.append(
            f"Fresnel weight polarity inverted: living_room={lr_post} < patio={patio_post}"
        )

    # 8. Verify 20-AP ambient dilution does not collapse occupancy to QUIET (narrow & wide profiles)
    twenty_bssids = [f"20:20:30:40:50:{i + 1:02x}" for i in range(20)]
    twenty_quiet = {
        b: {
            "mean_rssi_dbm": -60.0,
            "variance_dbm2": 1.0,
            "std_dbm": 1.0,
            "sample_count": 6,
        }
        for b in twenty_bssids
    }
    twenty_live = {
        b: (
            {"rssi_dbm": -62.5, "variance_dbm2": 1.0}
            if i < 2
            else {"rssi_dbm": -60.0, "variance_dbm2": 1.0}
        )
        for i, b in enumerate(twenty_bssids)
    }
    for profile_label, profile_bssids in (
        ("2-BSSID", twenty_bssids[:2]),
        ("20-BSSID", twenty_bssids),
    ):
        bssid_profs = {
            b: {
                "mean_rssi_dbm": -62.5 if i < 2 else -60.0,
                "variance_dbm2": 1.0,
                "std_dbm": 1.0,
                "delta_rssi_dbm": -2.5 if i < 2 else 0.0,
                "variance_ratio": 1.0,
                "perturbation_score": 2.5 if i < 2 else 0.0,
                "sample_count": 6,
            }
            for i, b in enumerate(profile_bssids)
        }
        dil_scorer = RoomOccupancyScorer(
            floorplan=fp,
            calibration={
                "schema_version": SCHEMA_VERSION,
                "floorplan": fp.to_dict(),
                "quiet_baseline": twenty_quiet,
                "rooms": {
                    "living_room": {
                        "room_id": "living_room",
                        "calibrated": True,
                        "sample_count": 6,
                        "bssid_profiles": bssid_profs,
                    }
                },
            },
        )
        dil_res = dil_scorer.score(twenty_live, sample_ts=now, now=now)
        if dil_res["overall_state"] != STATE_OCCUPIED or dil_res["active_room"] != "living_room":
            failures.append(
                f"20-AP ambient dilution failed ({profile_label}): "
                f"state={dil_res['overall_state']} active={dil_res['active_room']}"
            )

    # 9. Verify opposite-sign RSSI rejection (-6 dB shadowing vs +6 dB reflection)
    shadow_res = fresnel_scorer.score(
        {fresnel_bssid: {"rssi_dbm": -66.0, "variance_dbm2": 1.0}},
        sample_ts=now,
        now=now,
    )
    reflect_res = fresnel_scorer.score(
        {fresnel_bssid: {"rssi_dbm": -54.0, "variance_dbm2": 1.0}},
        sample_ts=now,
        now=now,
    )
    shadow_lr = {r["room_id"]: r for r in shadow_res["rooms"]}["living_room"]
    reflect_lr = {r["room_id"]: r for r in reflect_res["rooms"]}["living_room"]
    if (
        reflect_lr["probability"] is None
        or shadow_lr["probability"] is None
        or reflect_lr["probability"] >= shadow_lr["probability"]
        or reflect_lr["cosine_similarity"] >= shadow_lr["cosine_similarity"]
    ):
        failures.append(
            "opposite-sign RSSI reflection was not rejected relative to calibrated shadowing"
        )

    # 10. Verify non-finite timestamps return STANDBY with sample_ts=None and strict JSON
    for bad_ts in (float("nan"), float("inf")):
        bad_res = scorer.score(
            {b: {"rssi_dbm": -60.0, "variance_dbm2": 0.04} for b in bssids},
            sample_ts=bad_ts,
            now=now,
        )
        if (
            bad_res["overall_state"] != STATE_STANDBY
            or bad_res["active_room"] is not None
            or bad_res["sample_ts"] is not None
        ):
            failures.append(f"non-finite sample_ts={bad_ts} did not return STANDBY with sample_ts=None")
        try:
            json.dumps(bad_res, allow_nan=False)
        except ValueError:
            failures.append(f"non-finite sample_ts={bad_ts} failed strict JSON serialization")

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
    self_check = _run_offline_self_check()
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


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: Real on-device calibration profile & live occupancy state verification."""
    cal_path = out_dir / "room_calibration.json"
    state_path = out_dir / "occupancy_state.json"

    cal = load_json_opt(cal_path)
    if not cal:
        return {
            "gate": 2,
            "name": "on_device_calibration_and_zero_mock",
            "status": "PENDING",
            "reason": f"no calibration profile found at {cal_path}",
            "calibrated_rooms": 0,
        }

    failures: List[str] = []
    if cal.get("schema_version") != SCHEMA_VERSION:
        failures.append(f"unexpected calibration schema_version={cal.get('schema_version')}")
    quiet = cal.get("quiet_baseline")
    if not isinstance(quiet, dict) or not quiet:
        failures.append("quiet_baseline is empty or missing")

    rooms_cal = cal.get("rooms")
    calibrated_ids: List[str] = []
    if isinstance(rooms_cal, dict):
        for rid in ROOM_IDS:
            entry = rooms_cal.get(rid)
            if isinstance(entry, dict) and entry.get("calibrated") and entry.get("bssid_profiles"):
                calibrated_ids.append(rid)

    if not calibrated_ids:
        failures.append("zero calibrated rooms in room_calibration.json")

    state = load_json_opt(state_path)
    if not state:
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
            "reason": f"calibration present ({len(calibrated_ids)}/8 rooms) but no live state at {state_path}",
            "calibrated_rooms": len(calibrated_ids),
        }

    state_rooms = state.get("rooms")
    if not isinstance(state_rooms, list) or len(state_rooms) != len(ROOM_IDS):
        failures.append(f"occupancy_state.json must report all {len(ROOM_IDS)} rooms")
    else:
        for r in state_rooms:
            if not isinstance(r, dict):
                failures.append("invalid room entry in occupancy_state.json")
                break
            rid = r.get("room_id")
            r_state = r.get("state")
            if r_state not in VALID_ROOM_STATES:
                failures.append(f"room {rid} has invalid state={r_state}")
            # Enforce ZERO-MOCK: uncalibrated room in calibration must be STANDBY in state
            if rid not in calibrated_ids and r_state != STATE_STANDBY:
                failures.append(
                    f"ZERO-MOCK violation: uncalibrated room {rid} reported state={r_state}"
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
            f"verified on-device calibration ({len(calibrated_ids)}/8 rooms, "
            f"{len(quiet)} baseline BSSIDs) and zero-mock occupancy state"
        ),
        "calibrated_rooms": len(calibrated_ids),
        "baseline_bssids": len(quiet),
        "overall_state": state.get("overall_state"),
    }


def evaluate_gate_3(out_dir: Path) -> Dict[str, Any]:
    """Gate 3: 20-minute soak keeps combined production + lab RSS < 350 MB, 0 OOM."""
    return evaluate_soak_gate(
        out_dir,
        gate_number=3,
        gate_name="soak_20m_rss_under_350mb",
        soak_filename=DEFAULT_SOAK_REPORT_PATH.name,
        min_duration_sec=MIN_SOAK_DURATION_SEC,
        rss_budget_mb=RSS_BUDGET_MB,
        use_nominal_duration=True,
    )


def evaluate_all_gates(
    out_dir: Path = DEFAULT_OUT_DIR,
    *,
    repo_root: Path = REPO_ROOT,
) -> Dict[str, Any]:
    """Evaluate Gates 1-3 and assemble Gate 4 production promotion readiness."""
    g1 = evaluate_gate_1(out_dir, repo_root=repo_root)
    g2 = evaluate_gate_2(out_dir)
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
