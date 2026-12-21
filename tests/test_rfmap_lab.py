#!/usr/bin/env python3
"""Unit tests for deck/lab/rfmap 3D room occupancy model, CLI, worker, and gates."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.rfmap import (
    LAB_PROC_PATTERNS,
    REASON_LOCK_CONTENDED,
    REASON_NO_OVERLAPPING_BSSIDS,
    REASON_NO_RF_INPUT,
    REASON_OPT_IN_DISABLED,
    REASON_STALE_RF_INPUT,
    REASON_TILT_GUARD,
    REASON_UNCALIBRATED,
    STATE_OCCUPIED,
    STATE_QUIET,
    STATE_STANDBY,
)
from deck.lab.rfmap import adapters as rfmap_adapters
from deck.lab.rfmap import calibrate as rfmap_calibrate
from deck.lab.rfmap import gates as rfmap_gates
from deck.lab.rfmap import worker as rfmap_worker
from deck.lab import wifi_phy_probe as wpp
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


class TestAdaptersPhyWeightingAndTiltGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="rfmap_adapters_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_physical_band_and_width_weighting_helpers(self) -> None:
        self.assertEqual(rfmap_adapters.classify_band(5180), "5 GHz")
        self.assertEqual(rfmap_adapters.classify_band(2437), "2.4 GHz")
        self.assertIsNone(rfmap_adapters.classify_band(900))
        self.assertEqual(rfmap_adapters.parse_channel_width_mhz("80 MHz"), 80)
        self.assertEqual(rfmap_adapters.parse_channel_width_mhz("80+80 MHz"), 160)
        self.assertEqual(rfmap_adapters.parse_channel_width_mhz(40), 40)
        self.assertIsNone(rfmap_adapters.parse_channel_width_mhz("unknown"))

        w_5g_80 = rfmap_adapters.compute_link_weight("5 GHz", "80 MHz")
        w_5g_160 = rfmap_adapters.compute_link_weight("5 GHz", "160 MHz")
        w_24g_20 = rfmap_adapters.compute_link_weight("2.4 GHz", "20 MHz")
        w_unk = rfmap_adapters.compute_link_weight(None, None)
        self.assertAlmostEqual(w_5g_80, 1.35 * 1.20, places=4)
        self.assertAlmostEqual(w_5g_160, 1.35 * 1.25, places=4)
        self.assertAlmostEqual(w_24g_20, 1.00, places=4)
        self.assertAlmostEqual(w_unk, 0.85, places=4)
        self.assertGreater(w_5g_160, w_5g_80)
        self.assertGreater(w_5g_80, w_24g_20)
        self.assertGreater(w_24g_20, w_unk)

    def test_adapters_read_live_and_standby_cleanly_without_creating_db(self) -> None:
        now = 1_750_000_500.0
        missing = str(self.tmpdir / "missing_feed")
        missing_db = str(self.tmpdir / "missing_wifi_phy.db")

        obs, motion_reason = rfmap_adapters.read_wifi_motion_observations(
            events_path=missing, state_path=missing, now=now
        )
        self.assertEqual(obs, [])
        self.assertEqual(motion_reason, "WIFI_MOTION_INPUT_ABSENT")

        phy_empty, phy_status = rfmap_adapters.read_wifi_phy_metadata(
            db_path=missing_db, jsonl_path=missing
        )
        self.assertEqual(phy_empty, {})
        self.assertEqual(phy_status, "STANDBY_PHY_ABSENT")
        self.assertFalse(os.path.exists(missing_db))

        lte_s = rfmap_adapters.read_lte_phy_adapter(lte_dir=missing, state_file=missing, now=now)
        rtl_s = rfmap_adapters.read_rtl_sdr_adapter(rtl_dir=missing, now=now)
        imu_s = rfmap_adapters.read_sensor_orientation_adapter(
            state_file=missing, jsonl_file=missing, now=now
        )
        self.assertEqual(lte_s["status"], STATE_STANDBY)
        self.assertEqual(lte_s["confidence_boost"], 0.0)
        self.assertEqual(rtl_s["status"], STATE_STANDBY)
        self.assertEqual(rtl_s["confidence_boost"], 0.0)
        self.assertEqual(imu_s["status"], STATE_STANDBY)
        self.assertEqual(imu_s["confidence_boost"], 0.0)

        # Populate live wifi_phy_probe SQLite DB (read-only access)
        phy_db = str(self.tmpdir / "wifi_phy.db")
        conn = wpp.init_lab_db(phy_db)
        conn.execute(
            "INSERT INTO bss_phy VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now - 2.0, "10:20:30:40:50:01", "Lab5G", 5180, -55, -92, 37, 1, 100, "80 MHz", None, 1, 0, "[]"),
        )
        conn.commit()
        conn.close()
        phy_live, phy_live_status = rfmap_adapters.read_wifi_phy_metadata(
            db_path=phy_db, jsonl_path=None
        )
        self.assertEqual(phy_live_status, "LIVE")
        self.assertEqual(phy_live["10:20:30:40:50:01"]["band"], "5 GHz")
        self.assertEqual(phy_live["10:20:30:40:50:01"]["width_mhz"], 80)

    def test_scorer_phy_weights_multi_radio_boost_and_tilt_guard(self) -> None:
        now = 1_750_000_000.0
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=True)
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)

        # Live observation matching closet (idx 0)
        live = {
            b: (
                {"rssi_dbm": -66.0, "variance_dbm2": 4.0}
                if b_idx == 0
                else (
                    {"rssi_dbm": -59.5, "variance_dbm2": 0.16}
                    if b_idx == 1
                    else {"rssi_dbm": -58.0, "variance_dbm2": 0.06}
                )
            )
            for b_idx, b in enumerate(bssids)
        }
        phy_meta = {
            b: {
                "freq_mhz": 5180 if idx % 2 == 0 else 2437,
                "band": "5 GHz" if idx % 2 == 0 else "2.4 GHz",
                "channel_width": "80 MHz" if idx % 2 == 0 else "20 MHz",
            }
            for idx, b in enumerate(bssids)
        }

        base_res = scorer.score(live, sample_ts=now, now=now, phy_metadata=phy_meta)
        self.assertEqual(base_res["overall_state"], STATE_OCCUPIED)
        self.assertEqual(base_res["active_room"], "closet")
        base_conf = {r["room_id"]: r["volume_confidence"] for r in base_res["rooms"]}["closet"]

        # Live LTE + RTL + stationary sensor provide bounded confidence boost
        fused_res = scorer.score(
            live,
            sample_ts=now,
            now=now,
            phy_metadata=phy_meta,
            lte_adapter={"adapter": "lte_phy_tap", "status": "LIVE", "perturbed": True, "confidence_boost": 0.12},
            rtl_adapter={"adapter": "rtl_sdr", "status": "LIVE", "perturbed": True, "confidence_boost": 0.09},
            sensor_adapter={
                "adapter": "sensor_probe",
                "status": "LIVE",
                "stationary": True,
                "tilt_delta_deg": 0.5,
                "confidence_boost": 0.08,
            },
        )
        self.assertEqual(fused_res["overall_state"], STATE_OCCUPIED)
        self.assertEqual(fused_res["active_room"], "closet")
        fused_conf = {r["room_id"]: r["volume_confidence"] for r in fused_res["rooms"]}["closet"]
        self.assertGreaterEqual(fused_conf, base_conf)
        self.assertLessEqual(fused_conf, 1.0)

        # Tilt > 8.0 degrees triggers STANDBY (DEVICE_ORIENTATION_SHIFTED) with null probability/confidence
        tilted_res = scorer.score(
            live,
            sample_ts=now,
            now=now,
            phy_metadata=phy_meta,
            sensor_adapter={
                "adapter": "sensor_probe",
                "status": "LIVE",
                "reason": REASON_TILT_GUARD,
                "stationary": False,
                "tilt_delta_deg": 12.5,
                "confidence_boost": -0.25,
            },
        )
        self.assertEqual(tilted_res["overall_state"], STATE_STANDBY)
        self.assertEqual(tilted_res["reason"], REASON_TILT_GUARD)
        self.assertIsNone(tilted_res["active_room"])
        for r in tilted_res["rooms"]:
            self.assertEqual(r["state"], STATE_STANDBY)
            self.assertEqual(r["reason"], REASON_TILT_GUARD)
            self.assertIsNone(r["probability"])
            self.assertIsNone(r["volume_confidence"])

    def test_calibrate_records_optional_baseline_orientation_and_worker_reads_motion_default(self) -> None:
        out_dir = self.tmpdir / "rfmap_motion_out"
        motion_events = self.tmpdir / "wifi_motion_events.jsonl"
        sensor_state = self.tmpdir / "sensor_state.json"
        now = time.time() if "time" in globals() else 1_750_000_000.0

        # Use current wall clock so CLI default window accepts records cleanly
        import time as _time
        now = _time.time()

        # Write sensor_probe orientation state
        write_json_atomic(
            sensor_state,
            {
                "ts": now - 1.0,
                "orientation": {
                    "pitch_deg": 1.5,
                    "roll_deg": -0.8,
                    "heading_deg": 180.0,
                    "gravity_mps2": 9.81,
                },
            },
        )

        # Write quiet wifi_motion_lab bssid_vectors JSONL
        bssids = ["aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"]
        with open(motion_events, "w", encoding="utf-8") as fh:
            for i in range(5):
                fh.write(
                    json.dumps(
                        {
                            "ts_epoch": now - 10.0 + i,
                            "state": "STILL",
                            "bssid_vectors": [
                                {"bssid": bssids[0], "freq_mhz": 5180, "rssi_dbm": -55.0, "short_var": 0.04},
                                {"bssid": bssids[1], "freq_mhz": 2437, "rssi_dbm": -62.0, "short_var": 0.04},
                            ],
                        }
                    )
                    + "\n"
                )

        # Calibrate quiet mode using default wifi_motion_lab source + sensor_probe
        rc_q = rfmap_calibrate.main(
            [
                "--mode",
                "quiet",
                "--out-dir",
                str(out_dir),
                "--motion-events",
                str(motion_events),
                "--motion-state",
                str(self.tmpdir / "no_motion_state.json"),
                "--sensor-state",
                str(sensor_state),
                "--sensor-jsonl",
                str(self.tmpdir / "no_sensor.jsonl"),
                "--json",
            ]
        )
        self.assertEqual(rc_q, 0)

        cal = RoomCalibrationStore(out_dir / "room_calibration.json").load()
        self.assertIsNotNone(cal)
        assert cal is not None
        self.assertEqual(cal["schema_version"], SCHEMA_VERSION)
        self.assertIn("baseline_orientation", cal)
        self.assertAlmostEqual(cal["baseline_orientation"]["pitch_deg"], 1.5, places=2)

        # Calibrate kitchen room using perturbed bssid_vectors
        kitchen_events = self.tmpdir / "kitchen_motion_events.jsonl"
        with open(kitchen_events, "w", encoding="utf-8") as fh:
            for i in range(5):
                fh.write(
                    json.dumps(
                        {
                            "ts_epoch": now - 5.0 + i,
                            "state": "MOTION",
                            "bssid_vectors": [
                                {"bssid": bssids[0], "freq_mhz": 5180, "rssi_dbm": -64.0 + (i % 2) * 2.0, "short_var": 2.5},
                                {"bssid": bssids[1], "freq_mhz": 2437, "rssi_dbm": -62.0, "short_var": 0.04},
                            ],
                        }
                    )
                    + "\n"
                )
        rc_k = rfmap_calibrate.main(
            [
                "--mode",
                "room",
                "--room-id",
                "kitchen",
                "--out-dir",
                str(out_dir),
                "--motion-events",
                str(kitchen_events),
                "--motion-state",
                str(self.tmpdir / "no_motion_state.json"),
                "--json",
            ]
        )
        self.assertEqual(rc_k, 0)

        # Run worker.py --once with DECK_LAB_RFMAP=1 using default wifi_motion_lab source
        env = dict(os.environ)
        env["DECK_LAB_RFMAP"] = "1"
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "deck" / "lab" / "rfmap" / "worker.py"),
                "--out-dir",
                str(out_dir),
                "--motion-events",
                str(kitchen_events),
                "--motion-state",
                str(self.tmpdir / "no_motion_state.json"),
                "--phy-db",
                str(self.tmpdir / "no_phy.db"),
                "--phy-jsonl",
                str(self.tmpdir / "no_phy.jsonl"),
                "--lte-dir",
                str(self.tmpdir / "no_lte"),
                "--lte-state",
                str(self.tmpdir / "no_lte.json"),
                "--rtl-dir",
                str(self.tmpdir / "no_rtl"),
                "--sensor-state",
                str(sensor_state),
                "--sensor-jsonl",
                str(self.tmpdir / "no_sensor.jsonl"),
                "--once",
                "--json",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["overall_state"], STATE_OCCUPIED)
        self.assertEqual(payload["active_room"], "kitchen")
        self.assertEqual(payload["adapters"]["sensor_probe"]["status"], "LIVE")
        self.assertTrue(payload["adapters"]["sensor_probe"]["stationary"])
        self.assertEqual(payload["adapters"]["lte_phy_tap"]["status"], STATE_STANDBY)
        self.assertEqual(payload["adapters"]["rtl_sdr"]["status"], STATE_STANDBY)

    def test_lab_proc_patterns_and_graduation_doc_line_refs(self) -> None:
        for expected in (
            "rfmap/worker.py",
            "rfmap/calibrate.py",
            "rf_room_map.py",
            "wifi_motion_lab.py",
            "wifi_phy_probe.py",
            "lte_phy_tap.py",
            "rtl_sdr/capture.py",
            "sensor_probe/fusion_daemon.py",
        ):
            self.assertIn(expected, LAB_PROC_PATTERNS)

        grad_text = (REPO_ROOT / "deck" / "lab" / "rfmap" / "GRADUATION.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("L3459", grad_text)
        self.assertIn("L3597", grad_text)
        self.assertNotIn("L2915", grad_text)
        self.assertNotIn("L3059", grad_text)


if __name__ == "__main__":
    unittest.main()
