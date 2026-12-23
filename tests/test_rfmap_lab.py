#!/usr/bin/env python3
"""Unit tests for deck/lab/rfmap 3D room occupancy model, CLI, worker, and gates."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.rfmap import (
    REASON_LOCK_CONTENDED,
    REASON_NO_OVERLAPPING_BSSIDS,
    REASON_NO_RF_INPUT,
    REASON_OPT_IN_DISABLED,
    REASON_STALE_RF_INPUT,
    REASON_UNCALIBRATED,
    STATE_OCCUPIED,
    STATE_QUIET,
    STATE_STANDBY,
)
from deck.lab.rfmap import calibrate as rfmap_calibrate
from deck.lab.rfmap import gates as rfmap_gates
from deck.lab.rfmap import live_wpa as rfmap_live_wpa
from deck.lab.rfmap import worker as rfmap_worker
from deck.lab.wifi_motion_lab import (
    DetectorConfig,
    MotionDetector,
    RotatingJsonlWriter,
    WifiMotionLabDaemon,
    WpaSignalClient,
)
from deck.lab.rfmap.floorplan import (
    APAnchor,
    DEFAULT_AMAP_ROOMS,
    FloorplanConfig,
    Point3D,
    ROOM_IDS,
    fresnel_radius_m,
    fresnel_room_intersection_score,
    point_in_polygon_2d,
)
from deck.lab.rfmap.model import (
    RoomCalibrationStore,
    RoomOccupancyScorer,
    SCHEMA_VERSION,
    ScorerConfig,
    build_quiet_baseline,
    build_room_profile,
    extract_bssid_series,
    parse_rf_snapshot,
)
from deck.lab.runtime import LabInstanceLock, load_json_opt, write_json_atomic


def _parse_amap_js_rooms() -> List[Tuple[str, str, List[List[float]]]]:
    """Extract the 8 room polygons directly from deck/amap_es56.js:L81-L92."""
    js_path = REPO_ROOT / "deck" / "amap_es56.js"
    text = js_path.read_text(encoding="utf-8")
    match = re.search(r"rooms:\s*\[(.*?)\],\s*lights:", text, re.DOTALL)
    assert match is not None, "Could not locate rooms array in deck/amap_es56.js"
    block = match.group(1)

    parsed: List[Tuple[str, str, List[List[float]]]] = []
    row_re = re.compile(
        r'\{\s*id:\s*"([^"]+)"\s*,\s*name:\s*"([^"]+)"\s*,\s*p:\s*(\[\[.*?\]\])\s*\}'
    )
    for m in row_re.finditer(block):
        rid, rname, poly_raw = m.group(1), m.group(2), m.group(3)
        # Convert JS scientific notation like 1e3 into valid JSON numbers
        poly_json = re.sub(r"\b(\d+)e(\d+)\b", lambda x: str(int(float(x.group(0)))), poly_raw)
        poly = json.loads(poly_json)
        parsed.append((rid, rname, [[float(p[0]), float(p[1])] for p in poly]))
    return parsed


def _build_synthetic_8room_fixture(
    *,
    with_ap_anchors: bool = True,
) -> Tuple[FloorplanConfig, Dict[str, Any], List[str]]:
    """Build deterministic calibration fixture covering all 8 apartment rooms."""
    base_fp = FloorplanConfig.default(ceiling_z_m=2.7, tablet_anchor=(8.5, 5.5, 0.9))
    bssids = [f"10:20:30:40:50:{i + 1:02x}" for i in range(8)]

    quiet_frames = [
        {"bssids": {b: -58.0 + ((s % 3) - 1) * 0.25 for b in bssids}}
        for s in range(8)
    ]
    quiet = build_quiet_baseline(quiet_frames)

    ap_anchors: Dict[str, APAnchor] = {}
    rooms_cal: Dict[str, Any] = {}
    for idx, room in enumerate(base_fp.rooms):
        c = room.centroid_m
        if with_ap_anchors:
            ap_anchors[bssids[idx]] = APAnchor(
                bssid=bssids[idx],
                position=Point3D(x=c.x, y=c.y, z=2.3),
                freq_mhz=2437.0 if idx % 2 == 0 else 5180.0,
                label=room.room_id,
            )
        room_frames = []
        for s in range(8):
            obs: Dict[str, float] = {}
            for b_idx, b in enumerate(bssids):
                if b_idx == idx:
                    obs[b] = -58.0 - 8.0 + ((s % 2) * 2 - 1) * 2.0
                elif b_idx == (idx + 1) % 8:
                    # Mild secondary multipath coupling
                    obs[b] = -58.0 - 1.5 + ((s % 2) * 2 - 1) * 0.4
                else:
                    obs[b] = -58.0 + ((s % 3) - 1) * 0.25
            room_frames.append({"bssids": obs})
        rooms_cal[room.room_id] = build_room_profile(room.room_id, room_frames, quiet)

    fp = FloorplanConfig.default(
        ceiling_z_m=2.7,
        tablet_anchor=(8.5, 5.5, 0.9),
        ap_anchors=ap_anchors,
    )
    cal = {
        "schema_version": SCHEMA_VERSION,
        "floorplan": fp.to_dict(),
        "quiet_baseline": quiet,
        "rooms": rooms_cal,
    }
    return fp, cal, bssids


class TestFloorplanGeometry(unittest.TestCase):
    def test_exact_8_room_parity_with_amap_es56_js(self) -> None:
        js_rooms = _parse_amap_js_rooms()
        self.assertEqual(len(js_rooms), 8)
        fp = FloorplanConfig.default(ceiling_z_m=2.6)
        self.assertEqual(len(fp.rooms), 8)

        for (js_id, js_name, js_poly), room in zip(js_rooms, fp.rooms):
            self.assertEqual(room.room_id, js_id)
            self.assertEqual(room.name, js_name)
            self.assertEqual([[p[0], p[1]] for p in room.polygon_plan], js_poly)
            self.assertGreater(room.area_m2, 0.0)
            self.assertAlmostEqual(room.volume_m3, room.area_m2 * 2.6, places=4)

    def test_concave_bedroom_polygon_and_3d_containment(self) -> None:
        fp = FloorplanConfig.default(ceiling_z_m=2.8)
        bedroom = fp.get_room("bedroom")
        self.assertIsNotNone(bedroom)
        assert bedroom is not None
        # Inside L-shaped bedroom: lower wing (5.5m, 6.0m) and upper-left wing (3.2m, 3.0m)
        self.assertTrue(bedroom.contains_point(Point3D(5.5, 6.0, 1.2)))
        self.assertTrue(bedroom.contains_point(Point3D(3.2, 3.0, 1.2)))
        # Outside concave notch (hallway area: 5.5m, 3.2m)
        self.assertFalse(bedroom.contains_point(Point3D(5.5, 3.2, 1.2)))
        # Above ceiling height
        self.assertFalse(bedroom.contains_point(Point3D(5.5, 6.0, 3.1)))
        # Area of bedroom: (1.5*2.0) + (4.5*4.0) = 3.0 + 18.0 = 21.0 m^2
        self.assertAlmostEqual(bedroom.area_m2, 21.0, places=4)
        self.assertAlmostEqual(bedroom.volume_m3, 21.0 * 2.8, places=4)
        self.assertTrue(point_in_polygon_2d(3.2, 3.0, bedroom.polygon_m))

    def test_fresnel_ellipsoid_room_intersection(self) -> None:
        fp = FloorplanConfig.default(ceiling_z_m=2.6, tablet_anchor=(8.5, 5.5, 0.9))
        # AP located in kitchen (8.5, 1.25, 2.2) -> link passes through living_room, hallway, kitchen
        ap = APAnchor(
            bssid="aa:bb:cc:dd:ee:01",
            position=Point3D(8.5, 1.25, 2.2),
            freq_mhz=2437.0,
        )
        r_mid = fresnel_radius_m(2.0, 2.0, ap.wavelength_m)
        self.assertGreater(r_mid, 0.3)

        living = fp.get_room("living_room")
        hallway = fp.get_room("hallway")
        kitchen = fp.get_room("kitchen")
        patio = fp.get_room("patio")
        assert living and hallway and kitchen and patio

        self.assertGreater(
            fresnel_room_intersection_score(living, fp.tablet_anchor, ap), 0.2
        )
        self.assertGreater(
            fresnel_room_intersection_score(hallway, fp.tablet_anchor, ap), 0.2
        )
        self.assertGreater(
            fresnel_room_intersection_score(kitchen, fp.tablet_anchor, ap), 0.1
        )
        # Patio is far away on the west side (x in [0, 2.5])
        self.assertEqual(
            fresnel_room_intersection_score(patio, fp.tablet_anchor, ap), 0.0
        )


class TestRoomOccupancyModel(unittest.TestCase):
    def test_all_8_rooms_attributed_with_and_without_fresnel_anchors(self) -> None:
        now = 1_750_000_000.0
        for with_aps in (False, True):
            fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=with_aps)
            scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)

            for idx, room in enumerate(fp.rooms):
                live = {
                    b: (
                        {"rssi_dbm": -66.0, "variance_dbm2": 4.0}
                        if b_idx == idx
                        else (
                            {"rssi_dbm": -59.5, "variance_dbm2": 0.16}
                            if b_idx == (idx + 1) % 8
                            else {"rssi_dbm": -58.0, "variance_dbm2": 0.06}
                        )
                    )
                    for b_idx, b in enumerate(bssids)
                }
                res = scorer.score(live, sample_ts=now, now=now)
                self.assertEqual(len(res["rooms"]), 8)
                self.assertEqual(res["overall_state"], STATE_OCCUPIED)
                self.assertEqual(
                    res["active_room"],
                    room.room_id,
                    f"with_aps={with_aps} expected {room.room_id}, got {res['active_room']}",
                )
                by_id = {r["room_id"]: r for r in res["rooms"]}
                target = by_id[room.room_id]
                self.assertEqual(target["state"], STATE_OCCUPIED)
                self.assertGreater(target["probability"], 0.45)
                self.assertGreater(target["volume_confidence"], 0.5)
                if with_aps:
                    self.assertIsNotNone(target["fresnel_score"])
                else:
                    self.assertIsNone(target["fresnel_score"])

    def test_quiet_scene_reports_quiet_across_all_calibrated_rooms(self) -> None:
        now = 1_750_000_000.0
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=True)
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)

        quiet_live = {
            b: {"rssi_dbm": -58.0, "variance_dbm2": 0.04} for b in bssids
        }
        res = scorer.score(quiet_live, sample_ts=now, now=now)
        self.assertEqual(res["overall_state"], STATE_QUIET)
        self.assertIsNone(res["active_room"])
        for r in res["rooms"]:
            self.assertEqual(r["state"], STATE_QUIET)
            self.assertIsNotNone(r["probability"])
            self.assertIsNotNone(r["volume_confidence"])

    def test_strict_zero_mock_standby_when_uncalibrated_or_stale_or_missing(self) -> None:
        now = 1_750_000_000.0
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=False)

        # 1. Uncalibrated apartment -> STANDBY (UNCALIBRATED)
        uncal_scorer = RoomOccupancyScorer(floorplan=fp, calibration=None)
        res_uncal = uncal_scorer.score(
            {bssids[0]: {"rssi_dbm": -65.0, "variance_dbm2": 3.0}},
            sample_ts=now,
            now=now,
        )
        self.assertEqual(res_uncal["overall_state"], STATE_STANDBY)
        self.assertEqual(res_uncal["reason"], REASON_UNCALIBRATED)
        self.assertEqual(len(res_uncal["rooms"]), 8)
        for r in res_uncal["rooms"]:
            self.assertEqual(r["state"], STATE_STANDBY)
            self.assertEqual(r["reason"], REASON_UNCALIBRATED)
            self.assertIsNone(r["probability"])
            self.assertIsNone(r["volume_confidence"])

        # 2. Partial calibration -> uncalibrated rooms emit STANDBY (UNCALIBRATED)
        partial_cal = dict(cal)
        partial_cal["rooms"] = {"living_room": cal["rooms"]["living_room"]}
        partial_scorer = RoomOccupancyScorer(floorplan=fp, calibration=partial_cal)
        res_partial = partial_scorer.score(
            {b: {"rssi_dbm": -58.0, "variance_dbm2": 0.05} for b in bssids},
            sample_ts=now,
            now=now,
        )
        by_id = {r["room_id"]: r for r in res_partial["rooms"]}
        self.assertEqual(by_id["living_room"]["state"], STATE_QUIET)
        for rid in ROOM_IDS:
            if rid != "living_room":
                self.assertEqual(by_id[rid]["state"], STATE_STANDBY)
                self.assertEqual(by_id[rid]["reason"], REASON_UNCALIBRATED)
                self.assertIsNone(by_id[rid]["probability"])

        # 3. Stale RF input -> STANDBY (STALE_RF_INPUT)
        scorer = RoomOccupancyScorer(
            floorplan=fp,
            calibration=cal,
            config=ScorerConfig(max_stale_sec=15.0),
        )
        res_stale = scorer.score(
            {b: {"rssi_dbm": -66.0, "variance_dbm2": 4.0} for b in bssids},
            sample_ts=now - 60.0,
            now=now,
        )
        self.assertEqual(res_stale["overall_state"], STATE_STANDBY)
        self.assertEqual(res_stale["reason"], REASON_STALE_RF_INPUT)
        for r in res_stale["rooms"]:
            self.assertEqual(r["state"], STATE_STANDBY)
            self.assertEqual(r["reason"], REASON_STALE_RF_INPUT)
            self.assertIsNone(r["probability"])

        # 4. Missing RF input -> STANDBY (NO_RF_INPUT)
        res_none = scorer.score(None, sample_ts=None, now=now)
        self.assertEqual(res_none["overall_state"], STATE_STANDBY)
        self.assertEqual(res_none["reason"], REASON_NO_RF_INPUT)

        # 5. Disjoint BSSIDs -> STANDBY (NO_OVERLAPPING_BSSIDS)
        res_disjoint = scorer.score(
            {"ff:ee:dd:cc:bb:aa": {"rssi_dbm": -62.0, "variance_dbm2": 2.0}},
            sample_ts=now,
            now=now,
        )
        self.assertEqual(res_disjoint["overall_state"], STATE_STANDBY)
        self.assertEqual(res_disjoint["reason"], REASON_NO_OVERLAPPING_BSSIDS)


class TestCalibrateWorkerAndGates(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="rfmap_lab_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_calibrate_cli_and_worker_atomic_output_and_lock_contention(self) -> None:
        out_dir = self.tmpdir / "rfmap_out"
        bssids = ["aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"]

        # Write offline quiet & kitchen calibration inputs
        quiet_file = self.tmpdir / "quiet.json"
        write_json_atomic(
            quiet_file,
            [{"bssids": {bssids[0]: -55.0, bssids[1]: -62.0}} for _ in range(5)],
        )
        kitchen_file = self.tmpdir / "kitchen.json"
        write_json_atomic(
            kitchen_file,
            [
                {"bssids": {bssids[0]: -64.0 + (i % 2) * 2.0, bssids[1]: -62.0}}
                for i in range(5)
            ],
        )

        rc_q = rfmap_calibrate.main(
            [
                "--mode",
                "quiet",
                "--out-dir",
                str(out_dir),
                "--input-file",
                str(quiet_file),
                "--ceiling-z",
                "2.8",
                "--tablet-anchor",
                "8.5,5.5,0.9",
                "--ap-anchor",
                f"{bssids[0]}=8.5,1.25,2.2,2437,kitchen_ap",
                "--json",
            ]
        )
        self.assertEqual(rc_q, 0)

        rc_k = rfmap_calibrate.main(
            [
                "--mode",
                "room",
                "--room-id",
                "kitchen",
                "--out-dir",
                str(out_dir),
                "--input-file",
                str(kitchen_file),
                "--json",
            ]
        )
        self.assertEqual(rc_k, 0)

        cal = RoomCalibrationStore(out_dir / "room_calibration.json").load()
        self.assertIsNotNone(cal)
        assert cal is not None
        self.assertIn("kitchen", cal["rooms"])
        self.assertTrue(cal["rooms"]["kitchen"]["calibrated"])
        self.assertEqual(cal["floorplan"]["meta"]["ceiling_z_m"], 2.8)
        self.assertIn(bssids[0], cal["floorplan"]["ap_anchors"])

        # Run worker with live snapshot indicating kitchen occupancy
        now = 1_750_000_000.0
        worker = rfmap_worker.RfmapInferenceWorker(out_dir=out_dir)
        res = worker.run_once(
            {
                bssids[0]: {"rssi_dbm": -63.0, "variance_dbm2": 2.5},
                bssids[1]: {"rssi_dbm": -62.0, "variance_dbm2": 0.05},
            },
            sample_ts=now,
            now=now,
        )
        self.assertEqual(res["overall_state"], STATE_OCCUPIED)
        self.assertEqual(res["active_room"], "kitchen")
        saved_state = load_json_opt(out_dir / "occupancy_state.json")
        self.assertIsNotNone(saved_state)
        assert saved_state is not None
        self.assertEqual(len(saved_state["rooms"]), 8)

        # Verify lock contention returns STANDBY_LOCK_CONTENDED cleanly
        held = LabInstanceLock(out_dir / "rfmap.lock")
        held.acquire()
        try:
            contended = worker.run_once(
                {bssids[0]: {"rssi_dbm": -63.0, "variance_dbm2": 2.5}},
                sample_ts=now,
                now=now,
            )
            self.assertEqual(contended["overall_state"], STATE_STANDBY)
            self.assertEqual(contended["reason"], REASON_LOCK_CONTENDED)
        finally:
            held.release()

        # Verify worker CLI opt-in guard when no --input-file and DECK_LAB_RFMAP unset
        env = dict(os.environ)
        env.pop("DECK_LAB_RFMAP", None)
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "deck" / "lab" / "rfmap" / "worker.py"),
                "--out-dir",
                str(out_dir),
                "--once",
                "--json",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["overall_state"], STATE_STANDBY)
        self.assertEqual(payload["reason"], REASON_OPT_IN_DISABLED)

    def test_gates_cli_offline_json_and_full_graduation_lifecycle(self) -> None:
        empty_dir = self.tmpdir / "empty_gates"
        empty_dir.mkdir()

        # 1. Offline CLI execution with empty out_dir -> Gate 1 PASS, Gates 2-3 PENDING, Gate 4 BLOCKED
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "deck" / "lab" / "rfmap" / "gates.py"),
                "--out-dir",
                str(empty_dir),
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        # graduation_ready is False so exit code is 1, stdout must be valid Gate 1-4 JSON
        self.assertEqual(proc.returncode, 1)
        report = json.loads(proc.stdout)
        self.assertFalse(report["graduation_ready"])
        self.assertEqual(len(report["gates"]), 4)
        self.assertEqual([g["gate"] for g in report["gates"]], [1, 2, 3, 4])
        self.assertEqual(report["gates"][0]["status"], "PASS")
        self.assertEqual(report["gates"][1]["status"], "PENDING")
        self.assertEqual(report["gates"][2]["status"], "PENDING")
        self.assertEqual(report["gates"][3]["status"], "BLOCKED")

        # 2. Populate valid calibration, occupancy_state, and 20m soak -> Gate 4 READY
        full_dir = self.tmpdir / "ready_gates"
        full_dir.mkdir()
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=True)
        write_json_atomic(full_dir / "room_calibration.json", cal)
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        now = 1_750_000_000.0
        state = scorer.score(
            {b: {"rssi_dbm": -58.0, "variance_dbm2": 0.04} for b in bssids},
            sample_ts=now,
            now=now,
        )
        write_json_atomic(full_dir / "occupancy_state.json", state)
        write_json_atomic(
            full_dir / "latest_soak.json",
            {
                "status": "PASS",
                "duration_nominal_sec": 1200.0,
                "elapsed_sec": 1205.0,
                "peak_total_rss_mb": 195.0,
                "new_oom_events": [],
                "production_restarts": 0,
            },
        )

        ready_report = rfmap_gates.evaluate_all_gates(full_dir)
        self.assertTrue(ready_report["graduation_ready"])
        self.assertEqual(ready_report["gates"][0]["status"], "PASS")
        self.assertEqual(ready_report["gates"][1]["status"], "PASS")
        self.assertEqual(ready_report["gates"][2]["status"], "PASS")
        self.assertEqual(ready_report["gates"][3]["status"], "READY")

        # 3. ZERO-MOCK violation in occupancy_state.json -> Gate 2 FAIL, Gate 4 BLOCKED
        bad_dir = self.tmpdir / "bad_gates"
        bad_dir.mkdir()
        partial_cal = dict(cal)
        partial_cal["rooms"] = {"living_room": cal["rooms"]["living_room"]}
        write_json_atomic(bad_dir / "room_calibration.json", partial_cal)
        bad_state = dict(state)
        bad_state["rooms"] = [dict(r) for r in state["rooms"]]
        # Illegally mark uncalibrated 'closet' as OCCUPIED
        for r in bad_state["rooms"]:
            if r["room_id"] == "closet":
                r["state"] = STATE_OCCUPIED
        write_json_atomic(bad_dir / "occupancy_state.json", bad_state)
        write_json_atomic(
            bad_dir / "latest_soak.json",
            {
                "status": "PASS",
                "duration_nominal_sec": 1200.0,
                "peak_total_rss_mb": 410.0,  # Exceeds 350 MB RSS budget
                "new_oom_events": [],
            },
        )
        fail_report = rfmap_gates.evaluate_all_gates(bad_dir)
        self.assertFalse(fail_report["graduation_ready"])
        self.assertEqual(fail_report["gates"][1]["status"], "FAIL")
        self.assertIn("ZERO-MOCK", fail_report["gates"][1]["reason"])
        self.assertEqual(fail_report["gates"][2]["status"], "FAIL")
        self.assertEqual(fail_report["gates"][3]["status"], "BLOCKED")

    def test_gate_1_parses_amap_es56_js_and_rejects_geometry_drift(self) -> None:
        out_dir = self.tmpdir / "g1_out"
        out_dir.mkdir()

        # 1. Unmodified repo deck/amap_es56.js passes (including 1e3 scientific notation)
        g1_pass = rfmap_gates.evaluate_gate_1(out_dir, repo_root=REPO_ROOT)
        self.assertEqual(g1_pass["status"], "PASS")
        self.assertEqual(g1_pass["rooms_verified"], 8)

        orig_js = (REPO_ROOT / "deck" / "amap_es56.js").read_text(encoding="utf-8")

        # 2. Missing room in temporary repo_root fails Gate 1
        repo_missing = self.tmpdir / "repo_missing_room"
        (repo_missing / "deck").mkdir(parents=True)
        mutated_missing = re.sub(
            r'\s*\{\s*id:\s*"patio".*?\}\s*\n',
            "\n",
            orig_js,
            count=1,
        )
        (repo_missing / "deck" / "amap_es56.js").write_text(mutated_missing, encoding="utf-8")
        g1_missing = rfmap_gates.evaluate_gate_1(out_dir, repo_root=repo_missing)
        self.assertEqual(g1_missing["status"], "FAIL")
        self.assertIn("room count mismatch", g1_missing["reason"])

        # 3. Altered polygon vertex in temporary repo_root fails Gate 1
        repo_vertex = self.tmpdir / "repo_bad_vertex"
        (repo_vertex / "deck").mkdir(parents=True)
        mutated_vertex = orig_js.replace("[1e3, 0], [1e3, 250]", "[1050, 0], [1e3, 250]", 1)
        self.assertNotEqual(mutated_vertex, orig_js)
        (repo_vertex / "deck" / "amap_es56.js").write_text(mutated_vertex, encoding="utf-8")
        g1_vertex = rfmap_gates.evaluate_gate_1(out_dir, repo_root=repo_vertex)
        self.assertEqual(g1_vertex["status"], "FAIL")
        self.assertIn("kitchen", g1_vertex["reason"])
        self.assertIn("vertex", g1_vertex["reason"])

        # 4. Missing deck/amap_es56.js file fails Gate 1
        repo_empty = self.tmpdir / "repo_no_amap"
        repo_empty.mkdir()
        g1_no_file = rfmap_gates.evaluate_gate_1(out_dir, repo_root=repo_empty)
        self.assertEqual(g1_no_file["status"], "FAIL")
        self.assertIn("amap_es56.js", g1_no_file["reason"])

    def test_gate_2_rejects_standby_stale_duplicate_and_unscored_states(self) -> None:
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=True)
        now = 1_750_000_000.0
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        live_quiet = scorer.score(
            {b: {"rssi_dbm": -58.0, "variance_dbm2": 0.04} for b in bssids},
            sample_ts=now - 2.0,
            now=now,
        )

        def _eval_case(name: str, cal_obj: Dict[str, Any], state_obj: Dict[str, Any]) -> Dict[str, Any]:
            d = self.tmpdir / f"g2_{name}"
            d.mkdir()
            write_json_atomic(d / "room_calibration.json", cal_obj)
            write_json_atomic(d / "occupancy_state.json", state_obj)
            return rfmap_gates.evaluate_gate_2(d)

        # 1. Valid partially calibrated live state -> PASS
        partial_cal = dict(cal)
        partial_cal["rooms"] = {"living_room": cal["rooms"]["living_room"]}
        partial_scorer = RoomOccupancyScorer(floorplan=fp, calibration=partial_cal)
        partial_live = partial_scorer.score(
            {b: {"rssi_dbm": -58.0, "variance_dbm2": 0.04} for b in bssids},
            sample_ts=now - 1.0,
            now=now,
        )
        res_partial = _eval_case("partial_pass", partial_cal, partial_live)
        self.assertEqual(res_partial["status"], "PASS", res_partial)
        self.assertEqual(res_partial["calibrated_rooms"], 1)

        # 2. STANDBY / NO_RF_INPUT -> FAIL
        standby_state = scorer.score(None, sample_ts=None, now=now)
        res_standby = _eval_case("standby_no_rf", cal, standby_state)
        self.assertEqual(res_standby["status"], "FAIL")
        self.assertIn("STANDBY", res_standby["reason"])
        self.assertIn("NO_RF_INPUT", res_standby["reason"])

        # 3. Wrong schema_version -> FAIL
        bad_ver = dict(live_quiet, schema_version=99)
        res_ver = _eval_case("bad_schema", cal, bad_ver)
        self.assertEqual(res_ver["status"], "FAIL")
        self.assertIn("schema_version", res_ver["reason"])

        # 4. sample_ts == None -> FAIL
        null_ts = dict(live_quiet, sample_ts=None)
        res_null_ts = _eval_case("null_sample_ts", cal, null_ts)
        self.assertEqual(res_null_ts["status"], "FAIL")
        self.assertIn("sample_ts", res_null_ts["reason"])

        # 5. Stale sample_ts (> 30.0s) -> FAIL
        stale_ts = dict(live_quiet, sample_ts=now - 31.0, ts=now)
        res_stale = _eval_case("stale_sample_ts", cal, stale_ts)
        self.assertEqual(res_stale["status"], "FAIL")
        self.assertIn("stale", res_stale["reason"])

        # 6. Future sample_ts (sample_ts > ts) -> FAIL
        future_ts = dict(live_quiet, sample_ts=now + 5.0, ts=now)
        res_future = _eval_case("future_sample_ts", cal, future_ts)
        self.assertEqual(res_future["status"], "FAIL")
        self.assertIn("future", res_future["reason"])

        # 7. Duplicate room_id (replacing 'patio' with a second 'closet') -> FAIL
        dup_rooms = [dict(r) for r in live_quiet["rooms"]]
        dup_rooms[-1]["room_id"] = "closet"
        dup_state = dict(live_quiet, rooms=dup_rooms)
        res_dup = _eval_case("duplicate_room", cal, dup_state)
        self.assertEqual(res_dup["status"], "FAIL")
        self.assertIn("duplicate room_id", res_dup["reason"])
        self.assertIn("missing room_id", res_dup["reason"])

        # 8. Calibrated room stuck in STANDBY -> FAIL
        cal_standby_rooms = [dict(r) for r in live_quiet["rooms"]]
        cal_standby_rooms[0]["state"] = STATE_STANDBY
        cal_standby_state = dict(live_quiet, rooms=cal_standby_rooms)
        res_cal_standby = _eval_case("cal_room_standby", cal, cal_standby_state)
        self.assertEqual(res_cal_standby["status"], "FAIL")
        self.assertIn("calibrated room", res_cal_standby["reason"])

        # 9. Calibrated room with null probability -> FAIL
        null_prob_rooms = [dict(r) for r in live_quiet["rooms"]]
        null_prob_rooms[0]["probability"] = None
        null_prob_state = dict(live_quiet, rooms=null_prob_rooms)
        res_null_prob = _eval_case("cal_null_prob", cal, null_prob_state)
        self.assertEqual(res_null_prob["status"], "FAIL")
        self.assertIn("non-numeric probability", res_null_prob["reason"])

        # 10. Uncalibrated room with non-null probability -> FAIL
        uncal_prob_rooms = [dict(r) for r in partial_live["rooms"]]
        for r in uncal_prob_rooms:
            if r["room_id"] == "closet":
                r["probability"] = 0.25
        uncal_prob_state = dict(partial_live, rooms=uncal_prob_rooms)
        res_uncal_prob = _eval_case("uncal_nonnull_prob", partial_cal, uncal_prob_state)
        self.assertEqual(res_uncal_prob["status"], "FAIL")
        self.assertIn("ZERO-MOCK", res_uncal_prob["reason"])

    def test_gate_3_enforces_elapsed_duration_positive_rss_and_zero_restarts(self) -> None:
        def _eval_soak(name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
            d = self.tmpdir / f"g3_{name}"
            d.mkdir()
            write_json_atomic(d / "latest_soak.json", payload)
            return rfmap_gates.evaluate_gate_3(d)

        # 1. 1.0s elapsed with 1200.0s nominal -> FAIL
        res_short = _eval_soak(
            "short_elapsed",
            {
                "status": "PASS",
                "duration_nominal_sec": 1200.0,
                "elapsed_sec": 1.0,
                "peak_total_rss_mb": 190.0,
                "new_oom_events": [],
                "production_restarts": 0,
            },
        )
        self.assertEqual(res_short["status"], "FAIL")
        self.assertIn("1.0s", res_short["reason"])

        # 2. peak_total_rss_mb == 0.0 -> FAIL
        res_zero_rss = _eval_soak(
            "zero_rss",
            {
                "status": "PASS",
                "elapsed_sec": 1205.0,
                "peak_total_rss_mb": 0.0,
                "new_oom_events": [],
                "production_restarts": 0,
            },
        )
        self.assertEqual(res_zero_rss["status"], "FAIL")
        self.assertIn("> 0.0 MB", res_zero_rss["reason"])

        # 3. Missing restart telemetry -> FAIL
        res_no_restarts = _eval_soak(
            "missing_restarts",
            {
                "status": "PASS",
                "elapsed_sec": 1205.0,
                "peak_total_rss_mb": 190.0,
                "new_oom_events": [],
            },
        )
        self.assertEqual(res_no_restarts["status"], "FAIL")
        self.assertIn("restart telemetry is missing", res_no_restarts["reason"])

        # 4. Non-zero production restarts -> FAIL
        res_restarts = _eval_soak(
            "nonzero_restarts",
            {
                "status": "PASS",
                "elapsed_sec": 1205.0,
                "peak_total_rss_mb": 190.0,
                "new_oom_events": [],
                "production_restarts": 5,
            },
        )
        self.assertEqual(res_restarts["status"], "FAIL")
        self.assertIn("production restarts 5 > allowed 0", res_restarts["reason"])

        # 5. Restarted process list with non-empty entry -> FAIL
        res_restarted_list = _eval_soak(
            "restarted_list",
            {
                "status": "PASS",
                "elapsed_sec": 1205.0,
                "peak_total_rss_mb": 190.0,
                "new_oom_events": [],
                "restarted_processes": ["deck_server.py"],
            },
        )
        self.assertEqual(res_restarted_list["status"], "FAIL")
        self.assertIn("production restarts 1 > allowed 0", res_restarted_list["reason"])

        # 6. Per-process dict missing lte_watch.py -> FAIL
        res_partial_dict = _eval_soak(
            "partial_dict",
            {
                "status": "PASS",
                "elapsed_sec": 1205.0,
                "peak_total_rss_mb": 190.0,
                "new_oom_events": [],
                "production_restarts": {
                    "deck_server.py": 0,
                    "rf_collector.py": 0,
                },
            },
        )
        self.assertEqual(res_partial_dict["status"], "FAIL")
        self.assertIn("lte_watch.py", res_partial_dict["reason"])

        # 7. Valid soak with 0 restarts (integer, empty list, and full per-process dict) -> PASS
        for label, restart_field in (
            ("pass_int", {"production_restarts": 0}),
            ("pass_list", {"restarted_processes": []}),
            (
                "pass_dict",
                {
                    "production_restarts": {
                        "deck_server.py": 0,
                        "rf_collector.py": 0,
                        "lte_watch.py": 0,
                    }
                },
            ),
        ):
            res_ok = _eval_soak(
                label,
                {
                    "status": "PASS",
                    "elapsed_sec": 1200.0,
                    "peak_total_rss_mb": 185.5,
                    "new_oom_events": [],
                    **restart_field,
                },
            )
            self.assertEqual(res_ok["status"], "PASS", f"{label}: {res_ok}")
            self.assertEqual(res_ok["production_restarts"], 0)


class _StubWpaSignalClient:
    """Deterministic injectable stub matching WpaSignalClient's public interface."""

    def __init__(
        self,
        *,
        scan_results: Optional[List[Tuple[Optional[List[Dict[str, Any]]], Optional[str]]]] = None,
        trigger_responses: Optional[List[Tuple[bool, Optional[str]]]] = None,
        raise_on_query: Optional[Exception] = None,
    ) -> None:
        self._scan_results = list(scan_results or [])
        self._trigger_responses = list(trigger_responses or [])
        self._raise_on_query = raise_on_query
        self.trigger_calls = 0
        self.query_calls = 0
        self.close_calls = 0
        self.call_order: List[str] = []

    def trigger_scan(self) -> Tuple[bool, Optional[str]]:
        self.trigger_calls += 1
        self.call_order.append("trigger_scan")
        if self._trigger_responses:
            idx = min(self.trigger_calls - 1, len(self._trigger_responses) - 1)
            return self._trigger_responses[idx]
        return True, None

    def query_scan_results(self) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
        self.query_calls += 1
        self.call_order.append("query_scan_results")
        if self._raise_on_query is not None:
            raise self._raise_on_query
        if not self._scan_results:
            return [], None
        idx = min(self.query_calls - 1, len(self._scan_results) - 1)
        return self._scan_results[idx]

    def close(self) -> None:
        self.close_calls += 1
        self.call_order.append("close")


class TestLiveWpaSamplerAndWorkerLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="rfmap_live_wpa_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_import_resolution_uses_wpa_signal_client_without_import_error(self) -> None:
        nonexistent_sock = str(self.tmpdir / "absent_wlan0")
        with rfmap_worker._make_live_wpa_sampler(sock_path=nonexistent_sock) as sampler:
            self.assertIsInstance(sampler, rfmap_live_wpa.LiveWpaSampler)
            self.assertIsInstance(sampler.client, WpaSignalClient)
            obs, ts = sampler()
            self.assertIsNone(obs)
            self.assertIsNone(ts)
            self.assertEqual(sampler.last_error, "WPA_SOCKET_MOUNT_MISSING")
        self.assertTrue(sampler.closed)

        # collect_live_wpa_frames resolves WpaSignalClient cleanly when socket is absent
        frames = rfmap_calibrate.collect_live_wpa_frames(
            samples=2,
            interval_s=0.0,
            sock_path=nonexistent_sock,
        )
        self.assertEqual(frames, [])

    def test_trigger_scan_rate_limiting_and_fatal_error_standby(self) -> None:
        mono = [100.0]
        wall = [1_750_000_000.0]
        stub = _StubWpaSignalClient(
            scan_results=[
                ([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -60.0}], None),
                ([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -56.0}], None),
                ([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -64.0}], None),
            ]
        )

        with rfmap_live_wpa.LiveWpaSampler(
            client=stub,
            min_scan_interval_s=2.0,
            monotonic_fn=lambda: mono[0],
            time_fn=lambda: wall[0],
        ) as sampler:
            # First sample triggers SCAN before SCAN_RESULTS; single sample -> variance 0.0
            obs1, ts1 = sampler()
            self.assertIsNotNone(obs1)
            assert obs1 is not None
            self.assertEqual(ts1, wall[0])
            self.assertEqual(stub.trigger_calls, 1)
            self.assertEqual(stub.query_calls, 1)
            self.assertEqual(stub.call_order[:2], ["trigger_scan", "query_scan_results"])
            self.assertAlmostEqual(obs1["aa:bb:cc:dd:ee:01"]["rssi_dbm"], -60.0, places=4)
            self.assertEqual(obs1["aa:bb:cc:dd:ee:01"]["variance_dbm2"], 0.0)

            # Second sample within min_scan_interval_s skips trigger_scan()
            mono[0] += 0.5
            wall[0] += 0.5
            obs2, _ = sampler()
            self.assertIsNotNone(obs2)
            assert obs2 is not None
            self.assertEqual(stub.trigger_calls, 1)
            self.assertEqual(stub.query_calls, 2)
            self.assertAlmostEqual(obs2["aa:bb:cc:dd:ee:01"]["rssi_dbm"], -58.0, places=4)
            self.assertAlmostEqual(obs2["aa:bb:cc:dd:ee:01"]["variance_dbm2"], 4.0, places=4)

            # Third sample after min_scan_interval_s triggers SCAN again
            mono[0] += 2.0
            wall[0] += 2.0
            obs3, _ = sampler()
            self.assertIsNotNone(obs3)
            assert obs3 is not None
            self.assertEqual(stub.trigger_calls, 2)
            self.assertEqual(stub.query_calls, 3)
            self.assertAlmostEqual(obs3["aa:bb:cc:dd:ee:01"]["rssi_dbm"], -60.0, places=4)
            self.assertAlmostEqual(
                obs3["aa:bb:cc:dd:ee:01"]["variance_dbm2"], 32.0 / 3.0, places=4
            )
        self.assertEqual(stub.close_calls, 1)

        # Fatal WPA errors map to missing RF input -> STANDBY (NO_RF_INPUT)
        fp, cal, _bssids = _build_synthetic_8room_fixture(with_ap_anchors=False)
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        for fatal_err in ("WPA_SOCKET_MOUNT_MISSING", "WPA_CTRL_UNRESPONSIVE"):
            err_stub = _StubWpaSignalClient(
                trigger_responses=[(False, fatal_err)],
                scan_results=[([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -55.0}], None)],
            )
            with rfmap_live_wpa.LiveWpaSampler(client=err_stub) as err_sampler:
                obs, sample_ts = err_sampler()
                self.assertIsNone(obs)
                self.assertIsNone(sample_ts)
                self.assertEqual(err_sampler.last_error, fatal_err)
                self.assertEqual(err_stub.query_calls, 0)
                scored = scorer.score(obs, sample_ts=sample_ts, now=wall[0])
                self.assertEqual(scored["overall_state"], STATE_STANDBY)
                self.assertEqual(scored["reason"], REASON_NO_RF_INPUT)
            self.assertEqual(err_stub.close_calls, 1)

    def test_sliding_window_bounds_samples_age_and_tracked_bssids(self) -> None:
        mono = [10.0]
        wall = [1_750_000_000.0]
        stub = _StubWpaSignalClient(
            scan_results=[
                ([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -50.0},
                  {"bssid": "aa:bb:cc:dd:ee:02", "rssi_dbm": -70.0}], None),
                ([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -54.0},
                  {"bssid": "aa:bb:cc:dd:ee:03", "rssi_dbm": -72.0}], None),
                ([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -58.0}], None),
                ([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -62.0}], None),
            ]
        )
        with rfmap_live_wpa.LiveWpaSampler(
            client=stub,
            min_scan_interval_s=0.0,
            window_max_samples=3,
            window_max_age_s=10.0,
            max_tracked_bssids=2,
            monotonic_fn=lambda: mono[0],
            time_fn=lambda: wall[0],
        ) as sampler:
            sampler()
            mono[0] += 1.0
            sampler()
            # max_tracked_bssids=2 evicts oldest BSSID (ee:02) when ee:03 arrives
            self.assertLessEqual(len(sampler._windows), 2)
            self.assertNotIn("aa:bb:cc:dd:ee:02", sampler._windows)

            mono[0] += 1.0
            sampler()
            mono[0] += 1.0
            obs4, _ = sampler()
            assert obs4 is not None
            # deque(maxlen=3) retains only [-54, -58, -62] -> mean -58, var 32/3
            self.assertEqual(len(sampler._windows["aa:bb:cc:dd:ee:01"]), 3)
            self.assertAlmostEqual(obs4["aa:bb:cc:dd:ee:01"]["rssi_dbm"], -58.0, places=4)
            self.assertAlmostEqual(
                obs4["aa:bb:cc:dd:ee:01"]["variance_dbm2"], 32.0 / 3.0, places=4
            )

            # Advance past window_max_age_s -> old samples evicted, single new sample has var 0.0
            mono[0] += 20.0
            obs_aged, _ = sampler()
            assert obs_aged is not None
            self.assertEqual(len(sampler._windows["aa:bb:cc:dd:ee:01"]), 1)
            self.assertEqual(obs_aged["aa:bb:cc:dd:ee:01"]["variance_dbm2"], 0.0)

    def test_calibrate_live_wpa_frames_triggers_scan_and_closes_socket(self) -> None:
        stub = _StubWpaSignalClient(
            scan_results=[
                ([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -58.0},
                  {"bssid": "aa:bb:cc:dd:ee:02", "rssi_dbm": -62.0}], None),
                ([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -62.0},
                  {"bssid": "aa:bb:cc:dd:ee:02", "rssi_dbm": -62.0}], None),
                ([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -60.0},
                  {"bssid": "aa:bb:cc:dd:ee:02", "rssi_dbm": -62.0}], None),
            ]
        )
        frames = rfmap_calibrate.collect_live_wpa_frames(
            samples=3,
            interval_s=0.0,
            min_scan_interval_s=0.0,
            wpa_client=stub,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(len(frames), 3)
        self.assertEqual(stub.trigger_calls, 3)
        self.assertEqual(stub.query_calls, 3)
        self.assertEqual(stub.close_calls, 1)

        cal_path = self.tmpdir / "room_calibration.json"
        res = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=cal_path,
            frames=frames,
        )
        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["bssids_recorded"], 2)
        saved = RoomCalibrationStore(cal_path).load()
        assert saved is not None
        self.assertAlmostEqual(
            saved["quiet_baseline"]["aa:bb:cc:dd:ee:01"]["variance_dbm2"],
            8.0 / 3.0,
            places=4,
        )

        # Ensure socket closes even if query_scan_results raises
        err_stub = _StubWpaSignalClient(raise_on_query=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            rfmap_calibrate.collect_live_wpa_frames(
                samples=2,
                interval_s=0.0,
                wpa_client=err_stub,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(err_stub.close_calls, 1)

    def _write_variance_driven_calibration(self, out_dir: Path) -> Tuple[str, str]:
        """Create a calibration where living_room has same mean RSSI as quiet but high variance."""
        b_live = "aa:bb:cc:dd:ee:01"
        b_quiet = "aa:bb:cc:dd:ee:02"
        cal_path = out_dir / "room_calibration.json"

        quiet_frames = [
            {"ambient_bssids": [
                {"bssid": b_live, "rssi_dbm": -60.0 + ((i % 3) - 1) * 0.2},
                {"bssid": b_quiet, "rssi_dbm": -62.0},
            ]}
            for i in range(6)
        ]
        # Walk-through oscillates around the exact same mean (-60.0) with high variance (16.0)
        walk_frames = [
            {"ambient_bssids": [
                {"bssid": b_live, "rssi_dbm": -64.0 if i % 2 == 0 else -56.0},
                {"bssid": b_quiet, "rssi_dbm": -62.0},
            ]}
            for i in range(6)
        ]
        res_q = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=cal_path,
            frames=quiet_frames,
        )
        self.assertEqual(res_q["status"], "OK")
        res_r = rfmap_calibrate.run_calibration(
            mode="room",
            room_id="living_room",
            calibration_path=cal_path,
            frames=walk_frames,
        )
        self.assertEqual(res_r["status"], "OK")
        return b_live, b_quiet

    def test_worker_once_burst_classifies_variance_driven_occupancy_and_closes_socket(
        self,
    ) -> None:
        out_dir = self.tmpdir / "worker_once"
        out_dir.mkdir()
        b_live, b_quiet = self._write_variance_driven_calibration(out_dir)

        stub = _StubWpaSignalClient(
            scan_results=[
                ([{"bssid": b_live, "rssi_dbm": -64.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
                ([{"bssid": b_live, "rssi_dbm": -56.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
                ([{"bssid": b_live, "rssi_dbm": -60.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
            ]
        )

        def _fake_factory(**kwargs: Any) -> rfmap_live_wpa.LiveWpaSampler:
            return rfmap_live_wpa.LiveWpaSampler(
                client=stub,
                min_scan_interval_s=kwargs.get("min_scan_interval_s", 2.0),
                window_max_samples=kwargs.get("window_max_samples", 10),
                window_max_age_s=kwargs.get("window_max_age_s", 30.0),
                sleep_fn=lambda _s: None,
            )

        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
             mock.patch.object(rfmap_worker, "_make_live_wpa_sampler", side_effect=_fake_factory), \
             contextlib.redirect_stdout(buf):
            rc = rfmap_worker.main(
                [
                    "--out-dir",
                    str(out_dir),
                    "--once",
                    "--once-samples",
                    "3",
                    "--once-interval-s",
                    "0.0",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["overall_state"], STATE_OCCUPIED)
        self.assertEqual(payload["active_room"], "living_room")
        self.assertGreater(payload["perturbation_energy"], 1.0)
        self.assertEqual(stub.trigger_calls, 1)
        self.assertEqual(stub.query_calls, 3)
        self.assertEqual(stub.close_calls, 1)

    def test_worker_daemon_closes_socket_on_keyboard_interrupt_lock_contention_and_error(
        self,
    ) -> None:
        out_dir = self.tmpdir / "worker_daemon"
        out_dir.mkdir()
        b_live, b_quiet = self._write_variance_driven_calibration(out_dir)

        # 1. Daemon KeyboardInterrupt after 2 ticks -> computes live variance, classifies OCCUPIED, closes socket
        stub_kb = _StubWpaSignalClient(
            scan_results=[
                ([{"bssid": b_live, "rssi_dbm": -64.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
                ([{"bssid": b_live, "rssi_dbm": -56.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
            ]
        )
        sleep_count = [0]

        def _sleep_then_interrupt(_sec: float) -> None:
            sleep_count[0] += 1
            if sleep_count[0] >= 2:
                raise KeyboardInterrupt()

        with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
             mock.patch.object(
                 rfmap_worker,
                 "_make_live_wpa_sampler",
                 return_value=rfmap_live_wpa.LiveWpaSampler(client=stub_kb, min_scan_interval_s=0.0),
             ), \
             mock.patch.object(rfmap_worker.time, "sleep", side_effect=_sleep_then_interrupt):
            rc = rfmap_worker.main(["--out-dir", str(out_dir), "--interval-s", "0.2"])
        self.assertEqual(rc, 0)
        self.assertEqual(stub_kb.close_calls, 1)
        state = load_json_opt(out_dir / "occupancy_state.json")
        assert state is not None
        self.assertEqual(state["overall_state"], STATE_OCCUPIED)
        self.assertEqual(state["active_room"], "living_room")

        # 2. Daemon lock contention -> STANDBY_LOCK_CONTENDED and socket closed
        stub_lock = _StubWpaSignalClient()
        held = LabInstanceLock(out_dir / "rfmap.lock")
        held.acquire()
        try:
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
                 mock.patch.object(
                     rfmap_worker,
                     "_make_live_wpa_sampler",
                     return_value=rfmap_live_wpa.LiveWpaSampler(client=stub_lock),
                 ), \
                 contextlib.redirect_stdout(buf):
                rc_lock = rfmap_worker.main(["--out-dir", str(out_dir), "--json"])
            self.assertEqual(rc_lock, 0)
            payload_lock = json.loads(buf.getvalue())
            self.assertEqual(payload_lock["overall_state"], STATE_STANDBY)
            self.assertEqual(payload_lock["reason"], REASON_LOCK_CONTENDED)
            self.assertEqual(stub_lock.close_calls, 1)
        finally:
            held.release()

        # 3. Unexpected exception inside daemon loop -> socket still closed
        stub_err = _StubWpaSignalClient(raise_on_query=RuntimeError("unexpected wpa failure"))
        with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
             mock.patch.object(
                 rfmap_worker,
                 "_make_live_wpa_sampler",
                 return_value=rfmap_live_wpa.LiveWpaSampler(client=stub_err),
             ):
            with self.assertRaises(RuntimeError):
                rfmap_worker.main(["--out-dir", str(out_dir)])
        self.assertEqual(stub_err.close_calls, 1)


class _StubUnassociatedSampler:
    """Minimal stub sampler returning unassociated SCAN_RESULTS readings for WifiMotionLabDaemon."""

    def __init__(self, scans: List[List[Dict[str, Any]]]) -> None:
        self._scans = list(scans)
        self._idx = 0

    def sample(self) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        scan = self._scans[min(self._idx, len(self._scans) - 1)]
        self._idx += 1
        return {
            "source": "scan_results",
            "sensing_mode": "unassociated_scan",
            "ambient_bssids": list(scan),
        }, None


class TestUnifiedSnapshotParsingAndCustomFloorplan(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="rfmap_unify_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_motion_lab_unassociated_state_and_jsonl_parsing_and_calibration(self) -> None:
        mono = [100.0]
        wall = [1_750_000_000.0]
        bssids = [
            "aa:bb:cc:dd:ee:01",
            "aa:bb:cc:dd:ee:02",
            "aa:bb:cc:dd:ee:03",
        ]
        scans = [
            [
                {"bssid": bssids[0], "freq_mhz": 2437, "rssi_dbm": -54.0 + i * 0.2},
                {"bssid": bssids[1], "freq_mhz": 5180, "rssi_dbm": -61.0 - i * 0.1},
                {"bssid": bssids[2], "freq_mhz": 2412, "rssi_dbm": -68.0 + (i % 2) * 0.3},
            ]
            for i in range(5)
        ]

        state_path = self.tmpdir / "wifi_motion_state.json"
        events_path = self.tmpdir / "wifi_motion_events.jsonl"
        daemon = WifiMotionLabDaemon(
            sampler=_StubUnassociatedSampler(scans),  # type: ignore[arg-type]
            detector=MotionDetector(
                DetectorConfig(ambient_warmup_samples=3, ambient_short_window_s=10.0)
            ),
            state_path=str(state_path),
            events_writer=RotatingJsonlWriter(str(events_path)),
            log_samples=True,
            state_heartbeat_s=0.0,
            monotonic_fn=lambda: mono[0],
            wall_time_fn=lambda: wall[0],
            sleep_fn=lambda _s: None,
        )

        docs: List[Dict[str, Any]] = []
        for _ in range(5):
            docs.append(daemon.step())
            mono[0] += 1.0
            wall[0] += 1.0

        # Warmup frame (index 0) has short_var=None -> maps to variance_dbm2=0.0 when rssi_dbm is valid
        warmup_obs, warmup_ts = rfmap_worker.parse_live_snapshot(docs[0])
        self.assertIsNotNone(warmup_obs)
        assert warmup_obs is not None
        self.assertEqual(set(warmup_obs.keys()), set(bssids))
        self.assertEqual(warmup_ts, docs[0]["ts_epoch"])
        for b in bssids:
            self.assertEqual(warmup_obs[b]["variance_dbm2"], 0.0)

        # Post-warmup wifi_motion_state.json -> all 3 BSSIDs with numeric short_var and ts_epoch
        saved_state = load_json_opt(state_path)
        self.assertIsNotNone(saved_state)
        assert saved_state is not None
        live_obs, live_ts = rfmap_worker.parse_live_snapshot(saved_state)
        self.assertIsNotNone(live_obs)
        assert live_obs is not None
        self.assertEqual(set(live_obs.keys()), set(bssids))
        self.assertEqual(live_ts, saved_state["ts_epoch"])
        for vec in saved_state["bssid_vectors"]:
            b = vec["bssid"]
            self.assertAlmostEqual(live_obs[b]["rssi_dbm"], vec["rssi_dbm"], places=4)
            self.assertAlmostEqual(live_obs[b]["variance_dbm2"], vec["short_var"], places=4)

        # JSONL events from wifi_motion_events.jsonl feed extract_bssid_series & run_calibration
        jsonl_frames = rfmap_calibrate.load_frames_from_file(events_path)
        self.assertGreaterEqual(len(jsonl_frames), 4)
        series = extract_bssid_series(jsonl_frames)
        self.assertEqual(set(series.keys()), set(bssids))
        for b in bssids:
            self.assertGreaterEqual(len(series[b]), 4)

        cal_path = self.tmpdir / "room_calibration.json"
        res_q = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=cal_path,
            frames=jsonl_frames,
            min_samples=3,
        )
        self.assertEqual(res_q["status"], "OK")
        self.assertEqual(res_q["bssids_recorded"], 3)

        # Room calibration + live worker scoring from wifi_motion_state.json
        room_frames = [
            {
                "ts": "2026-04-12T10:00:00Z",
                "ts_epoch": wall[0] + idx,
                "bssid": None,
                "bssid_vectors": [
                    {"bssid": bssids[0], "rssi_dbm": -64.0 + (idx % 2) * 2.0, "short_var": 3.5},
                    {"bssid": bssids[1], "rssi_dbm": -61.0, "short_var": 0.05},
                    {"bssid": bssids[2], "rssi_dbm": -68.0, "short_var": 0.05},
                ],
            }
            for idx in range(4)
        ]
        res_r = rfmap_calibrate.run_calibration(
            mode="room",
            room_id="living_room",
            calibration_path=cal_path,
            frames=room_frames,
            min_samples=3,
        )
        self.assertEqual(res_r["status"], "OK")
        self.assertEqual(res_r["bssids_matched"], 3)

        # Worker scores live motion state (not STANDBY/NO_RF_INPUT)
        worker = rfmap_worker.RfmapInferenceWorker(
            out_dir=self.tmpdir,
            calibration_path=cal_path,
        )
        scored = worker.run_once(live_obs, sample_ts=live_ts, now=live_ts)
        self.assertEqual(scored["overall_state"], STATE_QUIET)
        self.assertEqual(scored["reason"], "OK")

        # Worker CLI --input-file on a live motion lab state JSON with perturbed bssid_vectors
        perturbed_state = self.tmpdir / "perturbed_motion_state.json"
        write_json_atomic(
            perturbed_state,
            {
                "ts": "2026-04-12T10:01:00Z",
                "ts_epoch": live_ts,
                "bssid": None,
                "bssid_vectors": [
                    {"bssid": bssids[0], "rssi_dbm": -63.0, "short_var": 3.2},
                    {"bssid": bssids[1], "rssi_dbm": -61.0, "short_var": 0.04},
                    {"bssid": bssids[2], "rssi_dbm": -68.0, "short_var": 0.04},
                ],
            },
        )
        obs_p, ts_p = rfmap_worker.parse_live_snapshot(load_json_opt(perturbed_state))
        scored_p = worker.run_once(obs_p, sample_ts=ts_p, now=ts_p)
        self.assertEqual(scored_p["overall_state"], STATE_OCCUPIED)
        self.assertEqual(scored_p["active_room"], "living_room")

    def test_parse_rf_snapshot_timestamps_single_bssid_and_zero_mock_guardrails(self) -> None:
        # 1. Timestamp precedence: sample_ts > ts_epoch > numeric ts > ISO-8601 ts
        obs, ts = parse_rf_snapshot(
            {
                "sample_ts": 1000.5,
                "ts_epoch": 2000.5,
                "ts": "2026-04-12T10:00:00Z",
                "bssid": "aa:bb:cc:dd:ee:01",
                "rssi_dbm": -55.0,
                "variance": 1.2,
            }
        )
        self.assertEqual(ts, 1000.5)
        self.assertEqual(obs, {"aa:bb:cc:dd:ee:01": {"rssi_dbm": -55.0, "variance_dbm2": 1.2}})

        # 2. ISO-8601 ts fallback when sample_ts and ts_epoch are absent (Z and +0000)
        obs_z, ts_z = parse_rf_snapshot(
            {
                "ts": "2026-04-12T10:00:00Z",
                "bssid_vectors": [],
                "bssid": "AA:BB:CC:DD:EE:02",
                "rssi": -60.0,
                "short_var": None,
            }
        )
        self.assertIsNotNone(ts_z)
        self.assertAlmostEqual(ts_z, 1775988000.0, places=3)  # type: ignore[arg-type]
        self.assertEqual(obs_z, {"aa:bb:cc:dd:ee:02": {"rssi_dbm": -60.0, "variance_dbm2": 0.0}})

        _, ts_off = parse_rf_snapshot(
            {"ts": "2026-04-12T10:00:00+0000", "bssids": {"aa:bb:cc:dd:ee:02": -60.0}}
        )
        self.assertAlmostEqual(ts_off, 1775988000.0, places=3)  # type: ignore[arg-type]

        # 3. Strict ZERO-MOCK: missing RSSI with short_var=None is dropped, never fabricated
        obs_empty, ts_empty = parse_rf_snapshot(
            {
                "ts_epoch": 1750000000.0,
                "bssid_vectors": [
                    {"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": None, "short_var": None},
                    {"bssid": "aa:bb:cc:dd:ee:02", "rssi_dbm": 5.0, "short_var": None},
                ],
            }
        )
        self.assertIsNone(obs_empty)
        self.assertEqual(ts_empty, 1750000000.0)

        # 4. Empty/malformed payloads return (None, None) -> STANDBY / NO_RF_INPUT
        self.assertEqual(parse_rf_snapshot(None), (None, None))
        self.assertEqual(parse_rf_snapshot({}), (None, None))
        self.assertEqual(parse_rf_snapshot({"ts": "not-a-date", "bssid_vectors": "bad"}), (None, None))

        # 5. Stale ts_epoch -> STANDBY / STALE_RF_INPUT
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=False)
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        obs_stale, ts_stale = rfmap_worker.parse_live_snapshot(
            {
                "ts_epoch": 1_750_000_000.0,
                "bssid_vectors": [
                    {"bssid": bssids[0], "rssi_dbm": -66.0, "short_var": 4.0},
                ],
            }
        )
        res_stale = scorer.score(obs_stale, sample_ts=ts_stale, now=1_750_000_100.0)
        self.assertEqual(res_stale["overall_state"], STATE_STANDBY)
        self.assertEqual(res_stale["reason"], REASON_STALE_RF_INPUT)

    def _make_custom_2room_floorplan(self) -> FloorplanConfig:
        """Create a custom 2-room floorplan where living_room is 5m x 4m = 20 m^2."""
        # At ceiling_z_m = 3.1m, living_room volume = 20.0 * 3.1 = 62.00 m^3.
        # Tablet at (2.0, 2.0, 1.0) and AP at (4.0, 2.0, 2.0) lie wholly inside
        # living_room [0..5, 0..4, 0..3.1], yielding Fresnel score = 1.0.
        raw = {
            "meta": {
                "name": "Custom Loft",
                "planRev": 20261201,
                "grid": 50,
                "units_per_meter": 100.0,
                "ceiling_z_m": 2.6,
            },
            "tablet_anchor": {"x": 2.0, "y": 2.0, "z": 1.0},
            "rooms": [
                {
                    "id": "living_room",
                    "name": "Main Living Loft",
                    "p": [[0, 0], [500, 0], [500, 400], [0, 400]],
                },
                {
                    "id": "studio_nook",
                    "name": "Studio Nook",
                    "p": [[500, 0], [800, 0], [800, 400], [500, 400]],
                },
            ],
            "ap_anchors": {
                "aa:bb:cc:dd:ee:01": {
                    "x": 4.0,
                    "y": 2.0,
                    "z": 2.0,
                    "freq_mhz": 2437.0,
                    "label": "loft_ap",
                }
            },
        }
        return FloorplanConfig.from_dict(raw)

    def test_floorplan_with_overrides_is_immutable_and_recomputes_z_max(self) -> None:
        orig = self._make_custom_2room_floorplan()
        orig_living = orig.get_room("living_room")
        assert orig_living is not None
        self.assertAlmostEqual(orig_living.volume_m3, 52.0, places=4)

        new_ap = APAnchor(
            bssid="aa:bb:cc:dd:ee:02",
            position=Point3D(6.5, 2.0, 2.0),
            freq_mhz=5180.0,
            label="nook_ap",
        )
        updated = orig.with_overrides(
            ceiling_z_m=3.1,
            tablet_anchor=(2.0, 2.0, 1.0),
            ap_anchors={new_ap.bssid: new_ap},
        )

        # Original is untouched (immutable)
        self.assertEqual(orig.ceiling_z_m, 2.6)
        self.assertNotIn(new_ap.bssid, orig.ap_anchors)
        self.assertAlmostEqual(orig_living.z_max_m, 2.6, places=4)

        # Updated preserves metadata, rooms, and recomputes z_max_m and volume_m3
        self.assertEqual(updated.name, "Custom Loft")
        self.assertEqual(updated.plan_rev, 20261201)
        self.assertEqual(updated.grid, 50)
        self.assertEqual(updated.units_per_meter, 100.0)
        self.assertEqual(updated.room_ids, ("living_room", "studio_nook"))
        self.assertIn("aa:bb:cc:dd:ee:01", updated.ap_anchors)
        self.assertIn("aa:bb:cc:dd:ee:02", updated.ap_anchors)

        upd_living = updated.get_room("living_room")
        assert upd_living is not None
        self.assertAlmostEqual(upd_living.z_max_m, 3.1, places=4)
        self.assertAlmostEqual(upd_living.volume_m3, 62.0, places=4)
        self.assertEqual(
            updated.compute_fresnel_matrix()["living_room"]["aa:bb:cc:dd:ee:01"],
            1.0,
        )

    def test_calibration_preserves_custom_2room_floorplan_and_supports_custom_room_id(self) -> None:
        custom_fp = self._make_custom_2room_floorplan()
        fp_file = self.tmpdir / "custom_floorplan.json"
        write_json_atomic(fp_file, custom_fp.to_dict())

        bssids = ["aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"]
        quiet_file = self.tmpdir / "quiet.json"
        write_json_atomic(
            quiet_file,
            [
                {
                    "ts_epoch": 1_750_000_000.0 + i,
                    "bssid_vectors": [
                        {"bssid": bssids[0], "rssi_dbm": -55.0 + (i % 2) * 0.2, "short_var": 0.05},
                        {"bssid": bssids[1], "rssi_dbm": -62.0 + (i % 2) * 0.2, "short_var": 0.05},
                    ],
                }
                for i in range(5)
            ],
        )
        nook_file = self.tmpdir / "studio_nook.json"
        write_json_atomic(
            nook_file,
            [
                {
                    "ts_epoch": 1_750_000_010.0 + i,
                    "bssid_vectors": [
                        {"bssid": bssids[0], "rssi_dbm": -55.0, "short_var": 0.05},
                        {"bssid": bssids[1], "rssi_dbm": -71.0 + (i % 2) * 2.0, "short_var": 3.0},
                    ],
                }
                for i in range(5)
            ],
        )

        out_dir = self.tmpdir / "custom_cal_out"
        # 1. Initialize quiet calibration via CLI with --floorplan-file and --ceiling-z 3.1
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_q = rfmap_calibrate.main(
                [
                    "--mode",
                    "quiet",
                    "--out-dir",
                    str(out_dir),
                    "--input-file",
                    str(quiet_file),
                    "--floorplan-file",
                    str(fp_file),
                    "--ceiling-z",
                    "3.1",
                    "--json",
                ]
            )
        self.assertEqual(rc_q, 0)

        # 2. Calibrate custom room_id ('studio_nook') via CLI without --floorplan-file
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc_r = rfmap_calibrate.main(
                [
                    "--mode",
                    "room",
                    "--room-id",
                    "studio_nook",
                    "--out-dir",
                    str(out_dir),
                    "--input-file",
                    str(nook_file),
                    "--json",
                ]
            )
        self.assertEqual(rc_r, 0)

        # Verify saved room_calibration.json preserves custom metadata, polygons, volume, Fresnel
        cal_path = out_dir / "room_calibration.json"
        saved = RoomCalibrationStore(cal_path).load()
        self.assertIsNotNone(saved)
        assert saved is not None

        meta = saved["floorplan"]["meta"]
        self.assertEqual(meta["name"], "Custom Loft")
        self.assertEqual(meta["planRev"], 20261201)
        self.assertEqual(meta["grid"], 50)
        self.assertEqual(meta["ceiling_z_m"], 3.1)

        loaded_fp = FloorplanConfig.from_dict(saved["floorplan"])
        self.assertEqual(loaded_fp.room_ids, ("living_room", "studio_nook"))
        living = loaded_fp.get_room("living_room")
        assert living is not None
        self.assertEqual(
            [[p[0], p[1]] for p in living.polygon_plan],
            [[0.0, 0.0], [500.0, 0.0], [500.0, 400.0], [0.0, 400.0]],
        )
        self.assertAlmostEqual(living.volume_m3, 62.00, places=2)
        self.assertEqual(
            loaded_fp.compute_fresnel_matrix()["living_room"][bssids[0]],
            1.0,
        )
        self.assertIn("studio_nook", saved["rooms"])
        self.assertTrue(saved["rooms"]["studio_nook"]["calibrated"])

        # 3. Unknown room_id raises ValueError in both run_calibration and CLI
        with self.assertRaises(ValueError):
            rfmap_calibrate.run_calibration(
                mode="room",
                room_id="nonexistent_room",
                calibration_path=cal_path,
                frames=rfmap_calibrate.load_frames_from_file(nook_file),
            )
        with self.assertRaises(ValueError):
            rfmap_calibrate.main(
                [
                    "--mode",
                    "room",
                    "--room-id",
                    "nonexistent_room",
                    "--out-dir",
                    str(out_dir),
                    "--input-file",
                    str(nook_file),
                ]
            )


if __name__ == "__main__":
    unittest.main()
