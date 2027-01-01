#!/usr/bin/env python3
"""Unit tests for deck/lab/rfmap 3D room occupancy model, CLI, worker, and gates."""

from __future__ import annotations

import contextlib
import errno
import io
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.rfmap import (
    LAB_PROC_PATTERNS,
    REASON_DEVICE_ORIENTATION_SHIFTED,
    REASON_LOCK_CONTENDED,
    REASON_NO_OVERLAPPING_BSSIDS,
    REASON_NO_RF_INPUT,
    REASON_OK,
    REASON_OPT_IN_DISABLED,
    REASON_STALE_RF_INPUT,
    REASON_UNCALIBRATED,
    STATE_OCCUPIED,
    STATE_QUIET,
    STATE_STANDBY,
)
from deck.lab import gates as lab_gates
from deck.lab.rfmap import calibrate as rfmap_calibrate
from deck.lab.rfmap import gates as rfmap_gates
from deck.lab.rfmap import live_wpa as rfmap_live_wpa
from deck.lab.rfmap import soak as rfmap_soak
from deck.lab.rfmap import worker as rfmap_worker
from deck.lab.wifi_motion_lab import WpaSignalClient
from deck.lab.rfmap.floorplan import (
    APAnchor,
    DEFAULT_AMAP_ROOMS,
    DEFAULT_CEILING_Z_M,
    DEFAULT_TABLET_ANCHOR_M,
    FloorplanConfig,
    Point3D,
    ROOM_IDS,
    fresnel_radius_m,
    fresnel_room_intersection_score,
    point_in_polygon_2d,
)
from deck.lab.rfmap.model import (
    DEFAULT_MIN_CALIBRATION_SAMPLES,
    GEOMETRY_TOL_M,
    RoomCalibrationStore,
    RoomOccupancyScorer,
    SCHEMA_VERSION,
    ScorerConfig,
    _room_log_likelihood,
    _weighted_cosine_similarity,
    build_quiet_baseline,
    build_room_profile,
    compute_bssid_perturbation,
    is_room_calibrated,
    is_valid_variance,
    parse_finite_timestamp,
    resolve_calibration_floorplan,
    validate_occupancy_state,
)
from deck.lab.runtime import (
    EVENT_LOG_DEGRADED,
    EVENT_LOG_IO_ERROR_PREFIX,
    EVENT_LOG_OK,
    EVENT_LOG_UNSAFE_SYMLINK,
    LabInstanceLock,
    LockResult,
    STANDBY_LOCK_IO_ERROR_PREFIX,
    STANDBY_LOCK_UNSAFE_SYMLINK,
    load_json_opt,
    write_json_atomic,
)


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
        rooms_cal[room.room_id] = build_room_profile(
            room.room_id,
            room_frames,
            quiet,
            tablet_anchor=base_fp.tablet_anchor.to_dict(),
            ceiling_z_m=base_fp.ceiling_z_m,
        )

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

    def test_variance_validation_rejects_malformed_values_in_scorer_and_parser(self) -> None:
        now = 1_750_000_000.0
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=False)
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)

        # 1. is_valid_variance accepts finite non-negative numbers and rejects malformed values
        for good_val in (0, 0.0, 0.25, 4.5, "0", "1.25"):
            self.assertTrue(is_valid_variance(good_val), f"expected valid: {good_val!r}")

        bad_values = (
            None,
            "N/A",
            True,
            False,
            float("nan"),
            float("inf"),
            float("-inf"),
            -5.0,
            -0.001,
        )
        for bad_val in bad_values:
            self.assertFalse(is_valid_variance(bad_val), f"expected invalid: {bad_val!r}")

        # 2. Direct compute_bssid_perturbation calls reject malformed variance without crashing
        for bad_val in ("N/A", True, False, float("nan"), float("inf"), float("-inf"), -5.0):
            pert = compute_bssid_perturbation(
                live_rssi_dbm=None,
                live_variance_dbm2=bad_val,  # type: ignore[arg-type]
                quiet_mean_dbm=-58.0,
                quiet_variance_dbm2=0.0,
                quiet_std_dbm=0.5,
            )
            self.assertEqual(pert, 0.0, f"expected 0.0 for bad variance {bad_val!r}, got {pert}")

        # 3. RoomOccupancyScorer.score skips malformed variance observations -> STANDBY (no crash / no false QUIET)
        for bad_val in ("N/A", True, False, float("nan"), float("inf"), float("-inf"), -5.0):
            # Variance-only malformed observation
            res_var_only = scorer.score(
                {bssids[0]: {"variance_dbm2": bad_val}},
                sample_ts=now,
                now=now,
            )
            self.assertEqual(res_var_only["overall_state"], STATE_STANDBY, f"bad_val={bad_val!r}")
            self.assertEqual(res_var_only["reason"], REASON_NO_OVERLAPPING_BSSIDS)
            self.assertIsNone(res_var_only["perturbation_energy"])

            # Valid RSSI paired with malformed variance is also skipped in direct scorer calls
            res_mixed = scorer.score(
                {bssids[0]: {"rssi_dbm": -58.0, "variance_dbm2": bad_val}},
                sample_ts=now,
                now=now,
            )
            self.assertEqual(res_mixed["overall_state"], STATE_STANDBY, f"bad_val={bad_val!r}")
            self.assertEqual(res_mixed["reason"], REASON_NO_OVERLAPPING_BSSIDS)
            self.assertIsNone(res_mixed["perturbation_energy"])

        # 4. parse_live_snapshot rejects malformed variance in both bssids and ambient_bssids branches
        for bad_val in ("N/A", True, False, float("nan"), float("inf"), float("-inf"), -5.0):
            obs_map, ts_map = rfmap_worker.parse_live_snapshot(
                {"ts": now, "bssids": {bssids[0]: {"variance_dbm2": bad_val}}}
            )
            self.assertIsNone(obs_map, f"bssids bad_val={bad_val!r} should produce None")
            self.assertEqual(ts_map, now)

            res_from_map = scorer.score(obs_map, sample_ts=ts_map, now=now)
            self.assertEqual(res_from_map["overall_state"], STATE_STANDBY)
            self.assertEqual(res_from_map["reason"], REASON_NO_RF_INPUT)
            self.assertIsNone(res_from_map["perturbation_energy"])

            obs_amb, ts_amb = rfmap_worker.parse_live_snapshot(
                {
                    "ts": now,
                    "ambient_bssids": [{"bssid": bssids[0], "variance_dbm2": bad_val}],
                }
            )
            self.assertIsNone(obs_amb, f"ambient_bssids bad_val={bad_val!r} should produce None")
            self.assertEqual(ts_amb, now)

            # When paired with valid rssi_dbm, parse_live_snapshot drops only the invalid variance field
            obs_partial_map, _ = rfmap_worker.parse_live_snapshot(
                {
                    "ts": now,
                    "bssids": {bssids[0]: {"rssi_dbm": -58.0, "variance_dbm2": bad_val}},
                }
            )
            self.assertEqual(obs_partial_map, {bssids[0]: {"rssi_dbm": -58.0}})

            obs_partial_amb, _ = rfmap_worker.parse_live_snapshot(
                {
                    "ts": now,
                    "ambient_bssids": [
                        {"bssid": bssids[0], "rssi_dbm": -58.0, "variance_dbm2": bad_val}
                    ],
                }
            )
            self.assertEqual(obs_partial_amb, {bssids[0]: {"rssi_dbm": -58.0}})

        # 5. Valid numeric variance (including 0.0) is preserved by parse_live_snapshot
        obs_valid, ts_valid = rfmap_worker.parse_live_snapshot(
            {
                "ts": now,
                "bssids": {
                    bssids[0]: {"rssi_dbm": -58.0, "variance_dbm2": 0.0},
                    bssids[1]: {"rssi_dbm": -58.0, "variance_dbm2": 1.5},
                },
            }
        )
        self.assertEqual(ts_valid, now)
        self.assertEqual(
            obs_valid,
            {
                bssids[0]: {"rssi_dbm": -58.0, "variance_dbm2": 0.0},
                bssids[1]: {"rssi_dbm": -58.0, "variance_dbm2": 1.5},
            },
        )

    def test_partial_bssid_overlap_does_not_invert_room_attribution(self) -> None:
        now = 1_750_000_000.0
        fp = FloorplanConfig.default(ceiling_z_m=2.7, tablet_anchor=(8.5, 5.5, 0.9))

        # Case A: 1-BSSID quiet overlap (bedroom overlaps only on quiet AP2 while AP1 is perturbed)
        ap1, ap2, ap3 = (
            "aa:bb:cc:dd:ee:01",
            "aa:bb:cc:dd:ee:02",
            "aa:bb:cc:dd:ee:03",
        )
        quiet_a = build_quiet_baseline(
            [
                {"bssids": {b: -58.0 + ((s % 3) - 1) * 0.2 for b in (ap1, ap2, ap3)}}
                for s in range(8)
            ]
        )
        living_prof_a = build_room_profile(
            "living_room",
            [
                {
                    "bssids": {
                        ap1: -66.0 + ((s % 2) * 2 - 1) * 1.5,
                        ap2: -58.0 + ((s % 3) - 1) * 0.2,
                    }
                }
                for s in range(8)
            ],
            quiet_a,
            tablet_anchor=fp.tablet_anchor.to_dict(),
            ceiling_z_m=fp.ceiling_z_m,
        )
        bedroom_prof_a = build_room_profile(
            "bedroom",
            [
                {
                    "bssids": {
                        ap2: -58.0 + ((s % 3) - 1) * 0.2,
                        ap3: -66.0 + ((s % 2) * 2 - 1) * 1.5,
                    }
                }
                for s in range(8)
            ],
            quiet_a,
            tablet_anchor=fp.tablet_anchor.to_dict(),
            ceiling_z_m=fp.ceiling_z_m,
        )
        kitchen_prof_a = build_room_profile(
            "kitchen",
            [
                {"bssids": {ap3: -65.0 + ((s % 2) * 2 - 1) * 1.0}}
                for s in range(8)
            ],
            quiet_a,
            tablet_anchor=fp.tablet_anchor.to_dict(),
            ceiling_z_m=fp.ceiling_z_m,
        )
        cal_a = {
            "schema_version": SCHEMA_VERSION,
            "floorplan": fp.to_dict(),
            "quiet_baseline": quiet_a,
            "rooms": {
                "living_room": living_prof_a,
                "bedroom": bedroom_prof_a,
                "kitchen": kitchen_prof_a,
            },
        }
        scorer_a = RoomOccupancyScorer(floorplan=fp, calibration=cal_a)
        res_a = scorer_a.score(
            {
                ap1: {"rssi_dbm": -65.5, "variance_dbm2": 3.0},
                ap2: {"rssi_dbm": -58.0, "variance_dbm2": 0.04},
            },
            sample_ts=now,
            now=now,
        )
        self.assertEqual(res_a["overall_state"], STATE_OCCUPIED)
        self.assertEqual(res_a["active_room"], "living_room")
        by_id_a = {r["room_id"]: r for r in res_a["rooms"]}
        self.assertEqual(by_id_a["living_room"]["state"], STATE_OCCUPIED)
        self.assertGreater(by_id_a["living_room"]["probability"], 0.8)
        self.assertGreater(by_id_a["living_room"]["cosine_similarity"], 0.9)
        self.assertEqual(by_id_a["living_room"]["matched_bssids"], 2)
        self.assertEqual(by_id_a["bedroom"]["state"], STATE_QUIET)
        self.assertLess(by_id_a["bedroom"]["probability"], 0.1)
        self.assertLess(by_id_a["bedroom"]["cosine_similarity"], 0.2)
        self.assertEqual(by_id_a["bedroom"]["matched_bssids"], 1)
        # Room with zero live BSSID overlap stays STANDBY (NO_OVERLAPPING_BSSIDS)
        self.assertEqual(by_id_a["kitchen"]["state"], STATE_STANDBY)
        self.assertEqual(by_id_a["kitchen"]["reason"], REASON_NO_OVERLAPPING_BSSIDS)
        self.assertEqual(by_id_a["kitchen"]["matched_bssids"], 0)
        self.assertIsNone(by_id_a["kitchen"]["probability"])

        # Case B: 2-BSSID quiet overlap (bedroom overlaps on quiet AP2+AP3 while AP1 is perturbed)
        ap4 = "aa:bb:cc:dd:ee:04"
        quiet_b = build_quiet_baseline(
            [
                {"bssids": {b: -58.0 + ((s % 3) - 1) * 0.2 for b in (ap1, ap2, ap3, ap4)}}
                for s in range(8)
            ]
        )
        living_prof_b = build_room_profile(
            "living_room",
            [
                {
                    "bssids": {
                        ap1: -66.0 + ((s % 2) * 2 - 1) * 1.5,
                        ap2: -58.0 + ((s % 3) - 1) * 0.2,
                        ap3: -58.0 + ((s % 3) - 1) * 0.2,
                    }
                }
                for s in range(8)
            ],
            quiet_b,
            tablet_anchor=fp.tablet_anchor.to_dict(),
            ceiling_z_m=fp.ceiling_z_m,
        )
        bedroom_prof_b = build_room_profile(
            "bedroom",
            [
                {
                    "bssids": {
                        ap2: -58.0 + ((s % 3) - 1) * 0.2,
                        ap3: -58.0 + ((s % 3) - 1) * 0.2,
                        ap4: -66.0 + ((s % 2) * 2 - 1) * 1.5,
                    }
                }
                for s in range(8)
            ],
            quiet_b,
            tablet_anchor=fp.tablet_anchor.to_dict(),
            ceiling_z_m=fp.ceiling_z_m,
        )
        cal_b = {
            "schema_version": SCHEMA_VERSION,
            "floorplan": fp.to_dict(),
            "quiet_baseline": quiet_b,
            "rooms": {
                "living_room": living_prof_b,
                "bedroom": bedroom_prof_b,
            },
        }
        scorer_b = RoomOccupancyScorer(floorplan=fp, calibration=cal_b)
        res_b = scorer_b.score(
            {
                ap1: {"rssi_dbm": -65.5, "variance_dbm2": 3.0},
                ap2: {"rssi_dbm": -58.0, "variance_dbm2": 0.04},
                ap3: {"rssi_dbm": -58.0, "variance_dbm2": 0.04},
            },
            sample_ts=now,
            now=now,
        )
        self.assertEqual(res_b["overall_state"], STATE_OCCUPIED)
        self.assertEqual(res_b["active_room"], "living_room")
        by_id_b = {r["room_id"]: r for r in res_b["rooms"]}
        self.assertEqual(by_id_b["living_room"]["state"], STATE_OCCUPIED)
        self.assertGreater(by_id_b["living_room"]["probability"], 0.8)
        self.assertEqual(by_id_b["living_room"]["matched_bssids"], 3)
        self.assertEqual(by_id_b["bedroom"]["state"], STATE_QUIET)
        self.assertLess(by_id_b["bedroom"]["probability"], 0.1)
        self.assertLess(by_id_b["bedroom"]["cosine_similarity"], 0.2)
        self.assertEqual(by_id_b["bedroom"]["matched_bssids"], 2)

    def test_true_1_bssid_scan_uses_1d_cosine_magnitude_guard(self) -> None:
        ap1 = "aa:bb:cc:dd:ee:01"
        ap2 = "aa:bb:cc:dd:ee:02"

        # Direct 1D cosine guard checks
        self.assertAlmostEqual(
            _weighted_cosine_similarity({ap1: 8.0}, {ap1: 8.0}, [ap1], {ap1: 1.0}),
            1.0,
            places=6,
        )
        self.assertAlmostEqual(
            _weighted_cosine_similarity({ap1: 8.0}, {ap1: 0.2}, [ap1], {ap1: 1.0}),
            0.025,
            places=6,
        )
        self.assertEqual(
            _weighted_cosine_similarity({ap1: 8.0}, {ap1: 0.0}, [ap1], {ap1: 1.0}),
            0.0,
        )
        self.assertEqual(
            _weighted_cosine_similarity({ap1: 1e-9}, {ap1: 1e-9}, [ap1], {ap1: 1.0}),
            0.0,
        )
        self.assertEqual(
            _weighted_cosine_similarity({ap1: 8.0}, {ap1: 8.0}, [], {ap1: 1.0}),
            0.0,
        )

        # Direct _room_log_likelihood check: uncalibrated live BSSID incurs penalty
        ll_uncal = _room_log_likelihood(
            {ap1: 4.0, ap2: 0.1},
            {ap2: 0.1},
            [ap1, ap2],
            {ap2: 1.0},
            sigma=0.5,
        )
        self.assertAlmostEqual(ll_uncal, -0.5 * (4.0 * 4.0) / (0.5 * 0.5), places=6)

        # End-to-end true 1-BSSID live scan
        now = 1_750_000_000.0
        fp = FloorplanConfig.default(ceiling_z_m=2.7, tablet_anchor=(8.5, 5.5, 0.9))
        quiet = build_quiet_baseline(
            [{"bssids": {ap1: -58.0 + ((s % 3) - 1) * 0.2}} for s in range(8)]
        )
        living_prof = build_room_profile(
            "living_room",
            [{"bssids": {ap1: -66.0 + ((s % 2) * 2 - 1) * 1.5}} for s in range(8)],
            quiet,
            tablet_anchor=fp.tablet_anchor.to_dict(),
            ceiling_z_m=fp.ceiling_z_m,
        )
        bedroom_prof = build_room_profile(
            "bedroom",
            [{"bssids": {ap1: -58.1 + ((s % 3) - 1) * 0.2}} for s in range(8)],
            quiet,
            tablet_anchor=fp.tablet_anchor.to_dict(),
            ceiling_z_m=fp.ceiling_z_m,
        )
        cal = {
            "schema_version": SCHEMA_VERSION,
            "floorplan": fp.to_dict(),
            "quiet_baseline": quiet,
            "rooms": {
                "living_room": living_prof,
                "bedroom": bedroom_prof,
            },
        }
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        res = scorer.score(
            {ap1: {"rssi_dbm": -65.5, "variance_dbm2": 3.0}},
            sample_ts=now,
            now=now,
        )
        self.assertEqual(res["overall_state"], STATE_OCCUPIED)
        self.assertEqual(res["active_room"], "living_room")
        by_id = {r["room_id"]: r for r in res["rooms"]}
        self.assertEqual(by_id["living_room"]["state"], STATE_OCCUPIED)
        self.assertGreater(by_id["living_room"]["cosine_similarity"], 0.8)
        self.assertEqual(by_id["bedroom"]["state"], STATE_QUIET)
        self.assertLess(by_id["bedroom"]["cosine_similarity"], 0.2)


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

        ready_report = rfmap_gates.evaluate_all_gates(full_dir, now=now)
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
        fail_report = rfmap_gates.evaluate_all_gates(bad_dir, now=now)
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
            return rfmap_gates.evaluate_gate_2(d, now=now)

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

    def test_is_room_calibrated_helper_and_gate2_scorer_parity(self) -> None:
        quiet = {
            "aa:bb:cc:dd:ee:01": {
                "mean_rssi_dbm": -60.0,
                "variance_dbm2": 0.04,
                "std_dbm": 0.2,
                "sample_count": 5,
            }
        }
        fp = FloorplanConfig.default()
        valid_prof = {
            "room_id": "kitchen",
            "calibrated": True,
            "sample_count": DEFAULT_MIN_CALIBRATION_SAMPLES,
            "tablet_anchor": fp.tablet_anchor.to_dict(),
            "ceiling_z_m": fp.ceiling_z_m,
            "bssid_profiles": {
                "aa:bb:cc:dd:ee:01": {"perturbation_score": 3.0, "sample_count": 3}
            },
        }
        self.assertTrue(is_room_calibrated(valid_prof, quiet))
        self.assertFalse(is_room_calibrated(dict(valid_prof, calibrated=False), quiet))
        self.assertFalse(
            is_room_calibrated(
                dict(valid_prof, sample_count=DEFAULT_MIN_CALIBRATION_SAMPLES - 1),
                quiet,
            )
        )
        self.assertFalse(is_room_calibrated(dict(valid_prof, sample_count=True), quiet))
        self.assertFalse(is_room_calibrated(dict(valid_prof, bssid_profiles={}), quiet))
        self.assertFalse(is_room_calibrated(valid_prof, {}))
        # Orphaned BSSID not present in quiet_baseline
        orphaned_prof = dict(
            valid_prof,
            bssid_profiles={
                "ff:ee:dd:cc:bb:aa": {"perturbation_score": 2.5, "sample_count": 5}
            },
        )
        self.assertFalse(is_room_calibrated(orphaned_prof, quiet))

        # Verify scorer and Gate 2 agree when one room is valid and another is orphaned / low-sample
        out_dir = self.tmpdir / "g2_eligibility_parity"
        out_dir.mkdir()
        cal = {
            "schema_version": SCHEMA_VERSION,
            "floorplan": fp.to_dict(),
            "quiet_baseline": quiet,
            "rooms": {
                "kitchen": valid_prof,
                "bedroom": orphaned_prof,
                "closet": dict(valid_prof, room_id="closet", sample_count=2),
            },
        }
        write_json_atomic(out_dir / "room_calibration.json", cal)
        now = 1_750_000_000.0
        worker = rfmap_worker.RfmapInferenceWorker(out_dir=out_dir)
        state = worker.run_once(
            {"aa:bb:cc:dd:ee:01": {"rssi_dbm": -60.0, "variance_dbm2": 0.04}},
            sample_ts=now,
            now=now,
        )
        by_id = {r["room_id"]: r for r in state["rooms"]}
        self.assertEqual(by_id["kitchen"]["state"], STATE_QUIET)
        self.assertEqual(by_id["bedroom"]["state"], STATE_STANDBY)
        self.assertEqual(by_id["bedroom"]["reason"], REASON_UNCALIBRATED)
        self.assertEqual(by_id["closet"]["state"], STATE_STANDBY)
        self.assertEqual(by_id["closet"]["reason"], REASON_UNCALIBRATED)

        g2 = rfmap_gates.evaluate_gate_2(out_dir, now=now)
        self.assertEqual(g2["status"], "PASS", g2)
        self.assertEqual(g2["calibrated_rooms"], 1)

        # Omitted optional fields (variance_dbm2, std_dbm, perturbation_score) keep defaults
        minimal_quiet = {"aa:bb:cc:dd:ee:01": {"mean_rssi_dbm": -60.0}}
        minimal_prof = dict(
            valid_prof,
            bssid_profiles={"aa:bb:cc:dd:ee:01": {"sample_count": 3}},
        )
        self.assertTrue(is_room_calibrated(minimal_prof, minimal_quiet))

        # Non-Mapping quiet_baseline entries must fail validation
        for bad_q_entry in (None, [], "bad", 42):
            self.assertFalse(
                is_room_calibrated(valid_prof, {"aa:bb:cc:dd:ee:01": bad_q_entry})
            )

        # Invalid mean_rssi_dbm in quiet_baseline must fail validation
        for bad_mean in (
            None,
            True,
            False,
            "-60.0",
            0.0,
            -125.0,
            float("nan"),
            float("inf"),
            float("-inf"),
        ):
            bad_q = {
                "aa:bb:cc:dd:ee:01": {
                    "mean_rssi_dbm": bad_mean,
                    "variance_dbm2": 0.04,
                    "std_dbm": 0.2,
                }
            }
            self.assertFalse(is_room_calibrated(valid_prof, bad_q))
        self.assertFalse(
            is_room_calibrated(
                valid_prof,
                {"aa:bb:cc:dd:ee:01": {"variance_dbm2": 0.04, "std_dbm": 0.2}},
            )
        )

        # Explicit invalid variance_dbm2 / std_dbm in quiet_baseline must fail validation
        for bad_nonneg in (
            None,
            True,
            False,
            "0.2",
            -0.01,
            float("nan"),
            float("inf"),
            float("-inf"),
        ):
            bad_var_q = {
                "aa:bb:cc:dd:ee:01": {
                    "mean_rssi_dbm": -60.0,
                    "variance_dbm2": bad_nonneg,
                    "std_dbm": 0.2,
                }
            }
            self.assertFalse(is_room_calibrated(valid_prof, bad_var_q))
            bad_std_q = {
                "aa:bb:cc:dd:ee:01": {
                    "mean_rssi_dbm": -60.0,
                    "variance_dbm2": 0.04,
                    "std_dbm": bad_nonneg,
                }
            }
            self.assertFalse(is_room_calibrated(valid_prof, bad_std_q))

        # Non-Mapping room bssid_profiles entries and invalid perturbation_score must fail
        for bad_bssid_prof in (None, [], "bad", 1.0):
            self.assertFalse(
                is_room_calibrated(
                    dict(valid_prof, bssid_profiles={"aa:bb:cc:dd:ee:01": bad_bssid_prof}),
                    quiet,
                )
            )
        for bad_pert in (
            None,
            True,
            False,
            "3.0",
            -0.5,
            float("nan"),
            float("inf"),
            float("-inf"),
        ):
            bad_pert_prof = dict(
                valid_prof,
                bssid_profiles={
                    "aa:bb:cc:dd:ee:01": {
                        "perturbation_score": bad_pert,
                        "sample_count": 3,
                    }
                },
            )
            self.assertFalse(is_room_calibrated(bad_pert_prof, quiet))

        # In-memory scorer parity for NaN/Inf corrupt fields (cannot serialize via allow_nan=False)
        nan_cal = {
            "schema_version": SCHEMA_VERSION,
            "floorplan": fp.to_dict(),
            "quiet_baseline": {
                "aa:bb:cc:dd:ee:01": {
                    "mean_rssi_dbm": -60.0,
                    "variance_dbm2": float("nan"),
                    "std_dbm": 0.2,
                },
                "aa:bb:cc:dd:ee:02": {
                    "mean_rssi_dbm": -58.0,
                    "variance_dbm2": 0.04,
                    "std_dbm": 0.2,
                },
            },
            "rooms": {
                "kitchen": valid_prof,
                "bedroom": dict(
                    valid_prof,
                    room_id="bedroom",
                    bssid_profiles={
                        "aa:bb:cc:dd:ee:02": {
                            "perturbation_score": float("inf"),
                            "sample_count": 3,
                        }
                    },
                ),
            },
        }
        nan_scorer = RoomOccupancyScorer(floorplan=fp, calibration=nan_cal)
        nan_state = nan_scorer.score(
            {
                "aa:bb:cc:dd:ee:01": {"rssi_dbm": -60.0, "variance_dbm2": 0.04},
                "aa:bb:cc:dd:ee:02": {"rssi_dbm": -58.0, "variance_dbm2": 0.04},
            },
            sample_ts=now,
            now=now,
        )
        self.assertEqual(nan_state["overall_state"], STATE_STANDBY)
        self.assertEqual(nan_state["reason"], REASON_UNCALIBRATED)
        nan_by_id = {r["room_id"]: r for r in nan_state["rooms"]}
        self.assertEqual(nan_by_id["kitchen"]["reason"], REASON_UNCALIBRATED)
        self.assertEqual(nan_by_id["bedroom"]["reason"], REASON_UNCALIBRATED)

        # Gate 2 + scorer parity: three corrupted rooms fail calibration and report UNCALIBRATED,
        # while a room with mixed valid + corrupt BSSIDs remains calibrated and skips only the corrupt entry.
        mixed_quiet = {
            "aa:bb:cc:dd:ee:01": {
                "mean_rssi_dbm": -60.0,
                "variance_dbm2": 0.04,
                "std_dbm": 0.2,
                "sample_count": 5,
            },
            "aa:bb:cc:dd:ee:02": "corrupt-not-a-mapping",
            "aa:bb:cc:dd:ee:03": {
                "mean_rssi_dbm": -55.0,
                "variance_dbm2": -0.5,
                "std_dbm": 0.2,
            },
            "aa:bb:cc:dd:ee:04": {
                "mean_rssi_dbm": 0.0,
                "variance_dbm2": 0.04,
                "std_dbm": 0.2,
            },
        }
        mixed_prof = dict(
            valid_prof,
            room_id="kitchen",
            bssid_profiles={
                "aa:bb:cc:dd:ee:01": {"perturbation_score": 3.0, "sample_count": 3},
                "aa:bb:cc:dd:ee:02": {"perturbation_score": 2.0, "sample_count": 3},
                "aa:bb:cc:dd:ee:03": {"perturbation_score": -1.0, "sample_count": 3},
            },
        )
        self.assertTrue(is_room_calibrated(mixed_prof, mixed_quiet))

        corrupt_dir = self.tmpdir / "g2_corrupt_bssid_parity"
        corrupt_dir.mkdir()
        corrupt_cal = {
            "schema_version": SCHEMA_VERSION,
            "floorplan": fp.to_dict(),
            "quiet_baseline": mixed_quiet,
            "rooms": {
                "kitchen": mixed_prof,
                "closet": dict(
                    valid_prof,
                    room_id="closet",
                    bssid_profiles={
                        "aa:bb:cc:dd:ee:02": {"perturbation_score": 2.0, "sample_count": 3}
                    },
                ),
                "bathroom": dict(
                    valid_prof,
                    room_id="bathroom",
                    bssid_profiles={
                        "aa:bb:cc:dd:ee:03": {"perturbation_score": 2.0, "sample_count": 3}
                    },
                ),
                "bedroom": dict(
                    valid_prof,
                    room_id="bedroom",
                    bssid_profiles={
                        "aa:bb:cc:dd:ee:01": {
                            "perturbation_score": -2.0,
                            "sample_count": 3,
                        }
                    },
                ),
            },
        }
        write_json_atomic(corrupt_dir / "room_calibration.json", corrupt_cal)
        corrupt_worker = rfmap_worker.RfmapInferenceWorker(out_dir=corrupt_dir)
        corrupt_state = corrupt_worker.run_once(
            {
                "aa:bb:cc:dd:ee:01": {"rssi_dbm": -60.0, "variance_dbm2": 0.04},
                "aa:bb:cc:dd:ee:02": {"rssi_dbm": -58.0, "variance_dbm2": 0.04},
                "aa:bb:cc:dd:ee:03": {"rssi_dbm": -55.0, "variance_dbm2": 0.04},
            },
            sample_ts=now,
            now=now,
        )
        corrupt_by_id = {r["room_id"]: r for r in corrupt_state["rooms"]}
        self.assertEqual(corrupt_by_id["kitchen"]["state"], STATE_QUIET)
        self.assertEqual(corrupt_by_id["kitchen"]["matched_bssids"], 1)
        for rid in ("closet", "bathroom", "bedroom"):
            self.assertEqual(corrupt_by_id[rid]["state"], STATE_STANDBY)
            self.assertEqual(corrupt_by_id[rid]["reason"], REASON_UNCALIBRATED)

        g2_corrupt = rfmap_gates.evaluate_gate_2(corrupt_dir, now=now)
        self.assertEqual(g2_corrupt["status"], "PASS", g2_corrupt)
        self.assertEqual(g2_corrupt["calibrated_rooms"], 1)

        # If only the three corrupted rooms exist, Gate 2 must FAIL with 0 calibrated rooms
        all_corrupt_dir = self.tmpdir / "g2_all_corrupt_bssid_parity"
        all_corrupt_dir.mkdir()
        all_corrupt_cal = dict(
            corrupt_cal,
            rooms={
                rid: corrupt_cal["rooms"][rid]
                for rid in ("closet", "bathroom", "bedroom")
            },
        )
        write_json_atomic(all_corrupt_dir / "room_calibration.json", all_corrupt_cal)
        all_corrupt_worker = rfmap_worker.RfmapInferenceWorker(out_dir=all_corrupt_dir)
        all_corrupt_state = all_corrupt_worker.run_once(
            {
                "aa:bb:cc:dd:ee:01": {"rssi_dbm": -60.0, "variance_dbm2": 0.04},
                "aa:bb:cc:dd:ee:02": {"rssi_dbm": -58.0, "variance_dbm2": 0.04},
                "aa:bb:cc:dd:ee:03": {"rssi_dbm": -55.0, "variance_dbm2": 0.04},
            },
            sample_ts=now,
            now=now,
        )
        self.assertEqual(all_corrupt_state["overall_state"], STATE_STANDBY)
        self.assertEqual(all_corrupt_state["reason"], REASON_UNCALIBRATED)
        g2_all_corrupt = rfmap_gates.evaluate_gate_2(all_corrupt_dir, now=now)
        self.assertEqual(g2_all_corrupt["status"], "FAIL", g2_all_corrupt)
        self.assertEqual(g2_all_corrupt["calibrated_rooms"], 0)

    def test_gate_2_accepts_genuine_no_overlapping_bssids_standby_and_rejects_invalid_or_all_standby(
        self,
    ) -> None:
        out_dir = self.tmpdir / "g2_transient_bssid_loss"
        out_dir.mkdir()
        b1 = "aa:bb:cc:dd:ee:01"
        b2 = "aa:bb:cc:dd:ee:02"
        cal_path = out_dir / "room_calibration.json"

        quiet_frames = [
            {"bssids": {b1: -58.0 + (i % 2) * 0.2, b2: -60.0 + (i % 2) * 0.2}}
            for i in range(5)
        ]
        # Kitchen only observed b1; living_room only observed b2
        kitchen_frames = [
            {"bssids": {b1: -66.0 + (i % 2) * 2.0}} for i in range(5)
        ]
        living_frames = [
            {"bssids": {b2: -68.0 + (i % 2) * 2.0}} for i in range(5)
        ]
        self.assertEqual(
            rfmap_calibrate.run_calibration(
                mode="quiet", calibration_path=cal_path, frames=quiet_frames
            )["status"],
            "OK",
        )
        self.assertEqual(
            rfmap_calibrate.run_calibration(
                mode="room",
                room_id="kitchen",
                calibration_path=cal_path,
                frames=kitchen_frames,
            )["status"],
            "OK",
        )
        self.assertEqual(
            rfmap_calibrate.run_calibration(
                mode="room",
                room_id="living_room",
                calibration_path=cal_path,
                frames=living_frames,
            )["status"],
            "OK",
        )

        # 1. Transient dropout of b1: kitchen emits STANDBY(NO_OVERLAPPING_BSSIDS), living_room scores -> PASS
        now = 1_750_000_000.0
        worker = rfmap_worker.RfmapInferenceWorker(out_dir=out_dir)
        live_state = worker.run_once(
            {b2: {"rssi_dbm": -67.0, "variance_dbm2": 2.0}},
            sample_ts=now,
            now=now,
        )
        by_id = {r["room_id"]: r for r in live_state["rooms"]}
        self.assertEqual(by_id["kitchen"]["state"], STATE_STANDBY)
        self.assertEqual(by_id["kitchen"]["reason"], REASON_NO_OVERLAPPING_BSSIDS)
        self.assertIsNone(by_id["kitchen"]["probability"])
        self.assertEqual(by_id["kitchen"]["matched_bssids"], 0)
        self.assertEqual(by_id["living_room"]["state"], STATE_OCCUPIED)
        self.assertIsNotNone(by_id["living_room"]["probability"])

        g2_pass = rfmap_gates.evaluate_gate_2(out_dir, now=now)
        self.assertEqual(g2_pass["status"], "PASS", g2_pass)
        self.assertEqual(g2_pass["calibrated_rooms"], 2)

        def _eval_mutated(name: str, mutated_state: Dict[str, Any]) -> Dict[str, Any]:
            d = self.tmpdir / f"g2_standby_{name}"
            d.mkdir()
            shutil.copy2(cal_path, d / "room_calibration.json")
            write_json_atomic(d / "occupancy_state.json", mutated_state)
            return rfmap_gates.evaluate_gate_2(d, now=now)

        # 2. Invalid STANDBY with reason=OK (even with probability=None, matched_bssids=0) -> FAIL
        bad_reason_rooms = [dict(r) for r in live_state["rooms"]]
        for r in bad_reason_rooms:
            if r["room_id"] == "kitchen":
                r["reason"] = REASON_OK
        res_bad_reason = _eval_mutated(
            "bad_reason", dict(live_state, rooms=bad_reason_rooms)
        )
        self.assertEqual(res_bad_reason["status"], "FAIL")
        self.assertIn(REASON_NO_OVERLAPPING_BSSIDS, res_bad_reason["reason"])

        # 3. Invalid STANDBY with non-null probability -> FAIL
        bad_prob_rooms = [dict(r) for r in live_state["rooms"]]
        for r in bad_prob_rooms:
            if r["room_id"] == "kitchen":
                r["probability"] = 0.15
        res_bad_prob = _eval_mutated("bad_prob", dict(live_state, rooms=bad_prob_rooms))
        self.assertEqual(res_bad_prob["status"], "FAIL")
        self.assertIn("non-null probability", res_bad_prob["reason"])

        # 4. Invalid STANDBY with matched_bssids != 0 -> FAIL
        bad_matched_rooms = [dict(r) for r in live_state["rooms"]]
        for r in bad_matched_rooms:
            if r["room_id"] == "kitchen":
                r["matched_bssids"] = 1
        res_bad_matched = _eval_mutated(
            "bad_matched", dict(live_state, rooms=bad_matched_rooms)
        )
        self.assertEqual(res_bad_matched["status"], "FAIL")
        self.assertIn("matched_bssids", res_bad_matched["reason"])

        # 5. All calibrated rooms in STANDBY (even if overall_state=QUIET & reason=OK) -> FAIL
        all_standby_rooms = [dict(r) for r in live_state["rooms"]]
        for r in all_standby_rooms:
            if r["room_id"] == "living_room":
                r["state"] = STATE_STANDBY
                r["reason"] = REASON_NO_OVERLAPPING_BSSIDS
                r["probability"] = None
                r["matched_bssids"] = 0
        res_all_standby = _eval_mutated(
            "all_standby",
            dict(
                live_state,
                overall_state=STATE_QUIET,
                reason=REASON_OK,
                active_room=None,
                rooms=all_standby_rooms,
            ),
        )
        self.assertEqual(res_all_standby["status"], "FAIL")
        self.assertIn("zero calibrated rooms scored", res_all_standby["reason"])

    def test_calibrate_rejects_low_min_samples_in_api_and_cli(self) -> None:
        out_dir = self.tmpdir / "cal_low_min_samples"
        out_dir.mkdir()
        cal_path = out_dir / "room_calibration.json"
        b1 = "aa:bb:cc:dd:ee:01"

        quiet_frames = [{"bssids": {b1: -58.0}} for _ in range(5)]
        room_frames = [{"bssids": {b1: -65.0}} for _ in range(2)]

        # Direct API rejects min_samples < DEFAULT_MIN_CALIBRATION_SAMPLES for quiet & room
        with self.assertRaises(ValueError):
            rfmap_calibrate.run_calibration(
                mode="quiet",
                calibration_path=cal_path,
                frames=quiet_frames,
                min_samples=2,
            )
        self.assertFalse(cal_path.exists())

        self.assertEqual(
            rfmap_calibrate.run_calibration(
                mode="quiet",
                calibration_path=cal_path,
                frames=quiet_frames,
            )["status"],
            "OK",
        )
        with self.assertRaises(ValueError):
            rfmap_calibrate.run_calibration(
                mode="room",
                room_id="kitchen",
                calibration_path=cal_path,
                frames=room_frames,
                min_samples=2,
            )
        saved_after_api = RoomCalibrationStore(cal_path).load()
        assert saved_after_api is not None
        self.assertNotIn("kitchen", saved_after_api["rooms"])

        # CLI rejects --min-samples 2 cleanly without writing an unscoreable room
        room_file = self.tmpdir / "room_2samples.json"
        write_json_atomic(room_file, room_frames)
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            with self.assertRaises(SystemExit) as ctx:
                rfmap_calibrate.main(
                    [
                        "--mode",
                        "room",
                        "--room-id",
                        "kitchen",
                        "--out-dir",
                        str(out_dir),
                        "--input-file",
                        str(room_file),
                        "--min-samples",
                        "2",
                    ]
                )
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("--min-samples", err_buf.getvalue())
        saved_after_cli = RoomCalibrationStore(cal_path).load()
        assert saved_after_cli is not None
        self.assertNotIn("kitchen", saved_after_cli["rooms"])

    def test_quiet_recalibration_prunes_missing_bssids_and_invalidates_orphaned_rooms(
        self,
    ) -> None:
        out_dir = self.tmpdir / "cal_quiet_recal"
        out_dir.mkdir()
        cal_path = out_dir / "room_calibration.json"
        b1 = "aa:bb:cc:dd:ee:01"
        b2 = "aa:bb:cc:dd:ee:02"

        # 1. Initial quiet baseline with b1 and b2
        res_q1 = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=cal_path,
            frames=[{"bssids": {b1: -58.0, b2: -60.0}} for _ in range(5)],
        )
        self.assertEqual(res_q1["status"], "OK")
        self.assertEqual(res_q1["invalidated_rooms"], [])

        # 2. Calibrate kitchen (only b1) and living_room (both b1 and b2)
        self.assertEqual(
            rfmap_calibrate.run_calibration(
                mode="room",
                room_id="kitchen",
                calibration_path=cal_path,
                frames=[{"bssids": {b1: -66.0 + (i % 2) * 2.0}} for i in range(5)],
            )["status"],
            "OK",
        )
        self.assertEqual(
            rfmap_calibrate.run_calibration(
                mode="room",
                room_id="living_room",
                calibration_path=cal_path,
                frames=[
                    {"bssids": {b1: -58.0, b2: -68.0 + (i % 2) * 2.0}} for i in range(5)
                ],
            )["status"],
            "OK",
        )

        # 3. Re-run quiet calibration after b1 goes offline (only b2 present)
        res_q2 = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=cal_path,
            frames=[{"bssids": {b2: -60.0 + (i % 2) * 0.2}} for i in range(5)],
        )
        self.assertEqual(res_q2["status"], "OK")
        self.assertEqual(res_q2["bssids_recorded"], 1)
        self.assertEqual(res_q2["invalidated_rooms"], ["kitchen"])

        cal = RoomCalibrationStore(cal_path).load()
        assert cal is not None
        self.assertEqual(list(cal["quiet_baseline"].keys()), [b2])
        # kitchen had only b1 -> pruned to empty and marked calibrated=False
        self.assertFalse(cal["rooms"]["kitchen"]["calibrated"])
        self.assertEqual(cal["rooms"]["kitchen"]["bssid_profiles"], {})
        self.assertEqual(cal["rooms"]["kitchen"]["sample_count"], 0)
        # living_room had b1 & b2 -> b1 pruned, b2 retained, still calibrated=True
        self.assertTrue(cal["rooms"]["living_room"]["calibrated"])
        self.assertEqual(list(cal["rooms"]["living_room"]["bssid_profiles"].keys()), [b2])

        # 4. Subsequent worker run + Gate 2 stays consistent and PASSES
        now = 1_750_000_000.0
        worker = rfmap_worker.RfmapInferenceWorker(out_dir=out_dir)
        state = worker.run_once(
            {b2: {"rssi_dbm": -67.0, "variance_dbm2": 2.0}},
            sample_ts=now,
            now=now,
        )
        by_id = {r["room_id"]: r for r in state["rooms"]}
        self.assertEqual(by_id["kitchen"]["state"], STATE_STANDBY)
        self.assertEqual(by_id["kitchen"]["reason"], REASON_UNCALIBRATED)
        self.assertEqual(by_id["living_room"]["state"], STATE_OCCUPIED)

        g2 = rfmap_gates.evaluate_gate_2(out_dir, now=now)
        self.assertEqual(g2["status"], "PASS", g2)
        self.assertEqual(g2["calibrated_rooms"], 1)

    def test_quiet_recalibration_recomputes_perturbations_after_baseline_shift(
        self,
    ) -> None:
        out_dir = self.tmpdir / "cal_quiet_shift_recompute"
        out_dir.mkdir()
        cal_path = out_dir / "room_calibration.json"
        b1 = "aa:bb:cc:dd:ee:01"
        b2 = "aa:bb:cc:dd:ee:02"

        # 1. Initial quiet baseline: AP1=-60, AP2=-60
        res_q1 = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=cal_path,
            frames=[{"bssids": {b1: -60.0, b2: -60.0}} for _ in range(5)],
        )
        self.assertEqual(res_q1["status"], "OK")
        epoch1 = res_q1["quiet_baseline_epoch"]
        self.assertIsInstance(epoch1, str)
        self.assertTrue(epoch1)
        self.assertEqual(res_q1["recomputed_rooms"], [])
        self.assertEqual(res_q1["invalidated_rooms"], [])

        # 2. Calibrate living_room with AP1=-52, AP2=-60 (delta=+8.0, pert=22.857143)
        res_room = rfmap_calibrate.run_calibration(
            mode="room",
            room_id="living_room",
            calibration_path=cal_path,
            frames=[{"bssids": {b1: -52.0, b2: -60.0}} for _ in range(5)],
        )
        self.assertEqual(res_room["status"], "OK")

        cal_before = RoomCalibrationStore(cal_path).load()
        assert cal_before is not None
        lr_before = cal_before["rooms"]["living_room"]
        self.assertEqual(lr_before["baseline_epoch"], epoch1)
        self.assertAlmostEqual(
            lr_before["bssid_profiles"][b1]["delta_rssi_dbm"], 8.0, places=4
        )
        self.assertAlmostEqual(
            lr_before["bssid_profiles"][b1]["perturbation_score"], 22.857143, places=6
        )

        # 3. Shift AP1 quiet baseline from -60 dBm to -52 dBm
        res_q2 = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=cal_path,
            frames=[{"bssids": {b1: -52.0, b2: -60.0}} for _ in range(5)],
        )
        self.assertEqual(res_q2["status"], "OK")
        epoch2 = res_q2["quiet_baseline_epoch"]
        self.assertNotEqual(epoch2, epoch1)
        self.assertEqual(res_q2["recomputed_rooms"], ["living_room"])
        self.assertEqual(res_q2["invalidated_rooms"], [])

        cal_after = RoomCalibrationStore(cal_path).load()
        assert cal_after is not None
        self.assertEqual(cal_after["quiet_baseline_epoch"], epoch2)
        lr_after = cal_after["rooms"]["living_room"]
        self.assertTrue(lr_after["calibrated"])
        self.assertEqual(lr_after["baseline_epoch"], epoch2)
        self.assertEqual(lr_after["bssid_profiles"][b1]["delta_rssi_dbm"], 0.0)
        self.assertEqual(lr_after["bssid_profiles"][b1]["variance_ratio"], 1.0)
        self.assertEqual(lr_after["bssid_profiles"][b1]["perturbation_score"], 0.0)

        # 4. Scoring (-60.0, -60.0) must not misattribute living_room with prob=1.0
        now = 1_750_000_000.0
        scorer = RoomOccupancyScorer(calibration=cal_after)
        scored = scorer.score(
            {
                b1: {"rssi_dbm": -60.0, "variance_dbm2": 0.0},
                b2: {"rssi_dbm": -60.0, "variance_dbm2": 0.0},
            },
            sample_ts=now,
            now=now,
        )
        by_id = {r["room_id"]: r for r in scored["rooms"]}
        self.assertNotEqual(scored["active_room"], "living_room")
        self.assertNotEqual(by_id["living_room"]["state"], STATE_OCCUPIED)
        self.assertLess(by_id["living_room"]["probability"], 0.45)

    def test_baseline_epoch_provenance_enforced_in_helper_scorer_and_gate2(
        self,
    ) -> None:
        out_dir = self.tmpdir / "cal_epoch_provenance"
        out_dir.mkdir()
        cal_path = out_dir / "room_calibration.json"
        b1 = "aa:bb:cc:dd:ee:01"
        b2 = "aa:bb:cc:dd:ee:02"

        res_q = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=cal_path,
            frames=[{"bssids": {b1: -60.0, b2: -60.0}} for _ in range(5)],
        )
        self.assertEqual(res_q["status"], "OK")
        active_epoch = res_q["quiet_baseline_epoch"]

        for rid, b1_val, b2_val in (
            ("living_room", -52.0, -60.0),
            ("kitchen", -60.0, -52.0),
        ):
            self.assertEqual(
                rfmap_calibrate.run_calibration(
                    mode="room",
                    room_id=rid,
                    calibration_path=cal_path,
                    frames=[{"bssids": {b1: b1_val, b2: b2_val}} for _ in range(5)],
                )["status"],
                "OK",
            )

        cal = RoomCalibrationStore(cal_path).load()
        assert cal is not None
        quiet = cal["quiet_baseline"]
        lr_prof = cal["rooms"]["living_room"]
        stale_prof = dict(lr_prof, baseline_epoch="stale-epoch-0000")
        missing_epoch_prof = {
            k: v for k, v in lr_prof.items() if k != "baseline_epoch"
        }

        # Direct helper checks
        self.assertTrue(
            is_room_calibrated(lr_prof, quiet, quiet_baseline_epoch=active_epoch)
        )
        self.assertFalse(
            is_room_calibrated(stale_prof, quiet, quiet_baseline_epoch=active_epoch)
        )
        self.assertFalse(
            is_room_calibrated(
                missing_epoch_prof, quiet, quiet_baseline_epoch=active_epoch
            )
        )
        self.assertFalse(
            is_room_calibrated(lr_prof, quiet, quiet_baseline_epoch="")
        )
        # Legacy backward compatibility when quiet_baseline_epoch is omitted/None
        self.assertTrue(
            is_room_calibrated(missing_epoch_prof, quiet, quiet_baseline_epoch=None)
        )

        # 1. One room stale (kitchen), one room current (living_room)
        cal["rooms"]["kitchen"]["baseline_epoch"] = "stale-epoch-0000"
        RoomCalibrationStore(cal_path).save(cal)

        now = 1_750_000_000.0
        worker = rfmap_worker.RfmapInferenceWorker(out_dir=out_dir)
        state = worker.run_once(
            {
                b1: {"rssi_dbm": -52.0, "variance_dbm2": 0.0},
                b2: {"rssi_dbm": -60.0, "variance_dbm2": 0.0},
            },
            sample_ts=now,
            now=now,
        )
        by_id = {r["room_id"]: r for r in state["rooms"]}
        self.assertEqual(by_id["kitchen"]["state"], STATE_STANDBY)
        self.assertEqual(by_id["kitchen"]["reason"], REASON_UNCALIBRATED)
        self.assertIsNone(by_id["kitchen"]["probability"])
        self.assertEqual(by_id["living_room"]["state"], STATE_OCCUPIED)

        g2_partial = rfmap_gates.evaluate_gate_2(out_dir, now=now)
        self.assertEqual(g2_partial["status"], "PASS", g2_partial)
        self.assertEqual(g2_partial["calibrated_rooms"], 1)

        # 2. All rooms stale -> scorer STANDBY/UNCALIBRATED and Gate 2 FAIL
        cal["rooms"]["living_room"]["baseline_epoch"] = "stale-epoch-0000"
        RoomCalibrationStore(cal_path).save(cal)

        state_all_stale = worker.run_once(
            {
                b1: {"rssi_dbm": -52.0, "variance_dbm2": 0.0},
                b2: {"rssi_dbm": -60.0, "variance_dbm2": 0.0},
            },
            sample_ts=now,
            now=now,
        )
        self.assertEqual(state_all_stale["overall_state"], STATE_STANDBY)
        self.assertEqual(state_all_stale["reason"], REASON_UNCALIBRATED)
        self.assertIsNone(state_all_stale["active_room"])

        g2_fail = rfmap_gates.evaluate_gate_2(out_dir, now=now)
        self.assertEqual(g2_fail["status"], "FAIL")
        self.assertEqual(g2_fail["calibrated_rooms"], 0)
        self.assertIn("zero calibrated rooms", g2_fail["reason"])

    def test_quiet_recalibration_invalidates_rooms_with_missing_or_invalid_raw_stats(
        self,
    ) -> None:
        out_dir = self.tmpdir / "cal_missing_raw_stats"
        out_dir.mkdir()
        cal_path = out_dir / "room_calibration.json"
        b1 = "aa:bb:cc:dd:ee:01"
        b2 = "aa:bb:cc:dd:ee:02"

        self.assertEqual(
            rfmap_calibrate.run_calibration(
                mode="quiet",
                calibration_path=cal_path,
                frames=[{"bssids": {b1: -60.0, b2: -60.0}} for _ in range(5)],
            )["status"],
            "OK",
        )
        for rid in ("kitchen", "bedroom", "closet", "hallway", "living_room"):
            self.assertEqual(
                rfmap_calibrate.run_calibration(
                    mode="room",
                    room_id=rid,
                    calibration_path=cal_path,
                    frames=[{"bssids": {b1: -53.0, b2: -60.0}} for _ in range(5)],
                )["status"],
                "OK",
            )

        # Corrupt raw stats on four rooms and one BSSID of living_room
        cal = RoomCalibrationStore(cal_path).load()
        assert cal is not None
        cal["rooms"]["kitchen"]["bssid_profiles"] = {
            b1: {"variance_dbm2": 0.1, "perturbation_score": 5.0, "sample_count": 5}
        }
        cal["rooms"]["bedroom"]["bssid_profiles"] = {
            b1: {"mean_rssi_dbm": -53.0, "perturbation_score": 5.0, "sample_count": 5}
        }
        cal["rooms"]["closet"]["bssid_profiles"] = {
            b1: {
                "mean_rssi_dbm": -53.0,
                "variance_dbm2": -0.5,
                "perturbation_score": 5.0,
                "sample_count": 5,
            }
        }
        cal["rooms"]["hallway"]["bssid_profiles"] = {
            b1: {
                "mean_rssi_dbm": -53.0,
                "variance_dbm2": 0.1,
                "perturbation_score": 5.0,
                "sample_count": 2,
            }
        }
        # living_room keeps valid b1 but corrupt b2
        cal["rooms"]["living_room"]["bssid_profiles"][b2].pop("mean_rssi_dbm", None)
        RoomCalibrationStore(cal_path).save(cal)

        res_q2 = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=cal_path,
            frames=[{"bssids": {b1: -58.0, b2: -60.0}} for _ in range(5)],
        )
        self.assertEqual(res_q2["status"], "OK")
        self.assertEqual(
            res_q2["invalidated_rooms"],
            ["bedroom", "closet", "hallway", "kitchen"],
        )
        self.assertEqual(res_q2["recomputed_rooms"], ["living_room"])

        saved = RoomCalibrationStore(cal_path).load()
        assert saved is not None
        for rid in ("bedroom", "closet", "hallway", "kitchen"):
            self.assertFalse(saved["rooms"][rid]["calibrated"], rid)
        lr = saved["rooms"]["living_room"]
        self.assertTrue(lr["calibrated"])
        self.assertEqual(lr["baseline_epoch"], res_q2["quiet_baseline_epoch"])
        self.assertEqual(list(lr["bssid_profiles"].keys()), [b1])
        self.assertAlmostEqual(
            lr["bssid_profiles"][b1]["delta_rssi_dbm"], 5.0, places=4
        )

    def test_quiet_recalibration_invalidates_rooms_on_tablet_anchor_or_ceiling_change(
        self,
    ) -> None:
        out_dir = self.tmpdir / "cal_geometry_invalidation"
        out_dir.mkdir()
        cal_path = out_dir / "room_calibration.json"
        b1 = "aa:bb:cc:dd:ee:01"
        b2 = "aa:bb:cc:dd:ee:02"
        now = 1_750_000_000.0

        # 1. Initial quiet baseline + two calibrated rooms at (8.5, 5.5, 0.9), ceiling 2.6m
        res_q1 = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=cal_path,
            frames=[{"bssids": {b1: -50.0, b2: -65.0}} for _ in range(5)],
            tablet_anchor=(8.5, 5.5, 0.9),
            ceiling_z_m=2.6,
        )
        self.assertEqual(res_q1["status"], "OK")

        for rid, rssi_b1, rssi_b2 in (
            ("living_room", -56.0, -65.0),
            ("bedroom", -50.0, -71.0),
        ):
            res_r = rfmap_calibrate.run_calibration(
                mode="room",
                room_id=rid,
                calibration_path=cal_path,
                frames=[{"bssids": {b1: rssi_b1, b2: rssi_b2}} for _ in range(5)],
            )
            self.assertEqual(res_r["status"], "OK")

        cal_init = RoomCalibrationStore(cal_path).load()
        assert cal_init is not None
        for rid in ("living_room", "bedroom"):
            self.assertEqual(
                cal_init["rooms"][rid]["tablet_anchor"],
                {"x": 8.5, "y": 5.5, "z": 0.9},
            )
            self.assertAlmostEqual(cal_init["rooms"][rid]["ceiling_z_m"], 2.6, places=4)

        # Insert an already-uncalibrated room entry to confirm it is not double-reported
        cal_init["rooms"]["kitchen"] = {
            "room_id": "kitchen",
            "calibrated": False,
            "sample_count": 0,
            "bssid_profiles": {},
        }
        RoomCalibrationStore(cal_path).save(cal_init)

        # 2. Quiet recalibration with unchanged geometry (within 1e-4 m tolerance) still recomputes
        res_q_same = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=cal_path,
            frames=[{"bssids": {b1: -50.5, b2: -65.0}} for _ in range(5)],
            tablet_anchor=(8.50005, 5.5, 0.9),
            ceiling_z_m=2.60005,
        )
        self.assertEqual(res_q_same["status"], "OK")
        self.assertEqual(res_q_same["recomputed_rooms"], ["bedroom", "living_room"])
        self.assertEqual(res_q_same["invalidated_rooms"], [])

        # 3. Relocate tablet_anchor to (3.5, 5.0, 0.9) during quiet recalibration
        res_q_moved = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=cal_path,
            frames=[{"bssids": {b1: -70.0, b2: -43.0}} for _ in range(5)],
            tablet_anchor=(3.5, 5.0, 0.9),
        )
        self.assertEqual(res_q_moved["status"], "OK")
        self.assertEqual(res_q_moved["recomputed_rooms"], [])
        self.assertEqual(res_q_moved["invalidated_rooms"], ["bedroom", "living_room"])

        cal_moved = RoomCalibrationStore(cal_path).load()
        assert cal_moved is not None
        self.assertEqual(
            cal_moved["floorplan"]["tablet_anchor"],
            {"x": 3.5, "y": 5.0, "z": 0.9},
        )
        for rid in ("bedroom", "living_room", "kitchen"):
            self.assertFalse(cal_moved["rooms"][rid]["calibrated"])
            self.assertEqual(cal_moved["rooms"][rid]["bssid_profiles"], {})
            self.assertEqual(cal_moved["rooms"][rid]["sample_count"], 0)

        worker = rfmap_worker.RfmapInferenceWorker(out_dir=out_dir)
        state_moved = worker.run_once(
            {
                b1: {"rssi_dbm": -70.0, "variance_dbm2": 0.04},
                b2: {"rssi_dbm": -49.0, "variance_dbm2": 2.0},
            },
            sample_ts=now,
            now=now,
        )
        self.assertEqual(state_moved["overall_state"], STATE_STANDBY)
        self.assertEqual(state_moved["reason"], REASON_UNCALIBRATED)
        self.assertIsNone(state_moved["active_room"])

        g2_moved = rfmap_gates.evaluate_gate_2(out_dir, now=now)
        self.assertEqual(g2_moved["status"], "FAIL")
        self.assertEqual(g2_moved["calibrated_rooms"], 0)
        self.assertIn("zero calibrated rooms", g2_moved["reason"])

        # 4. Re-walk bedroom at new anchor -> scorer detects occupancy and Gate 2 passes
        res_rewalk = rfmap_calibrate.run_calibration(
            mode="room",
            room_id="bedroom",
            calibration_path=cal_path,
            frames=[{"bssids": {b1: -70.0, b2: -49.0}} for _ in range(5)],
        )
        self.assertEqual(res_rewalk["status"], "OK")
        state_rewalk = worker.run_once(
            {
                b1: {"rssi_dbm": -70.0, "variance_dbm2": 0.04},
                b2: {"rssi_dbm": -49.0, "variance_dbm2": 0.04},
            },
            sample_ts=now,
            now=now,
        )
        self.assertEqual(state_rewalk["overall_state"], STATE_OCCUPIED)
        self.assertEqual(state_rewalk["active_room"], "bedroom")
        g2_rewalk = rfmap_gates.evaluate_gate_2(out_dir, now=now)
        self.assertEqual(g2_rewalk["status"], "PASS", g2_rewalk)
        self.assertEqual(g2_rewalk["calibrated_rooms"], 1)

        # 5. Change ceiling_z_m during quiet recalibration -> invalidates bedroom
        res_q_ceiling = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=cal_path,
            frames=[{"bssids": {b1: -70.0, b2: -43.0}} for _ in range(5)],
            ceiling_z_m=3.0,
        )
        self.assertEqual(res_q_ceiling["status"], "OK")
        self.assertEqual(res_q_ceiling["recomputed_rooms"], [])
        self.assertEqual(res_q_ceiling["invalidated_rooms"], ["bedroom"])

        cal_ceiling = RoomCalibrationStore(cal_path).load()
        assert cal_ceiling is not None
        self.assertFalse(cal_ceiling["rooms"]["bedroom"]["calibrated"])
        self.assertEqual(cal_ceiling["rooms"]["bedroom"]["bssid_profiles"], {})
        self.assertEqual(cal_ceiling["rooms"]["bedroom"]["sample_count"], 0)

        state_ceiling = worker.run_once(
            {
                b1: {"rssi_dbm": -70.0, "variance_dbm2": 0.04},
                b2: {"rssi_dbm": -49.0, "variance_dbm2": 0.04},
            },
            sample_ts=now,
            now=now,
        )
        self.assertEqual(state_ceiling["overall_state"], STATE_STANDBY)
        self.assertEqual(state_ceiling["reason"], REASON_UNCALIBRATED)
        g2_ceiling = rfmap_gates.evaluate_gate_2(out_dir, now=now)
        self.assertEqual(g2_ceiling["status"], "FAIL")
        self.assertEqual(g2_ceiling["calibrated_rooms"], 0)

    def test_room_calibration_rejects_geometry_change_without_overwriting_disk(
        self,
    ) -> None:
        out_dir = self.tmpdir / "cal_room_geometry_guard"
        out_dir.mkdir()
        cal_path = out_dir / "room_calibration.json"
        b1 = "aa:bb:cc:dd:ee:01"
        b2 = "aa:bb:cc:dd:ee:02"

        self.assertEqual(
            rfmap_calibrate.run_calibration(
                mode="quiet",
                calibration_path=cal_path,
                frames=[{"bssids": {b1: -58.0, b2: -60.0}} for _ in range(5)],
                tablet_anchor=(8.5, 5.5, 0.9),
                ceiling_z_m=2.6,
            )["status"],
            "OK",
        )
        self.assertEqual(
            rfmap_calibrate.run_calibration(
                mode="room",
                room_id="living_room",
                calibration_path=cal_path,
                frames=[{"bssids": {b1: -66.0, b2: -60.0}} for _ in range(5)],
            )["status"],
            "OK",
        )
        before_bytes = cal_path.read_bytes()

        res_anchor = rfmap_calibrate.run_calibration(
            mode="room",
            room_id="bedroom",
            calibration_path=cal_path,
            frames=[{"bssids": {b1: -58.0, b2: -68.0}} for _ in range(5)],
            tablet_anchor=(3.5, 5.0, 0.9),
        )
        self.assertEqual(res_anchor["status"], STATE_STANDBY)
        self.assertEqual(res_anchor["reason"], "GEOMETRY_CHANGED_RECALIBRATE_QUIET")
        self.assertEqual(cal_path.read_bytes(), before_bytes)

        res_ceiling = rfmap_calibrate.run_calibration(
            mode="room",
            room_id="bedroom",
            calibration_path=cal_path,
            frames=[{"bssids": {b1: -58.0, b2: -68.0}} for _ in range(5)],
            ceiling_z_m=3.1,
        )
        self.assertEqual(res_ceiling["status"], STATE_STANDBY)
        self.assertEqual(res_ceiling["reason"], "GEOMETRY_CHANGED_RECALIBRATE_QUIET")
        self.assertEqual(cal_path.read_bytes(), before_bytes)

    def test_geometry_provenance_enforced_on_disk_edits_malformed_and_legacy(
        self,
    ) -> None:
        out_dir = self.tmpdir / "cal_geometry_provenance"
        out_dir.mkdir()
        cal_path = out_dir / "room_calibration.json"
        b1 = "aa:bb:cc:dd:ee:01"
        b2 = "aa:bb:cc:dd:ee:02"
        now = 1_750_000_000.0

        res_q = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=cal_path,
            frames=[{"bssids": {b1: -60.0, b2: -60.0}} for _ in range(5)],
            tablet_anchor=(8.5, 5.5, 0.9),
            ceiling_z_m=2.6,
        )
        self.assertEqual(res_q["status"], "OK")
        active_epoch = res_q["quiet_baseline_epoch"]

        for rid, b1_val, b2_val in (
            ("living_room", -52.0, -60.0),
            ("bedroom", -60.0, -52.0),
        ):
            self.assertEqual(
                rfmap_calibrate.run_calibration(
                    mode="room",
                    room_id=rid,
                    calibration_path=cal_path,
                    frames=[{"bssids": {b1: b1_val, b2: b2_val}} for _ in range(5)],
                )["status"],
                "OK",
            )

        cal = RoomCalibrationStore(cal_path).load()
        assert cal is not None
        quiet = cal["quiet_baseline"]
        lr_prof = cal["rooms"]["living_room"]
        anchor = {"x": 8.5, "y": 5.5, "z": 0.9}

        # 1. Direct helper checks: match, tolerance, mismatch, malformed, legacy
        self.assertTrue(
            is_room_calibrated(
                lr_prof,
                quiet,
                quiet_baseline_epoch=active_epoch,
                expected_tablet_anchor=anchor,
                expected_ceiling_z_m=2.6,
            )
        )
        self.assertTrue(
            is_room_calibrated(
                lr_prof,
                quiet,
                quiet_baseline_epoch=active_epoch,
                expected_tablet_anchor={"x": 8.50005, "y": 5.5, "z": 0.9},
                expected_ceiling_z_m=2.60005,
            )
        )
        self.assertFalse(
            is_room_calibrated(
                lr_prof,
                quiet,
                quiet_baseline_epoch=active_epoch,
                expected_tablet_anchor={"x": 8.501, "y": 5.5, "z": 0.9},
                expected_ceiling_z_m=2.6,
            )
        )
        self.assertFalse(
            is_room_calibrated(
                lr_prof,
                quiet,
                quiet_baseline_epoch=active_epoch,
                expected_tablet_anchor=anchor,
                expected_ceiling_z_m=2.601,
            )
        )

        # Malformed room-level geometry values (booleans, non-finite, missing axes, non-positive)
        for bad_anchor in (
            None,
            True,
            {"x": True, "y": 5.5, "z": 0.9},
            {"x": float("nan"), "y": 5.5, "z": 0.9},
            {"x": float("inf"), "y": 5.5, "z": 0.9},
            {"x": 8.5, "y": 5.5},
        ):
            self.assertFalse(
                is_room_calibrated(dict(lr_prof, tablet_anchor=bad_anchor), quiet),
                f"expected False for bad room tablet_anchor={bad_anchor!r}",
            )
        for bad_ceiling in (None, True, False, float("nan"), float("inf"), 0.0, -2.6, "2.6"):
            self.assertFalse(
                is_room_calibrated(dict(lr_prof, ceiling_z_m=bad_ceiling), quiet),
                f"expected False for bad room ceiling_z_m={bad_ceiling!r}",
            )

        # Legacy profile without room-level geometry fails closed when expected geometry is provided
        legacy_prof = {
            k: v
            for k, v in lr_prof.items()
            if k not in ("tablet_anchor", "ceiling_z_m")
        }
        missing_anchor_prof = {k: v for k, v in lr_prof.items() if k != "tablet_anchor"}
        missing_ceiling_prof = {k: v for k, v in lr_prof.items() if k != "ceiling_z_m"}
        self.assertFalse(
            is_room_calibrated(
                legacy_prof,
                quiet,
                quiet_baseline_epoch=active_epoch,
                expected_tablet_anchor=anchor,
                expected_ceiling_z_m=2.6,
            )
        )
        self.assertFalse(
            is_room_calibrated(
                legacy_prof,
                quiet,
                quiet_baseline_epoch=active_epoch,
                expected_tablet_anchor=anchor,
                expected_ceiling_z_m=None,
            )
        )
        self.assertFalse(
            is_room_calibrated(
                legacy_prof,
                quiet,
                quiet_baseline_epoch=active_epoch,
                expected_tablet_anchor=None,
                expected_ceiling_z_m=2.6,
            )
        )
        self.assertFalse(
            is_room_calibrated(
                missing_anchor_prof,
                quiet,
                quiet_baseline_epoch=active_epoch,
                expected_tablet_anchor=anchor,
                expected_ceiling_z_m=2.6,
            )
        )
        self.assertFalse(
            is_room_calibrated(
                missing_ceiling_prof,
                quiet,
                quiet_baseline_epoch=active_epoch,
                expected_tablet_anchor=anchor,
                expected_ceiling_z_m=2.6,
            )
        )
        # Standalone check without expected geometry remains compatible
        self.assertTrue(is_room_calibrated(legacy_prof, quiet))

        # Untagged legacy profiles on disk -> scorer STANDBY/UNCALIBRATED, Gate 2 FAIL,
        # and quiet recalibration invalidates them without stamping a new baseline_epoch
        # or inventing geometry.
        untagged_cal = json.loads(json.dumps(cal))
        for rid in ("living_room", "bedroom"):
            untagged_cal["rooms"][rid].pop("tablet_anchor", None)
            untagged_cal["rooms"][rid].pop("ceiling_z_m", None)
        RoomCalibrationStore(cal_path).save(untagged_cal)

        untagged_scorer = RoomOccupancyScorer(calibration=untagged_cal)
        untagged_score = untagged_scorer.score(
            {
                b1: {"rssi_dbm": -52.0, "variance_dbm2": 0.0},
                b2: {"rssi_dbm": -60.0, "variance_dbm2": 0.0},
            },
            sample_ts=now,
            now=now,
        )
        self.assertEqual(untagged_score["overall_state"], STATE_STANDBY)
        self.assertEqual(untagged_score["reason"], REASON_UNCALIBRATED)

        worker = rfmap_worker.RfmapInferenceWorker(out_dir=out_dir)
        state_untagged = worker.run_once(
            {
                b1: {"rssi_dbm": -52.0, "variance_dbm2": 0.0},
                b2: {"rssi_dbm": -60.0, "variance_dbm2": 0.0},
            },
            sample_ts=now,
            now=now,
        )
        self.assertEqual(state_untagged["overall_state"], STATE_STANDBY)
        self.assertEqual(state_untagged["reason"], REASON_UNCALIBRATED)
        g2_untagged = rfmap_gates.evaluate_gate_2(out_dir, now=now)
        self.assertEqual(g2_untagged["status"], "FAIL")
        self.assertEqual(g2_untagged["calibrated_rooms"], 0)

        res_q_untagged = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=cal_path,
            frames=[{"bssids": {b1: -60.0, b2: -60.0}} for _ in range(5)],
        )
        self.assertEqual(res_q_untagged["status"], "OK")
        self.assertEqual(res_q_untagged["recomputed_rooms"], [])
        self.assertEqual(res_q_untagged["invalidated_rooms"], ["bedroom", "living_room"])
        new_epoch = res_q_untagged["quiet_baseline_epoch"]
        self.assertNotEqual(new_epoch, active_epoch)
        reloaded_untagged = RoomCalibrationStore(cal_path).load()
        assert reloaded_untagged is not None
        for rid in ("living_room", "bedroom"):
            prof = reloaded_untagged["rooms"][rid]
            self.assertFalse(prof["calibrated"])
            self.assertEqual(prof["baseline_epoch"], active_epoch)
            self.assertNotIn("tablet_anchor", prof)
            self.assertNotIn("ceiling_z_m", prof)

        # 2. On-disk edit to floorplan.tablet_anchor -> scorer STANDBY & Gate 2 FAIL
        edited_anchor_cal = json.loads(json.dumps(cal))
        edited_anchor_cal["floorplan"]["tablet_anchor"] = {"x": 3.5, "y": 5.0, "z": 0.9}
        RoomCalibrationStore(cal_path).save(edited_anchor_cal)

        worker = rfmap_worker.RfmapInferenceWorker(out_dir=out_dir)
        state_anchor = worker.run_once(
            {
                b1: {"rssi_dbm": -52.0, "variance_dbm2": 0.0},
                b2: {"rssi_dbm": -60.0, "variance_dbm2": 0.0},
            },
            sample_ts=now,
            now=now,
        )
        self.assertEqual(state_anchor["overall_state"], STATE_STANDBY)
        self.assertEqual(state_anchor["reason"], REASON_UNCALIBRATED)
        g2_anchor = rfmap_gates.evaluate_gate_2(out_dir, now=now)
        self.assertEqual(g2_anchor["status"], "FAIL")
        self.assertEqual(g2_anchor["calibrated_rooms"], 0)

        # 3. On-disk edit to floorplan.meta.ceiling_z_m -> scorer STANDBY & Gate 2 FAIL
        edited_ceiling_cal = json.loads(json.dumps(cal))
        edited_ceiling_cal["floorplan"]["meta"]["ceiling_z_m"] = 3.2
        RoomCalibrationStore(cal_path).save(edited_ceiling_cal)

        state_ceiling = worker.run_once(
            {
                b1: {"rssi_dbm": -52.0, "variance_dbm2": 0.0},
                b2: {"rssi_dbm": -60.0, "variance_dbm2": 0.0},
            },
            sample_ts=now,
            now=now,
        )
        self.assertEqual(state_ceiling["overall_state"], STATE_STANDBY)
        self.assertEqual(state_ceiling["reason"], REASON_UNCALIBRATED)
        g2_ceiling = rfmap_gates.evaluate_gate_2(out_dir, now=now)
        self.assertEqual(g2_ceiling["status"], "FAIL")
        self.assertEqual(g2_ceiling["calibrated_rooms"], 0)

        # 4. Malformed room-level boolean/non-finite geometry -> scorer STANDBY & Gate 2 FAIL
        malformed_cal = json.loads(json.dumps(cal))
        malformed_cal["rooms"]["living_room"]["tablet_anchor"] = {
            "x": True,
            "y": 5.5,
            "z": 0.9,
        }
        malformed_cal["rooms"]["bedroom"]["ceiling_z_m"] = False
        RoomCalibrationStore(cal_path).save(malformed_cal)

        state_malformed = worker.run_once(
            {
                b1: {"rssi_dbm": -52.0, "variance_dbm2": 0.0},
                b2: {"rssi_dbm": -60.0, "variance_dbm2": 0.0},
            },
            sample_ts=now,
            now=now,
        )
        self.assertEqual(state_malformed["overall_state"], STATE_STANDBY)
        self.assertEqual(state_malformed["reason"], REASON_UNCALIBRATED)
        g2_malformed = rfmap_gates.evaluate_gate_2(out_dir, now=now)
        self.assertEqual(g2_malformed["status"], "FAIL")
        self.assertEqual(g2_malformed["calibrated_rooms"], 0)

        # Direct in-memory NaN room geometry -> RoomOccupancyScorer falls back to STANDBY
        nan_cal = json.loads(json.dumps(cal))
        nan_cal["rooms"]["living_room"]["tablet_anchor"]["x"] = float("nan")
        nan_cal["rooms"]["bedroom"]["ceiling_z_m"] = float("inf")
        nan_scorer = RoomOccupancyScorer(calibration=nan_cal)
        nan_state = nan_scorer.score(
            {
                b1: {"rssi_dbm": -52.0, "variance_dbm2": 0.0},
                b2: {"rssi_dbm": -60.0, "variance_dbm2": 0.0},
            },
            sample_ts=now,
            now=now,
        )
        self.assertEqual(nan_state["overall_state"], STATE_STANDBY)
        self.assertEqual(nan_state["reason"], REASON_UNCALIBRATED)

    def test_gate_2_and_scorer_floorplan_resolution_parity(self) -> None:
        """Gate 2 and RoomOccupancyScorer share identical floorplan resolution rules."""
        b1 = "aa:bb:cc:dd:ee:41"
        b2 = "aa:bb:cc:dd:ee:42"
        now = 1700002000.0
        live_obs = {
            b1: {"rssi_dbm": -52.0, "variance_dbm2": 0.0},
            b2: {"rssi_dbm": -60.0, "variance_dbm2": 0.0},
        }
        default_fp = FloorplanConfig.default()
        default_anchor = default_fp.tablet_anchor.to_dict()
        self.assertEqual(
            (default_anchor["x"], default_anchor["y"], default_anchor["z"]),
            DEFAULT_TABLET_ANCHOR_M,
        )
        self.assertAlmostEqual(default_fp.ceiling_z_m, DEFAULT_CEILING_Z_M, places=6)

        # 1. Direct resolver unit checks
        fp_none, ok_none = resolve_calibration_floorplan(None)
        self.assertTrue(ok_none)
        self.assertEqual(fp_none.tablet_anchor.to_dict(), default_anchor)
        self.assertAlmostEqual(fp_none.ceiling_z_m, DEFAULT_CEILING_Z_M, places=6)

        fp_absent, ok_absent = resolve_calibration_floorplan({"rooms": {}})
        self.assertTrue(ok_absent)
        self.assertEqual(fp_absent.tablet_anchor.to_dict(), default_anchor)
        self.assertAlmostEqual(fp_absent.ceiling_z_m, DEFAULT_CEILING_Z_M, places=6)

        fp_no_anchor, ok_no_anchor = resolve_calibration_floorplan(
            {"floorplan": {"meta": {"ceiling_z_m": 2.9}}}
        )
        self.assertTrue(ok_no_anchor)
        self.assertEqual(fp_no_anchor.tablet_anchor.to_dict(), default_anchor)
        self.assertAlmostEqual(fp_no_anchor.ceiling_z_m, 2.9, places=6)

        fp_no_ceiling, ok_no_ceiling = resolve_calibration_floorplan(
            {"floorplan": {"tablet_anchor": {"x": 1.0, "y": 2.0, "z": 1.1}, "meta": {}}}
        )
        self.assertTrue(ok_no_ceiling)
        self.assertEqual(
            fp_no_ceiling.tablet_anchor.to_dict(), {"x": 1.0, "y": 2.0, "z": 1.1}
        )
        self.assertAlmostEqual(fp_no_ceiling.ceiling_z_m, DEFAULT_CEILING_Z_M, places=6)

        # Build a valid baseline calibration tagged with default floorplan geometry
        seed_dir = self.tmpdir / "fp_parity_seed"
        seed_dir.mkdir()
        seed_cal_path = seed_dir / "room_calibration.json"
        rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=seed_cal_path,
            frames=[{"bssids": {b1: -60.0, b2: -60.0}} for _ in range(5)],
            tablet_anchor=DEFAULT_TABLET_ANCHOR_M,
            ceiling_z_m=DEFAULT_CEILING_Z_M,
        )
        rfmap_calibrate.run_calibration(
            mode="room",
            room_id="living_room",
            calibration_path=seed_cal_path,
            frames=[{"bssids": {b1: -52.0, b2: -60.0}} for _ in range(5)],
            tablet_anchor=DEFAULT_TABLET_ANCHOR_M,
            ceiling_z_m=DEFAULT_CEILING_Z_M,
        )
        base_cal = RoomCalibrationStore(seed_cal_path).load()
        assert base_cal is not None
        # Generate a valid live occupancy_state.json for living_room
        seed_worker = rfmap_worker.RfmapInferenceWorker(out_dir=seed_dir)
        valid_state = seed_worker.run_once(live_obs, sample_ts=now, now=now)
        self.assertEqual(valid_state["overall_state"], STATE_OCCUPIED)
        self.assertEqual(valid_state["reason"], REASON_OK)

        def _make_variants(cal_template: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
            missing_fp = json.loads(json.dumps(cal_template))
            missing_fp.pop("floorplan", None)

            missing_anchor = json.loads(json.dumps(cal_template))
            missing_anchor["floorplan"].pop("tablet_anchor", None)

            missing_ceiling = json.loads(json.dumps(cal_template))
            missing_ceiling["floorplan"]["meta"].pop("ceiling_z_m", None)

            return {
                "missing_floorplan": missing_fp,
                "missing_tablet_anchor": missing_anchor,
                "missing_ceiling_z_m": missing_ceiling,
            }

        # 2. Untagged room profiles with omitted floorplan or omitted sub-keys:
        #    Scorer must return STANDBY/UNCALIBRATED and Gate 2 must FAIL with calibrated_rooms=0
        #    both without and with occupancy_state.json.
        untagged_template = json.loads(json.dumps(base_cal))
        untagged_template["rooms"]["living_room"].pop("tablet_anchor", None)
        untagged_template["rooms"]["living_room"].pop("ceiling_z_m", None)
        for case_name, cal_payload in _make_variants(untagged_template).items():
            with self.subTest(untagged_case=case_name):
                scorer = RoomOccupancyScorer(calibration=cal_payload)
                score_res = scorer.score(live_obs, sample_ts=now, now=now)
                self.assertEqual(score_res["overall_state"], STATE_STANDBY)
                self.assertEqual(score_res["reason"], REASON_UNCALIBRATED)

                case_dir = self.tmpdir / f"fp_untagged_{case_name}"
                case_dir.mkdir()
                RoomCalibrationStore(case_dir / "room_calibration.json").save(cal_payload)

                # Without occupancy_state.json
                g2_no_state = rfmap_gates.evaluate_gate_2(case_dir, now=now)
                self.assertEqual(g2_no_state["status"], "FAIL")
                self.assertEqual(g2_no_state["calibrated_rooms"], 0)

                # With a previously valid occupancy_state.json (must not false-PASS)
                write_json_atomic(case_dir / "occupancy_state.json", valid_state)
                g2_with_state = rfmap_gates.evaluate_gate_2(case_dir, now=now)
                self.assertEqual(g2_with_state["status"], "FAIL")
                self.assertEqual(g2_with_state["calibrated_rooms"], 0)

        # 3. Default-geometry tagged room profiles with omitted floorplan or omitted sub-keys:
        #    Both RoomOccupancyScorer and Gate 2 must accept the calibrated room.
        for case_name, cal_payload in _make_variants(base_cal).items():
            with self.subTest(default_tagged_case=case_name):
                scorer = RoomOccupancyScorer(calibration=cal_payload)
                score_res = scorer.score(live_obs, sample_ts=now, now=now)
                self.assertEqual(score_res["overall_state"], STATE_OCCUPIED)
                self.assertEqual(score_res["reason"], REASON_OK)
                self.assertEqual(score_res["active_room"], "living_room")

                case_dir = self.tmpdir / f"fp_default_tagged_{case_name}"
                case_dir.mkdir()
                RoomCalibrationStore(case_dir / "room_calibration.json").save(cal_payload)

                # Without occupancy_state.json -> PENDING with 1 calibrated room
                g2_pending = rfmap_gates.evaluate_gate_2(case_dir, now=now)
                self.assertEqual(g2_pending["status"], "PENDING")
                self.assertEqual(g2_pending["calibrated_rooms"], 1)

                # With worker-produced occupancy_state.json -> PASS with 1 calibrated room
                worker = rfmap_worker.RfmapInferenceWorker(out_dir=case_dir)
                w_state = worker.run_once(live_obs, sample_ts=now, now=now)
                self.assertEqual(w_state["overall_state"], STATE_OCCUPIED)
                self.assertEqual(w_state["reason"], REASON_OK)
                g2_pass = rfmap_gates.evaluate_gate_2(case_dir, now=now)
                self.assertEqual(g2_pass["status"], "PASS")
                self.assertEqual(g2_pass["calibrated_rooms"], 1)

        # 4. Invalid / malformed floorplan payloads (non-mapping or failing FloorplanConfig.from_dict):
        #    Both RoomOccupancyScorer and Gate 2 must fail closed with 0 calibrated rooms
        #    and Gate 2 must include an explicit invalid-floorplan failure message.
        invalid_floorplans: Dict[str, Any] = {
            "none": None,
            "string": "not-a-floorplan",
            "list": [],
            "int": 42,
            "bad_ceiling": {"meta": {"ceiling_z_m": -1.0}},
            "bad_meta_type": {"meta": "invalid"},
            "bad_tablet_anchor": {
                "tablet_anchor": {"x": "bad", "y": 5.5, "z": 0.9},
            },
            "empty_rooms": {"rooms": []},
        }
        for bad_name, bad_fp in invalid_floorplans.items():
            with self.subTest(invalid_floorplan=bad_name):
                bad_cal = json.loads(json.dumps(base_cal))
                bad_cal["floorplan"] = bad_fp

                _, fp_valid = resolve_calibration_floorplan(bad_cal)
                self.assertFalse(fp_valid)

                scorer = RoomOccupancyScorer(calibration=bad_cal)
                score_res = scorer.score(live_obs, sample_ts=now, now=now)
                self.assertEqual(score_res["overall_state"], STATE_STANDBY)
                self.assertEqual(score_res["reason"], REASON_UNCALIBRATED)

                case_dir = self.tmpdir / f"fp_invalid_{bad_name}"
                case_dir.mkdir()
                RoomCalibrationStore(case_dir / "room_calibration.json").save(bad_cal)

                # Without occupancy_state.json
                g2_no_state = rfmap_gates.evaluate_gate_2(case_dir, now=now)
                self.assertEqual(g2_no_state["status"], "FAIL")
                self.assertEqual(g2_no_state["calibrated_rooms"], 0)
                self.assertIn("invalid floorplan", g2_no_state["reason"])

                # With a previously valid occupancy_state.json
                write_json_atomic(case_dir / "occupancy_state.json", valid_state)
                g2_with_state = rfmap_gates.evaluate_gate_2(case_dir, now=now)
                self.assertEqual(g2_with_state["status"], "FAIL")
                self.assertEqual(g2_with_state["calibrated_rooms"], 0)
                self.assertIn("invalid floorplan", g2_with_state["reason"])

    def test_gate_2_and_validate_occupancy_state_custom_room_id_floorplan(self) -> None:
        now = 1_710_000_200.0
        custom_fp_dict: Dict[str, Any] = {
            "meta": {
                "name": "Studio",
                "planRev": 2,
                "grid": 100,
                "units_per_meter": 100.0,
                "ceiling_z_m": 2.6,
            },
            "tablet_anchor": {"x": 2.0, "y": 2.0, "z": 1.0},
            "rooms": [
                {
                    "id": "studio_main",
                    "name": "Studio Main",
                    "p": [[0, 0], [500, 0], [500, 400], [0, 400]],
                },
                {
                    "id": "studio_bath",
                    "name": "Studio Bath",
                    "p": [[500, 0], [750, 0], [750, 400], [500, 400]],
                },
            ],
        }
        custom_fp = FloorplanConfig.from_dict(custom_fp_dict)
        self.assertEqual(custom_fp.room_ids, ("studio_main", "studio_bath"))

        bssids = ["aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"]
        quiet_frames = [
            {"bssids": {b: -60.0 + ((s % 3) - 1) * 0.25 for b in bssids}}
            for s in range(8)
        ]
        quiet = build_quiet_baseline(quiet_frames)
        anchor_dict = custom_fp.tablet_anchor.to_dict()

        def _make_room_frames(primary_idx: int) -> List[Dict[str, Any]]:
            frames: List[Dict[str, Any]] = []
            for s in range(8):
                obs: Dict[str, float] = {}
                for idx, b in enumerate(bssids):
                    if idx == primary_idx:
                        obs[b] = -60.0 - 8.5 + ((s % 2) * 2 - 1) * 1.5
                    else:
                        obs[b] = -60.0 + ((s % 3) - 1) * 0.25
                frames.append({"bssids": obs})
            return frames

        cal: Dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "floorplan": custom_fp.to_dict(),
            "quiet_baseline": quiet,
            "rooms": {
                "studio_main": build_room_profile(
                    "studio_main",
                    _make_room_frames(0),
                    quiet,
                    tablet_anchor=anchor_dict,
                    ceiling_z_m=custom_fp.ceiling_z_m,
                ),
                "studio_bath": build_room_profile(
                    "studio_bath",
                    _make_room_frames(1),
                    quiet,
                    tablet_anchor=anchor_dict,
                    ceiling_z_m=custom_fp.ceiling_z_m,
                ),
                # Stray default room entry outside custom_fp.room_ids must be ignored
                "living_room": build_room_profile(
                    "living_room",
                    _make_room_frames(0),
                    quiet,
                    tablet_anchor=anchor_dict,
                    ceiling_z_m=custom_fp.ceiling_z_m,
                ),
            },
        }

        case_dir = self.tmpdir / "g2_custom_room_ids"
        case_dir.mkdir()
        RoomCalibrationStore(case_dir / "room_calibration.json").save(cal)

        # 1. Without occupancy_state.json -> PENDING with 2/2 rooms
        g2_pending = rfmap_gates.evaluate_gate_2(case_dir, now=now)
        self.assertEqual(g2_pending["status"], "PENDING", g2_pending)
        self.assertEqual(g2_pending["calibrated_rooms"], 2)
        self.assertIn("2/2 rooms", g2_pending["reason"])

        # 2. Live state from RoomOccupancyScorer -> PASS with 2/2 rooms
        live_obs = {
            bssids[0]: {"rssi_dbm": -69.0, "variance_dbm2": 2.0},
            bssids[1]: {"rssi_dbm": -60.0, "variance_dbm2": 0.1},
        }
        scorer = RoomOccupancyScorer(calibration=cal)
        live_state = scorer.score(live_obs, sample_ts=now, now=now)
        self.assertEqual(live_state["overall_state"], STATE_OCCUPIED, live_state)
        self.assertEqual(live_state["active_room"], "studio_main")
        self.assertEqual(
            validate_occupancy_state(
                live_state,
                floorplan=custom_fp,
                calibrated_room_ids=custom_fp.room_ids,
            ),
            [],
        )

        write_json_atomic(case_dir / "occupancy_state.json", live_state)
        g2_pass = rfmap_gates.evaluate_gate_2(case_dir, now=now)
        self.assertEqual(g2_pass["status"], "PASS", g2_pass)
        self.assertEqual(g2_pass["calibrated_rooms"], 2)
        self.assertIn("2/2 rooms", g2_pass["reason"])

        # 3. Missing a custom room -> FAIL
        missing_room_state = json.loads(json.dumps(live_state))
        missing_room_state["rooms"] = [
            r for r in missing_room_state["rooms"] if r["room_id"] != "studio_bath"
        ]
        errs_missing = validate_occupancy_state(
            missing_room_state,
            floorplan=custom_fp,
            calibrated_room_ids=custom_fp.room_ids,
        )
        self.assertTrue(
            any("missing room_id" in e and "studio_bath" in e for e in errs_missing),
            errs_missing,
        )
        write_json_atomic(case_dir / "occupancy_state.json", missing_room_state)
        g2_missing = rfmap_gates.evaluate_gate_2(case_dir, now=now)
        self.assertEqual(g2_missing["status"], "FAIL", g2_missing)
        self.assertIn("missing room_id", g2_missing["reason"])
        self.assertIn("studio_bath", g2_missing["reason"])

        # 4. Unknown room (e.g., default living_room) -> FAIL
        unknown_room_state = json.loads(json.dumps(live_state))
        unknown_entry = json.loads(json.dumps(unknown_room_state["rooms"][0]))
        unknown_entry["room_id"] = "living_room"
        unknown_room_state["rooms"].append(unknown_entry)
        errs_unknown = validate_occupancy_state(
            unknown_room_state,
            floorplan=custom_fp,
            calibrated_room_ids=custom_fp.room_ids,
        )
        self.assertTrue(
            any("unknown room_id" in e and "living_room" in e for e in errs_unknown),
            errs_unknown,
        )
        write_json_atomic(case_dir / "occupancy_state.json", unknown_room_state)
        g2_unknown = rfmap_gates.evaluate_gate_2(case_dir, now=now)
        self.assertEqual(g2_unknown["status"], "FAIL", g2_unknown)
        self.assertIn("unknown room_id", g2_unknown["reason"])
        self.assertIn("living_room", g2_unknown["reason"])

        # 5. Non-list rooms reports expected count from floorplan (or ROOM_IDS when omitted)
        bad_rooms_state = json.loads(json.dumps(live_state))
        bad_rooms_state["rooms"] = "not-a-list"
        errs_custom_count = validate_occupancy_state(
            bad_rooms_state,
            floorplan=custom_fp,
            calibrated_room_ids=custom_fp.room_ids,
        )
        self.assertTrue(
            any("all 2 rooms" in e for e in errs_custom_count),
            errs_custom_count,
        )
        errs_default_count = validate_occupancy_state(
            bad_rooms_state,
            floorplan=None,
            calibrated_room_ids=custom_fp.room_ids,
        )
        self.assertTrue(
            any(f"all {len(ROOM_IDS)} rooms" in e for e in errs_default_count),
            errs_default_count,
        )

    def test_gate_2_subset_floorplan_dynamic_room_count(self) -> None:
        now = 1_710_000_300.0
        subset_rooms = [
            r for r in DEFAULT_AMAP_ROOMS if r["id"] in ("living_room", "kitchen")
        ]
        self.assertEqual(len(subset_rooms), 2)
        subset_fp = FloorplanConfig.from_dict(
            {
                "meta": {
                    "name": "TwoRoomSubset",
                    "planRev": 1,
                    "grid": 100,
                    "units_per_meter": 100.0,
                    "ceiling_z_m": 2.7,
                },
                "tablet_anchor": {"x": 8.5, "y": 5.5, "z": 0.9},
                "rooms": subset_rooms,
            }
        )

        bssids = ["aa:bb:cc:dd:ee:11", "aa:bb:cc:dd:ee:12"]
        quiet_frames = [
            {"bssids": {b: -58.0 + ((s % 3) - 1) * 0.25 for b in bssids}}
            for s in range(8)
        ]
        quiet = build_quiet_baseline(quiet_frames)
        living_frames = [
            {
                "bssids": {
                    bssids[0]: -66.0 + ((s % 2) * 2 - 1) * 1.5,
                    bssids[1]: -58.0 + ((s % 3) - 1) * 0.25,
                }
            }
            for s in range(8)
        ]
        cal: Dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "floorplan": subset_fp.to_dict(),
            "quiet_baseline": quiet,
            "rooms": {
                "living_room": build_room_profile(
                    "living_room",
                    living_frames,
                    quiet,
                    tablet_anchor=subset_fp.tablet_anchor.to_dict(),
                    ceiling_z_m=subset_fp.ceiling_z_m,
                ),
            },
        }

        case_dir = self.tmpdir / "g2_subset_floorplan"
        case_dir.mkdir()
        RoomCalibrationStore(case_dir / "room_calibration.json").save(cal)

        # PENDING without occupancy_state.json shows 1/2 rooms
        g2_pending = rfmap_gates.evaluate_gate_2(case_dir, now=now)
        self.assertEqual(g2_pending["status"], "PENDING", g2_pending)
        self.assertEqual(g2_pending["calibrated_rooms"], 1)
        self.assertIn("1/2 rooms", g2_pending["reason"])
        self.assertNotIn("/8 rooms", g2_pending["reason"])

        # PASS with live occupancy_state.json shows 1/2 rooms
        live_obs = {
            bssids[0]: {"rssi_dbm": -66.5, "variance_dbm2": 2.0},
            bssids[1]: {"rssi_dbm": -58.0, "variance_dbm2": 0.1},
        }
        scorer = RoomOccupancyScorer(calibration=cal)
        live_state = scorer.score(live_obs, sample_ts=now, now=now)
        self.assertEqual(live_state["overall_state"], STATE_OCCUPIED, live_state)
        self.assertEqual(live_state["active_room"], "living_room")

        write_json_atomic(case_dir / "occupancy_state.json", live_state)
        g2_pass = rfmap_gates.evaluate_gate_2(case_dir, now=now)
        self.assertEqual(g2_pass["status"], "PASS", g2_pass)
        self.assertEqual(g2_pass["calibrated_rooms"], 1)
        self.assertIn("1/2 rooms", g2_pass["reason"])
        self.assertNotIn("/8 rooms", g2_pass["reason"])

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
    """Deterministic injectable stub matching WpaSignalClient's public interface.

    Models asynchronous ``SCAN`` completion delay and unchanged cached
    ``SCAN_RESULTS`` between completed scans.
    """

    def __init__(
        self,
        *,
        scan_results: Optional[List[Tuple[Optional[List[Dict[str, Any]]], Optional[str]]]] = None,
        initial_scan_results: Optional[Tuple[Optional[List[Dict[str, Any]]], Optional[str]]] = None,
        trigger_responses: Optional[List[Tuple[bool, Optional[str]]]] = None,
        scan_delay_s: float = 0.0,
        monotonic_fn: Callable[[], float] = time.monotonic,
        raise_on_query: Optional[Exception] = None,
    ) -> None:
        self._scan_results = list(scan_results or [])
        self._initial_scan_results = initial_scan_results
        self._trigger_responses = list(trigger_responses or [])
        self._scan_delay_s = float(scan_delay_s)
        self._monotonic = monotonic_fn
        self._raise_on_query = raise_on_query
        self._completed_scans = 0
        self._pending_complete_mono: Optional[float] = None
        self.trigger_calls = 0
        self.query_calls = 0
        self.close_calls = 0
        self.call_order: List[str] = []

    def _advance_pending(self, now_mono: float) -> None:
        if (
            self._pending_complete_mono is not None
            and now_mono >= self._pending_complete_mono
        ):
            self._completed_scans += 1
            self._pending_complete_mono = None

    def trigger_scan(self) -> Tuple[bool, Optional[str]]:
        now_mono = float(self._monotonic())
        self._advance_pending(now_mono)
        self.trigger_calls += 1
        self.call_order.append("trigger_scan")
        if self._trigger_responses:
            idx = min(self.trigger_calls - 1, len(self._trigger_responses) - 1)
            ok, err = self._trigger_responses[idx]
        else:
            ok, err = True, None
        if ok and err is None and self._pending_complete_mono is None:
            if self._scan_delay_s <= 0.0:
                self._completed_scans += 1
            else:
                self._pending_complete_mono = now_mono + self._scan_delay_s
        return ok, err

    def query_scan_results(self) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
        now_mono = float(self._monotonic())
        self._advance_pending(now_mono)
        self.query_calls += 1
        self.call_order.append("query_scan_results")
        if self._raise_on_query is not None:
            raise self._raise_on_query
        if self._completed_scans == 0:
            if self._initial_scan_results is not None:
                return self._initial_scan_results
            return [], None
        if not self._scan_results:
            return [], None
        idx = min(self._completed_scans - 1, len(self._scan_results) - 1)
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
        sleeps: List[float] = []

        def _fake_sleep(sec: float) -> None:
            sleeps.append(sec)
            mono[0] += sec
            wall[0] += sec

        stub = _StubWpaSignalClient(
            initial_scan_results=([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -90.0}], None),
            scan_results=[
                ([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -60.0}], None),
                ([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -56.0}], None),
                ([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -64.0}], None),
            ],
            scan_delay_s=1.0,
            monotonic_fn=lambda: mono[0],
        )

        with rfmap_live_wpa.LiveWpaSampler(
            client=stub,
            min_scan_interval_s=2.0,
            scan_settle_s=1.5,
            monotonic_fn=lambda: mono[0],
            time_fn=lambda: wall[0],
            sleep_fn=_fake_sleep,
        ) as sampler:
            # First sample triggers SCAN, waits scan_settle_s, then queries fresh SCAN_RESULTS
            obs1, ts1 = sampler()
            self.assertIsNotNone(obs1)
            assert obs1 is not None
            self.assertEqual(ts1, wall[0])
            self.assertEqual(sleeps, [1.5])
            self.assertEqual(stub.trigger_calls, 1)
            self.assertEqual(stub.query_calls, 1)
            self.assertEqual(stub.call_order[:2], ["trigger_scan", "query_scan_results"])
            self.assertAlmostEqual(obs1["aa:bb:cc:dd:ee:01"]["rssi_dbm"], -60.0, places=4)
            self.assertEqual(obs1["aa:bb:cc:dd:ee:01"]["variance_dbm2"], 0.0)

            # Second sample within min_scan_interval_s skips SCAN and does NOT ingest cached rows
            mono[0] += 0.25
            wall[0] += 0.25
            obs2, ts2 = sampler()
            self.assertIsNotNone(obs2)
            assert obs2 is not None
            self.assertEqual(ts2, ts1)
            self.assertEqual(stub.trigger_calls, 1)
            self.assertEqual(stub.query_calls, 1)
            self.assertEqual(len(sampler._windows["aa:bb:cc:dd:ee:01"]), 1)
            self.assertAlmostEqual(obs2["aa:bb:cc:dd:ee:01"]["rssi_dbm"], -60.0, places=4)
            self.assertEqual(obs2["aa:bb:cc:dd:ee:01"]["variance_dbm2"], 0.0)

            # Third sample after min_scan_interval_s triggers SCAN again and updates window
            mono[0] += 2.0
            wall[0] += 2.0
            obs3, ts3 = sampler()
            self.assertIsNotNone(obs3)
            assert obs3 is not None
            self.assertEqual(ts3, wall[0])
            self.assertGreater(ts3, ts1)
            self.assertEqual(stub.trigger_calls, 2)
            self.assertEqual(stub.query_calls, 2)
            self.assertEqual(len(sampler._windows["aa:bb:cc:dd:ee:01"]), 2)
            self.assertAlmostEqual(obs3["aa:bb:cc:dd:ee:01"]["rssi_dbm"], -58.0, places=4)
            self.assertAlmostEqual(obs3["aa:bb:cc:dd:ee:01"]["variance_dbm2"], 4.0, places=4)
        self.assertEqual(stub.close_calls, 1)

        # Fatal WPA errors map to missing RF input -> STANDBY (NO_RF_INPUT)
        fp, cal, _bssids = _build_synthetic_8room_fixture(with_ap_anchors=False)
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        for fatal_err in ("WPA_SOCKET_MOUNT_MISSING", "WPA_CTRL_UNRESPONSIVE", "WPA_CTRL_TRUNCATED"):
            err_stub = _StubWpaSignalClient(
                trigger_responses=[(False, fatal_err)],
                scan_results=[([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -55.0}], None)],
            )
            with rfmap_live_wpa.LiveWpaSampler(
                client=err_stub,
                scan_settle_s=0.0,
            ) as err_sampler:
                obs, sample_ts = err_sampler()
                self.assertIsNone(obs)
                self.assertIsNone(sample_ts)
                self.assertEqual(err_sampler.last_error, fatal_err)
                self.assertEqual(err_stub.query_calls, 0)
                scored = scorer.score(obs, sample_ts=sample_ts, now=wall[0])
                self.assertEqual(scored["overall_state"], STATE_STANDBY)
                self.assertEqual(scored["reason"], REASON_NO_RF_INPUT)
            self.assertEqual(err_stub.close_calls, 1)

    def test_scan_results_truncation_fails_closed_to_standby_without_stale_cache(self) -> None:
        fp, cal, _bssids = _build_synthetic_8room_fixture(with_ap_anchors=False)
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        mono = [100.0]
        wall = [1_750_000_000.0]

        # 1. Stub client: first scan succeeds and populates cache, second scan truncates -> must NOT return stale cache
        stub = _StubWpaSignalClient(
            scan_results=[
                ([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -55.0}], None),
                (None, "WPA_CTRL_TRUNCATED"),
                (None, "WPA_CTRL_TRUNCATED"),
            ]
        )
        with rfmap_live_wpa.LiveWpaSampler(
            client=stub,
            min_scan_interval_s=2.0,
            scan_settle_s=0.0,
            monotonic_fn=lambda: mono[0],
            time_fn=lambda: wall[0],
        ) as sampler:
            obs1, ts1 = sampler.sample_observations()
            self.assertIsNotNone(obs1)
            self.assertEqual(ts1, wall[0])

            mono[0] += 2.0
            wall[0] += 2.0
            rows, err, fresh = sampler.fetch_scan_rows()
            self.assertIsNone(rows)
            self.assertEqual(err, "WPA_CTRL_TRUNCATED")
            self.assertFalse(fresh)
            self.assertEqual(sampler.last_error, "WPA_CTRL_TRUNCATED")

            mono[0] += 2.0
            wall[0] += 2.0
            obs2, ts2 = sampler.sample_observations()
            self.assertIsNone(obs2)
            self.assertIsNone(ts2)
            self.assertEqual(sampler.last_error, "WPA_CTRL_TRUNCATED")

            scored = scorer.score(obs2, sample_ts=ts2, now=wall[0])
            self.assertEqual(scored["overall_state"], STATE_STANDBY)
            self.assertEqual(scored["reason"], REASON_NO_RF_INPUT)

        # 2. collect_live_wpa_frames breaks immediately on WPA_CTRL_TRUNCATED
        cal_stub = _StubWpaSignalClient(
            scan_results=[
                (None, "WPA_CTRL_TRUNCATED"),
                ([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -55.0}], None),
            ]
        )
        frames = rfmap_calibrate.collect_live_wpa_frames(
            samples=3,
            interval_s=0.0,
            min_scan_interval_s=0.0,
            scan_settle_s=0.0,
            wpa_client=cal_stub,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(frames, [])
        self.assertEqual(cal_stub.query_calls, 1)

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
            scan_settle_s=0.0,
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

    def test_default_max_tracked_bssids_is_256(self) -> None:
        self.assertEqual(rfmap_live_wpa.DEFAULT_MAX_TRACKED_BSSIDS, 256)
        stub = _StubWpaSignalClient()
        with rfmap_live_wpa.LiveWpaSampler(client=stub) as sampler:
            self.assertEqual(sampler.max_tracked_bssids, 256)

    def test_dense_scans_preserve_strong_home_ap_variance(self) -> None:
        home_bssid = "00:00:00:00:00:01"
        for total_aps in (75, 130):
            with self.subTest(total_aps=total_aps):
                mono = [100.0]
                wall = [1_750_000_000.0]
                scan_results = []
                for scan_idx in range(10):
                    home_rssi = -45.0 if scan_idx % 2 == 0 else -55.0
                    # Place strong home AP first so insertion-order eviction would drop it
                    rows = [{"bssid": home_bssid, "rssi_dbm": home_rssi}]
                    for i in range(1, total_aps):
                        bssid = f"aa:bb:cc:dd:{(i >> 8) & 0xFF:02x}:{i & 0xFF:02x}"
                        neighbor_rssi = -70.0 - float(i % 25)
                        rows.append({"bssid": bssid, "rssi_dbm": neighbor_rssi})
                    scan_results.append((rows, None))

                stub = _StubWpaSignalClient(scan_results=scan_results)
                with rfmap_live_wpa.LiveWpaSampler(
                    client=stub,
                    min_scan_interval_s=0.0,
                    scan_settle_s=0.0,
                    max_tracked_bssids=64,
                    monotonic_fn=lambda: mono[0],
                    time_fn=lambda: wall[0],
                ) as sampler:
                    variances = []
                    for scan_idx in range(10):
                        obs, _ = sampler()
                        assert obs is not None
                        self.assertLessEqual(len(sampler._windows), 64)
                        self.assertIn(home_bssid, sampler._windows)
                        variances.append(obs[home_bssid]["variance_dbm2"])
                        mono[0] += 2.0
                        wall[0] += 2.0

                    # Scan 0 has 1 sample (ZERO-MOCK: variance 0.0); scans 1..9 must stay non-zero
                    self.assertEqual(variances[0], 0.0)
                    for scan_idx in range(1, 10):
                        self.assertGreater(variances[scan_idx], 0.0)
                    self.assertAlmostEqual(variances[-1], 25.0, places=4)

    def test_prune_windows_tie_breakers_sample_count_and_bssid(self) -> None:
        mono = [10.0]
        wall = [1_750_000_000.0]
        # Scan 1: establish ee:02; Scan 2: ee:02 (2 samples) vs ee:01 & ee:03 (1 sample) at same RSSI.
        # Cap=2 must keep ee:02 (higher sample count) and ee:03 (higher BSSID string than ee:01),
        # even when row order is reversed on Scan 3.
        stub = _StubWpaSignalClient(
            scan_results=[
                ([{"bssid": "aa:bb:cc:dd:ee:02", "rssi_dbm": -65.0}], None),
                ([
                    {"bssid": "aa:bb:cc:dd:ee:03", "rssi_dbm": -65.0},
                    {"bssid": "aa:bb:cc:dd:ee:02", "rssi_dbm": -65.0},
                    {"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -65.0},
                ], None),
                ([
                    {"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -65.0},
                    {"bssid": "aa:bb:cc:dd:ee:02", "rssi_dbm": -65.0},
                    {"bssid": "aa:bb:cc:dd:ee:03", "rssi_dbm": -65.0},
                ], None),
            ]
        )
        with rfmap_live_wpa.LiveWpaSampler(
            client=stub,
            min_scan_interval_s=0.0,
            scan_settle_s=0.0,
            max_tracked_bssids=2,
            monotonic_fn=lambda: mono[0],
            time_fn=lambda: wall[0],
        ) as sampler:
            sampler()
            mono[0] += 1.0
            sampler()
            self.assertEqual(
                set(sampler._windows.keys()),
                {"aa:bb:cc:dd:ee:02", "aa:bb:cc:dd:ee:03"},
            )
            mono[0] += 1.0
            sampler()
            self.assertEqual(
                set(sampler._windows.keys()),
                {"aa:bb:cc:dd:ee:02", "aa:bb:cc:dd:ee:03"},
            )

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

        mono = [100.0]
        wall = [time.time() - 10.0]

        def _fake_sleep(sec: float) -> None:
            mono[0] += sec
            wall[0] += sec

        stub = _StubWpaSignalClient(
            initial_scan_results=(
                [{"bssid": b_live, "rssi_dbm": -60.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}],
                None,
            ),
            scan_results=[
                ([{"bssid": b_live, "rssi_dbm": -64.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
                ([{"bssid": b_live, "rssi_dbm": -56.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
                ([{"bssid": b_live, "rssi_dbm": -60.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
            ],
            scan_delay_s=1.0,
            monotonic_fn=lambda: mono[0],
        )

        def _fake_factory(**kwargs: Any) -> rfmap_live_wpa.LiveWpaSampler:
            return rfmap_live_wpa.LiveWpaSampler(
                client=stub,
                min_scan_interval_s=kwargs.get(
                    "min_scan_interval_s", rfmap_live_wpa.DEFAULT_MIN_SCAN_INTERVAL_S
                ),
                scan_settle_s=kwargs.get(
                    "scan_settle_s", rfmap_live_wpa.DEFAULT_SCAN_SETTLE_S
                ),
                window_max_samples=kwargs.get("window_max_samples", 10),
                window_max_age_s=kwargs.get("window_max_age_s", 30.0),
                monotonic_fn=lambda: mono[0],
                time_fn=lambda: wall[0],
                sleep_fn=_fake_sleep,
            )

        # Default --once flags (no --once-interval-s override) trigger 3 fresh scans
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
             mock.patch.object(rfmap_worker, "_make_live_wpa_sampler", side_effect=_fake_factory), \
             contextlib.redirect_stdout(buf):
            rc = rfmap_worker.main(
                [
                    "--out-dir",
                    str(out_dir),
                    "--once",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["overall_state"], STATE_OCCUPIED)
        self.assertEqual(payload["active_room"], "living_room")
        self.assertGreater(payload["perturbation_energy"], 1.0)
        self.assertEqual(stub.trigger_calls, 3)
        self.assertEqual(stub.query_calls, 3)
        self.assertEqual(stub.close_calls, 1)

        # Even if --once-interval-s 0.0 is passed, sample_burst waits at least min_scan_interval_s
        mono2 = [200.0]
        wall2 = [time.time() - 10.0]

        def _fake_sleep2(sec: float) -> None:
            mono2[0] += sec
            wall2[0] += sec

        stub2 = _StubWpaSignalClient(
            scan_results=[
                ([{"bssid": b_live, "rssi_dbm": -64.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
                ([{"bssid": b_live, "rssi_dbm": -56.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
                ([{"bssid": b_live, "rssi_dbm": -60.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
            ],
            scan_delay_s=1.0,
            monotonic_fn=lambda: mono2[0],
        )

        def _fake_factory2(**kwargs: Any) -> rfmap_live_wpa.LiveWpaSampler:
            return rfmap_live_wpa.LiveWpaSampler(
                client=stub2,
                min_scan_interval_s=kwargs.get(
                    "min_scan_interval_s", rfmap_live_wpa.DEFAULT_MIN_SCAN_INTERVAL_S
                ),
                scan_settle_s=kwargs.get(
                    "scan_settle_s", rfmap_live_wpa.DEFAULT_SCAN_SETTLE_S
                ),
                monotonic_fn=lambda: mono2[0],
                time_fn=lambda: wall2[0],
                sleep_fn=_fake_sleep2,
            )

        buf2 = io.StringIO()
        with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
             mock.patch.object(rfmap_worker, "_make_live_wpa_sampler", side_effect=_fake_factory2), \
             contextlib.redirect_stdout(buf2):
            rc2 = rfmap_worker.main(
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
        self.assertEqual(rc2, 0)
        payload2 = json.loads(buf2.getvalue())
        self.assertEqual(payload2["overall_state"], STATE_OCCUPIED)
        self.assertEqual(payload2["active_room"], "living_room")
        self.assertEqual(stub2.trigger_calls, 3)
        self.assertEqual(stub2.query_calls, 3)
        self.assertEqual(stub2.close_calls, 1)

    def test_calibration_deduplicates_skipped_and_failed_scans_and_aligns_default_interval(
        self,
    ) -> None:
        self.assertEqual(
            rfmap_live_wpa.DEFAULT_ONCE_INTERVAL_S,
            rfmap_live_wpa.DEFAULT_MIN_SCAN_INTERVAL_S,
        )

        # 1. When interval_s is shorter than min_scan_interval_s (interval_s=1.0,
        # scan_settle_s=0.5, min_scan_interval_s=2.0), collect_live_wpa_frames clamps
        # inter-sample delay to min_scan_interval_s so every requested poll triggers a
        # fresh scan without dropping frames or diluting walk-through variance (16.0 dB^2).
        mono = [100.0]
        wall = [1_750_000_000.0]
        sleeps: List[float] = []

        def _advance(sec: float) -> None:
            sleeps.append(sec)
            mono[0] += sec
            wall[0] += sec

        b_live = "aa:bb:cc:dd:ee:01"
        b_quiet = "aa:bb:cc:dd:ee:02"
        stub = _StubWpaSignalClient(
            scan_results=[
                ([{"bssid": b_live, "rssi_dbm": -64.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
                ([{"bssid": b_live, "rssi_dbm": -56.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
                ([{"bssid": b_live, "rssi_dbm": -64.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
                ([{"bssid": b_live, "rssi_dbm": -56.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
            ],
            scan_delay_s=0.4,
            monotonic_fn=lambda: mono[0],
        )
        frames = rfmap_calibrate.collect_live_wpa_frames(
            samples=4,
            interval_s=1.0,
            min_scan_interval_s=2.0,
            scan_settle_s=0.5,
            wpa_client=stub,
            monotonic_fn=lambda: mono[0],
            time_fn=lambda: wall[0],
            sleep_fn=_advance,
        )
        # All 4 requested polls trigger fresh scans with inter-sample sleeps clamped to 2.0s.
        self.assertEqual(len(frames), 4)
        self.assertEqual(stub.trigger_calls, 4)
        self.assertEqual(stub.query_calls, 4)
        self.assertEqual(sleeps, [0.5, 2.0, 0.5, 2.0, 0.5, 2.0, 0.5])
        rssis = [
            next(r["rssi_dbm"] for r in f["ambient_bssids"] if r["bssid"] == b_live)
            for f in frames
        ]
        self.assertEqual(rssis, [-64.0, -56.0, -64.0, -56.0])

        # 2. Default calibrate.py CLI uses DEFAULT_MIN_SCAN_INTERVAL_S (2.0s) and DEFAULT_SCAN_SETTLE_S
        captured_kwargs: Dict[str, Any] = {}

        def _capture_collect(**kwargs: Any) -> List[Dict[str, Any]]:
            captured_kwargs.update(kwargs)
            return [
                {"ts": 1.0 + i, "ambient_bssids": [{"bssid": b_live, "rssi_dbm": -60.0}]}
                for i in range(4)
            ]

        cal_dir = self.tmpdir / "cal_defaults"
        cal_dir.mkdir()
        with mock.patch.object(
            rfmap_calibrate, "collect_live_wpa_frames", side_effect=_capture_collect
        ):
            rc = rfmap_calibrate.main(["--mode", "quiet", "--out-dir", str(cal_dir), "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(
            captured_kwargs["interval_s"], rfmap_live_wpa.DEFAULT_MIN_SCAN_INTERVAL_S
        )
        self.assertEqual(
            captured_kwargs["scan_settle_s"], rfmap_live_wpa.DEFAULT_SCAN_SETTLE_S
        )

    def test_collect_live_wpa_frames_clamps_delay_under_rate_limit_and_recovers_from_nonfatal_error(
        self,
    ) -> None:
        mono = [100.0]
        wall = [1_750_000_000.0]
        sleeps: List[float] = []

        def _advance(sec: float) -> None:
            sleeps.append(sec)
            mono[0] += sec
            wall[0] += sec

        b_live = "aa:bb:cc:dd:ee:01"
        stub = _StubWpaSignalClient(
            scan_results=[
                ([{"bssid": b_live, "rssi_dbm": -60.0 - float(i)}], None)
                for i in range(6)
            ],
            scan_delay_s=1.0,
            monotonic_fn=lambda: mono[0],
        )
        # When min_scan_interval_s (5.0s) exceeds interval_s + scan_settle_s (2.0 + 1.5),
        # delay is clamped to 5.0s so all 6 requested fresh frames are collected.
        frames = rfmap_calibrate.collect_live_wpa_frames(
            samples=6,
            interval_s=2.0,
            min_scan_interval_s=5.0,
            scan_settle_s=1.5,
            wpa_client=stub,
            monotonic_fn=lambda: mono[0],
            time_fn=lambda: wall[0],
            sleep_fn=_advance,
        )
        self.assertEqual(len(frames), 6)
        self.assertEqual(stub.trigger_calls, 6)
        self.assertEqual(stub.query_calls, 6)
        self.assertEqual(stub.close_calls, 1)
        self.assertEqual(
            sleeps,
            [1.5, 5.0, 1.5, 5.0, 1.5, 5.0, 1.5, 5.0, 1.5, 5.0, 1.5],
        )

        # Transient non-fatal WPA_SCAN_FAIL continues looping and sleeping so later scans recover.
        mono2 = [200.0]
        wall2 = [1_750_000_100.0]
        sleeps2: List[float] = []

        def _advance2(sec: float) -> None:
            sleeps2.append(sec)
            mono2[0] += sec
            wall2[0] += sec

        transient_stub = _StubWpaSignalClient(
            trigger_responses=[
                (False, None),  # maps to non-fatal WPA_SCAN_FAIL
                (True, None),
                (True, None),
            ],
            scan_results=[
                ([{"bssid": b_live, "rssi_dbm": -58.0}], None),
                ([{"bssid": b_live, "rssi_dbm": -62.0}], None),
            ],
            scan_delay_s=0.5,
            monotonic_fn=lambda: mono2[0],
        )
        recovered_frames = rfmap_calibrate.collect_live_wpa_frames(
            samples=3,
            interval_s=1.0,
            min_scan_interval_s=2.0,
            scan_settle_s=0.5,
            wpa_client=transient_stub,
            monotonic_fn=lambda: mono2[0],
            time_fn=lambda: wall2[0],
            sleep_fn=_advance2,
        )
        self.assertEqual(len(recovered_frames), 2)
        self.assertEqual(transient_stub.trigger_calls, 3)
        self.assertEqual(transient_stub.query_calls, 2)
        self.assertEqual(transient_stub.close_calls, 1)
        self.assertEqual(sleeps2, [2.0, 0.5, 2.0, 0.5])

    def test_collect_live_wpa_frames_aborts_immediately_on_fatal_wpa_errors(self) -> None:
        for fatal_err in ("WPA_SOCKET_MOUNT_MISSING", "WPA_CTRL_UNRESPONSIVE"):
            with self.subTest(fatal_err=fatal_err):
                mono = [100.0]
                wall = [1_750_000_000.0]
                sleeps: List[float] = []

                def _advance(sec: float) -> None:
                    sleeps.append(sec)
                    mono[0] += sec
                    wall[0] += sec

                err_stub = _StubWpaSignalClient(
                    trigger_responses=[(False, fatal_err)],
                    scan_results=[
                        ([{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -55.0}], None)
                    ],
                    monotonic_fn=lambda: mono[0],
                )
                frames = rfmap_calibrate.collect_live_wpa_frames(
                    samples=10,
                    interval_s=2.0,
                    min_scan_interval_s=2.0,
                    scan_settle_s=1.5,
                    wpa_client=err_stub,
                    monotonic_fn=lambda: mono[0],
                    time_fn=lambda: wall[0],
                    sleep_fn=_advance,
                )
                self.assertEqual(frames, [])
                self.assertEqual(sleeps, [])
                self.assertEqual(err_stub.trigger_calls, 1)
                self.assertEqual(err_stub.query_calls, 0)
                self.assertEqual(err_stub.close_calls, 1)

                cal_path = self.tmpdir / f"fatal_{fatal_err.lower()}.json"
                res = rfmap_calibrate.run_calibration(
                    mode="quiet",
                    calibration_path=cal_path,
                    frames=frames,
                )
                self.assertEqual(res["status"], "STANDBY")
                self.assertEqual(res["reason"], "INSUFFICIENT_QUIET_SAMPLES")

    def test_nonfatal_wpa_scan_fail_preserves_fresh_ts_and_ages_into_stale_rf_input(
        self,
    ) -> None:
        out_dir = self.tmpdir / "stale_aging"
        out_dir.mkdir()
        b_live, b_quiet = self._write_variance_driven_calibration(out_dir)
        cal = RoomCalibrationStore(out_dir / "room_calibration.json").load()
        scorer = RoomOccupancyScorer(
            calibration=cal,
            config=ScorerConfig(max_stale_sec=10.0),
        )

        # 1. WPA_SCAN_FAIL before any fresh scan succeeds -> (None, None) -> STANDBY (NO_RF_INPUT)
        fail_first_stub = _StubWpaSignalClient(
            trigger_responses=[(False, "WPA_SCAN_FAIL")],
            initial_scan_results=(
                [{"bssid": b_live, "rssi_dbm": -64.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}],
                None,
            ),
        )
        with rfmap_live_wpa.LiveWpaSampler(
            client=fail_first_stub,
            scan_settle_s=0.0,
        ) as fail_sampler:
            obs, ts = fail_sampler()
            self.assertIsNone(obs)
            self.assertIsNone(ts)
            self.assertEqual(fail_sampler.last_error, "WPA_SCAN_FAIL")
            self.assertEqual(fail_first_stub.query_calls, 0)
            scored = scorer.score(obs, sample_ts=ts, now=1_750_000_000.0)
            self.assertEqual(scored["overall_state"], STATE_STANDBY)
            self.assertEqual(scored["reason"], REASON_NO_RF_INPUT)

        # 2. After 2 fresh scans produce OCCUPIED, subsequent WPA_SCAN_FAIL / WPA_SOCKET_UNAVAILABLE
        # do NOT overwrite _last_fresh_scan_ts, so scorer ages into STANDBY (STALE_RF_INPUT).
        mono = [100.0]
        wall = [1_750_000_000.0]

        def _advance(sec: float) -> None:
            mono[0] += sec
            wall[0] += sec

        aging_stub = _StubWpaSignalClient(
            trigger_responses=[
                (True, None),
                (True, None),
                (False, "WPA_SCAN_FAIL"),
                (False, "WPA_SOCKET_UNAVAILABLE"),
            ],
            scan_results=[
                ([{"bssid": b_live, "rssi_dbm": -64.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
                ([{"bssid": b_live, "rssi_dbm": -56.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
            ],
            scan_delay_s=1.0,
            monotonic_fn=lambda: mono[0],
        )

        with rfmap_live_wpa.LiveWpaSampler(
            client=aging_stub,
            min_scan_interval_s=2.0,
            scan_settle_s=1.5,
            monotonic_fn=lambda: mono[0],
            time_fn=lambda: wall[0],
            sleep_fn=_advance,
        ) as sampler:
            sampler()
            _advance(2.0)
            obs_fresh, ts_fresh = sampler()
            self.assertIsNotNone(obs_fresh)
            self.assertIsNotNone(ts_fresh)
            assert ts_fresh is not None
            scored_fresh = scorer.score(obs_fresh, sample_ts=ts_fresh, now=wall[0])
            self.assertEqual(scored_fresh["overall_state"], STATE_OCCUPIED)
            self.assertEqual(scored_fresh["active_room"], "living_room")

            # Advance 5s -> WPA_SCAN_FAIL: returns previous obs & ts_fresh, window untouched
            _advance(5.0)
            obs_fail1, ts_fail1 = sampler()
            self.assertEqual(sampler.last_error, "WPA_SCAN_FAIL")
            self.assertEqual(ts_fail1, ts_fresh)
            self.assertEqual(len(sampler._windows[b_live]), 2)
            self.assertEqual(aging_stub.query_calls, 2)
            # sample_frame() also rejects failed scan
            _advance(2.0)
            self.assertIsNone(sampler.sample_frame())
            self.assertEqual(sampler.last_error, "WPA_SOCKET_UNAVAILABLE")

            # Advance past max_stale_sec (10.0s) -> scorer emits STANDBY (STALE_RF_INPUT)
            _advance(6.0)
            obs_fail2, ts_fail2 = sampler()
            self.assertEqual(ts_fail2, ts_fresh)
            scored_stale = scorer.score(obs_fail2, sample_ts=ts_fail2, now=wall[0])
            self.assertEqual(scored_stale["overall_state"], STATE_STANDBY)
            self.assertEqual(scored_stale["reason"], REASON_STALE_RF_INPUT)

    def test_scan_settle_validation_rejects_negative_value(self) -> None:
        with self.assertRaises(ValueError):
            rfmap_live_wpa.LiveWpaSampler(
                client=_StubWpaSignalClient(),
                scan_settle_s=-0.1,
            )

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
                 return_value=rfmap_live_wpa.LiveWpaSampler(
                     client=stub_kb, min_scan_interval_s=0.0, scan_settle_s=0.0
                 ),
             ), \
             mock.patch.object(rfmap_worker.time, "sleep", side_effect=_sleep_then_interrupt):
            rc = rfmap_worker.main(["--out-dir", str(out_dir), "--interval-s", "0.2"])
        self.assertEqual(rc, 0)
        self.assertEqual(stub_kb.close_calls, 1)
        state = load_json_opt(out_dir / "occupancy_state.json")
        assert state is not None
        self.assertEqual(state["overall_state"], STATE_OCCUPIED)
        self.assertEqual(state["active_room"], "living_room")

        # 2. Daemon lock contention -> STANDBY_LOCK_CONTENDED without opening live sampler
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
                 ) as mock_factory, \
                 contextlib.redirect_stdout(buf):
                rc_lock = rfmap_worker.main(["--out-dir", str(out_dir), "--json"])
            self.assertEqual(rc_lock, 0)
            payload_lock = json.loads(buf.getvalue())
            self.assertEqual(payload_lock["overall_state"], STATE_STANDBY)
            self.assertEqual(payload_lock["reason"], REASON_LOCK_CONTENDED)
            mock_factory.assert_not_called()
            self.assertEqual(stub_lock.close_calls, 0)
        finally:
            held.release()

        # 3. Unexpected exception inside daemon loop -> socket closed and lock released
        stub_err = _StubWpaSignalClient(raise_on_query=RuntimeError("unexpected wpa failure"))
        with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
             mock.patch.object(
                 rfmap_worker,
                 "_make_live_wpa_sampler",
                 return_value=rfmap_live_wpa.LiveWpaSampler(
                     client=stub_err, scan_settle_s=0.0
                 ),
             ):
            with self.assertRaises(RuntimeError):
                rfmap_worker.main(["--out-dir", str(out_dir)])
        self.assertEqual(stub_err.close_calls, 1)
        probe_after_err = LabInstanceLock(out_dir / "rfmap.lock")
        self.assertTrue(probe_after_err.try_acquire().acquired)
        probe_after_err.release()

    def test_worker_run_once_propagates_lock_failure_reasons(self) -> None:
        now = 1_750_000_000.0

        # 1. Symlink lockfile -> STANDBY_LOCK_UNSAFE_SYMLINK
        symlink_dir = self.tmpdir / "worker_symlink"
        symlink_dir.mkdir()
        target = symlink_dir / "real_target"
        target.write_text("", encoding="utf-8")
        (symlink_dir / "rfmap.lock").symlink_to(target)

        worker_sym = rfmap_worker.RfmapInferenceWorker(out_dir=symlink_dir)
        res_sym = worker_sym.run_once(None, sample_ts=now, now=now)
        self.assertEqual(res_sym["overall_state"], STATE_STANDBY)
        self.assertEqual(res_sym["reason"], STANDBY_LOCK_UNSAFE_SYMLINK)
        self.assertIsNone(res_sym["owner_pid"])
        self.assertIsNone(res_sym["active_room"])
        self.assertEqual(res_sym["rooms"], [])

        # 2. Lock I/O error (regular file as parent directory -> ENOTDIR/EEXIST even under root)
        file_as_parent = self.tmpdir / "not_a_dir"
        file_as_parent.write_text("blocker", encoding="utf-8")
        worker_io = rfmap_worker.RfmapInferenceWorker(out_dir=file_as_parent / "rfmap_out")
        res_io = worker_io.run_once(None, sample_ts=now, now=now)
        self.assertEqual(res_io["overall_state"], STATE_STANDBY)
        self.assertTrue(
            res_io["reason"].startswith(STANDBY_LOCK_IO_ERROR_PREFIX),
            f"Expected I/O error reason, got {res_io['reason']!r}",
        )
        self.assertIsNone(res_io["owner_pid"])
        self.assertIsNone(res_io["active_room"])
        self.assertEqual(res_io["rooms"], [])

        # 3. Mocked EACCES lock I/O error -> STANDBY_LOCK_IO_ERROR:13
        mock_dir = self.tmpdir / "worker_mock_io"
        mock_dir.mkdir()
        worker_eacces = rfmap_worker.RfmapInferenceWorker(out_dir=mock_dir)
        eacces_res = LockResult(
            acquired=False,
            status="STANDBY",
            reason=f"{STANDBY_LOCK_IO_ERROR_PREFIX}13",
            lock_path=str(mock_dir / "rfmap.lock"),
            owner_pid=None,
        )
        with mock.patch.object(rfmap_worker.LabInstanceLock, "try_acquire", return_value=eacces_res):
            res_eacces = worker_eacces.run_once(None, sample_ts=now, now=now)
        self.assertEqual(res_eacces["overall_state"], STATE_STANDBY)
        self.assertEqual(res_eacces["reason"], f"{STANDBY_LOCK_IO_ERROR_PREFIX}13")
        self.assertIsNone(res_eacces["owner_pid"])

        # 4. Empty reason falls back to REASON_LOCK_CONTENDED
        empty_res = LockResult(
            acquired=False,
            status="STANDBY",
            reason="",
            lock_path=str(mock_dir / "rfmap.lock"),
            owner_pid=4242,
        )
        with mock.patch.object(rfmap_worker.LabInstanceLock, "try_acquire", return_value=empty_res):
            res_empty = worker_eacces.run_once(None, sample_ts=now, now=now)
        self.assertEqual(res_empty["overall_state"], STATE_STANDBY)
        self.assertEqual(res_empty["reason"], REASON_LOCK_CONTENDED)
        self.assertEqual(res_empty["owner_pid"], 4242)

    def test_worker_main_propagates_lock_failure_reasons_json_and_text(self) -> None:
        # 1. Symlink lockfile in JSON and text modes
        symlink_dir = self.tmpdir / "main_symlink"
        symlink_dir.mkdir()
        target = symlink_dir / "real_target"
        target.write_text("", encoding="utf-8")
        (symlink_dir / "rfmap.lock").symlink_to(target)

        for as_json in (True, False):
            stub = _StubWpaSignalClient()
            buf = io.StringIO()
            argv = ["--out-dir", str(symlink_dir)] + (["--json"] if as_json else [])
            with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
                 mock.patch.object(
                     rfmap_worker,
                     "_make_live_wpa_sampler",
                     return_value=rfmap_live_wpa.LiveWpaSampler(client=stub),
                 ) as mock_factory, \
                 contextlib.redirect_stdout(buf):
                rc = rfmap_worker.main(argv)
            self.assertEqual(rc, 0)
            mock_factory.assert_not_called()
            self.assertEqual(stub.close_calls, 0)
            out = buf.getvalue().strip()
            if as_json:
                payload = json.loads(out)
                self.assertEqual(payload["overall_state"], STATE_STANDBY)
                self.assertEqual(payload["reason"], STANDBY_LOCK_UNSAFE_SYMLINK)
                self.assertIsNone(payload["owner_pid"])
                self.assertIsNone(payload["active_room"])
                self.assertEqual(payload["rooms"], [])
            else:
                self.assertEqual(out, f"[RFMAP WORKER] STANDBY ({STANDBY_LOCK_UNSAFE_SYMLINK})")

        # 2. Lock I/O error (regular file as parent directory) in JSON and text modes
        file_as_parent = self.tmpdir / "main_not_a_dir"
        file_as_parent.write_text("blocker", encoding="utf-8")
        bad_out_dir = file_as_parent / "rfmap_out"

        for as_json in (True, False):
            stub = _StubWpaSignalClient()
            buf = io.StringIO()
            argv = ["--out-dir", str(bad_out_dir)] + (["--json"] if as_json else [])
            with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
                 mock.patch.object(
                     rfmap_worker,
                     "_make_live_wpa_sampler",
                     return_value=rfmap_live_wpa.LiveWpaSampler(client=stub),
                 ) as mock_factory, \
                 contextlib.redirect_stdout(buf):
                rc = rfmap_worker.main(argv)
            self.assertEqual(rc, 0)
            mock_factory.assert_not_called()
            self.assertEqual(stub.close_calls, 0)
            out = buf.getvalue().strip()
            if as_json:
                payload = json.loads(out)
                self.assertEqual(payload["overall_state"], STATE_STANDBY)
                self.assertTrue(
                    payload["reason"].startswith(STANDBY_LOCK_IO_ERROR_PREFIX),
                    f"Expected I/O error reason, got {payload['reason']!r}",
                )
            else:
                self.assertTrue(
                    out.startswith(f"[RFMAP WORKER] STANDBY ({STANDBY_LOCK_IO_ERROR_PREFIX}")
                    and out.endswith(")"),
                    f"Unexpected text output: {out!r}",
                )

        # 3. Mocked EACCES lock I/O error and empty-reason fallback in JSON and text modes
        mock_dir = self.tmpdir / "main_mock_io"
        mock_dir.mkdir()
        cases = [
            (
                LockResult(
                    acquired=False,
                    status="STANDBY",
                    reason=f"{STANDBY_LOCK_IO_ERROR_PREFIX}13",
                    lock_path=str(mock_dir / "rfmap.lock"),
                    owner_pid=None,
                ),
                f"{STANDBY_LOCK_IO_ERROR_PREFIX}13",
            ),
            (
                LockResult(
                    acquired=False,
                    status="STANDBY",
                    reason="",
                    lock_path=str(mock_dir / "rfmap.lock"),
                    owner_pid=9876,
                ),
                REASON_LOCK_CONTENDED,
            ),
        ]
        for lock_res, expected_reason in cases:
            for as_json in (True, False):
                stub = _StubWpaSignalClient()
                buf = io.StringIO()
                argv = ["--out-dir", str(mock_dir)] + (["--json"] if as_json else [])
                with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
                     mock.patch.object(
                         rfmap_worker,
                         "_make_live_wpa_sampler",
                         return_value=rfmap_live_wpa.LiveWpaSampler(client=stub),
                     ) as mock_factory, \
                     mock.patch.object(
                         rfmap_worker.LabInstanceLock,
                         "try_acquire",
                         return_value=lock_res,
                     ), \
                     contextlib.redirect_stdout(buf):
                    rc = rfmap_worker.main(argv)
                self.assertEqual(rc, 0)
                mock_factory.assert_not_called()
                self.assertEqual(stub.close_calls, 0)
                out = buf.getvalue().strip()
                if as_json:
                    payload = json.loads(out)
                    self.assertEqual(payload["overall_state"], STATE_STANDBY)
                    self.assertEqual(payload["reason"], expected_reason)
                    self.assertEqual(payload["owner_pid"], lock_res.owner_pid)
                else:
                    self.assertEqual(out, f"[RFMAP WORKER] STANDBY ({expected_reason})")

    def test_worker_once_acquires_lock_before_live_sampling_and_releases_cleanly(self) -> None:
        # 1. --once under lock contention -> zero scans, STANDBY, no state write
        contended_dir = self.tmpdir / "once_lock_contended"
        contended_dir.mkdir()
        b_live, b_quiet = self._write_variance_driven_calibration(contended_dir)

        held = LabInstanceLock(contended_dir / "rfmap.lock")
        held.acquire()
        try:
            for as_json in (True, False):
                stub = _StubWpaSignalClient()
                buf = io.StringIO()
                argv = ["--out-dir", str(contended_dir), "--once"] + (
                    ["--json"] if as_json else []
                )
                with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
                     mock.patch.object(
                         rfmap_worker,
                         "_make_live_wpa_sampler",
                         return_value=rfmap_live_wpa.LiveWpaSampler(client=stub),
                     ) as mock_factory, \
                     contextlib.redirect_stdout(buf):
                    rc = rfmap_worker.main(argv)
                self.assertEqual(rc, 0)
                mock_factory.assert_not_called()
                self.assertEqual(stub.trigger_calls, 0)
                self.assertEqual(stub.query_calls, 0)
                self.assertEqual(stub.close_calls, 0)
                self.assertFalse((contended_dir / "occupancy_state.json").exists())
                out = buf.getvalue().strip()
                if as_json:
                    payload = json.loads(out)
                    self.assertEqual(payload["overall_state"], STATE_STANDBY)
                    self.assertEqual(payload["reason"], REASON_LOCK_CONTENDED)
                    self.assertEqual(payload["owner_pid"], os.getpid())
                    self.assertIsNone(payload["active_room"])
                    self.assertEqual(payload["rooms"], [])
                else:
                    self.assertEqual(out, f"[RFMAP WORKER] STANDBY ({REASON_LOCK_CONTENDED})")
        finally:
            held.release()

        # 2. --once with unsafe symlink lockfile -> zero scans, STANDBY, no state write
        symlink_dir = self.tmpdir / "once_symlink"
        symlink_dir.mkdir()
        target = symlink_dir / "real_target"
        target.write_text("", encoding="utf-8")
        (symlink_dir / "rfmap.lock").symlink_to(target)

        for as_json in (True, False):
            stub = _StubWpaSignalClient()
            buf = io.StringIO()
            argv = ["--out-dir", str(symlink_dir), "--once"] + (
                ["--json"] if as_json else []
            )
            with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
                 mock.patch.object(
                     rfmap_worker,
                     "_make_live_wpa_sampler",
                     return_value=rfmap_live_wpa.LiveWpaSampler(client=stub),
                 ) as mock_factory, \
                 contextlib.redirect_stdout(buf):
                rc = rfmap_worker.main(argv)
            self.assertEqual(rc, 0)
            mock_factory.assert_not_called()
            self.assertEqual(stub.trigger_calls, 0)
            self.assertEqual(stub.query_calls, 0)
            self.assertEqual(stub.close_calls, 0)
            self.assertFalse((symlink_dir / "occupancy_state.json").exists())
            out = buf.getvalue().strip()
            if as_json:
                payload = json.loads(out)
                self.assertEqual(payload["overall_state"], STATE_STANDBY)
                self.assertEqual(payload["reason"], STANDBY_LOCK_UNSAFE_SYMLINK)
            else:
                self.assertEqual(out, f"[RFMAP WORKER] STANDBY ({STANDBY_LOCK_UNSAFE_SYMLINK})")

        # 3. --once with lock I/O error -> zero scans, STANDBY, no state write
        file_as_parent = self.tmpdir / "once_not_a_dir"
        file_as_parent.write_text("blocker", encoding="utf-8")
        bad_out_dir = file_as_parent / "rfmap_out"

        for as_json in (True, False):
            stub = _StubWpaSignalClient()
            buf = io.StringIO()
            argv = ["--out-dir", str(bad_out_dir), "--once"] + (
                ["--json"] if as_json else []
            )
            with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
                 mock.patch.object(
                     rfmap_worker,
                     "_make_live_wpa_sampler",
                     return_value=rfmap_live_wpa.LiveWpaSampler(client=stub),
                 ) as mock_factory, \
                 contextlib.redirect_stdout(buf):
                rc = rfmap_worker.main(argv)
            self.assertEqual(rc, 0)
            mock_factory.assert_not_called()
            self.assertEqual(stub.trigger_calls, 0)
            self.assertEqual(stub.query_calls, 0)
            self.assertEqual(stub.close_calls, 0)
            self.assertFalse((bad_out_dir / "occupancy_state.json").exists())
            out = buf.getvalue().strip()
            if as_json:
                payload = json.loads(out)
                self.assertEqual(payload["overall_state"], STATE_STANDBY)
                self.assertTrue(
                    payload["reason"].startswith(STANDBY_LOCK_IO_ERROR_PREFIX),
                    f"Expected I/O error reason, got {payload['reason']!r}",
                )
            else:
                self.assertTrue(
                    out.startswith(f"[RFMAP WORKER] STANDBY ({STANDBY_LOCK_IO_ERROR_PREFIX}")
                    and out.endswith(")"),
                    f"Unexpected text output: {out!r}",
                )

        # 4. --once normal exit holds rfmap.lock during sample_burst and releases it on exit
        lock_held_during_burst: List[bool] = []
        stub_ok = _StubWpaSignalClient(
            scan_results=[
                ([{"bssid": b_live, "rssi_dbm": -64.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
                ([{"bssid": b_live, "rssi_dbm": -56.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
            ]
        )

        def _probe_lock_during_sleep(_sec: float) -> None:
            probe = LabInstanceLock(contended_dir / "rfmap.lock")
            res = probe.try_acquire()
            lock_held_during_burst.append(
                (not res.acquired) and res.reason == REASON_LOCK_CONTENDED
            )
            probe.release()

        buf_ok = io.StringIO()
        with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
             mock.patch.object(
                 rfmap_worker,
                 "_make_live_wpa_sampler",
                 return_value=rfmap_live_wpa.LiveWpaSampler(
                     client=stub_ok,
                     min_scan_interval_s=0.0,
                     scan_settle_s=0.0,
                     sleep_fn=_probe_lock_during_sleep,
                 ),
             ), \
             contextlib.redirect_stdout(buf_ok):
            rc_ok = rfmap_worker.main(
                [
                    "--out-dir",
                    str(contended_dir),
                    "--once",
                    "--once-samples",
                    "2",
                    "--once-interval-s",
                    "0.1",
                    "--json",
                ]
            )
        self.assertEqual(rc_ok, 0)
        self.assertEqual(lock_held_during_burst, [True])
        self.assertEqual(stub_ok.trigger_calls, 2)
        self.assertEqual(stub_ok.query_calls, 2)
        self.assertEqual(stub_ok.close_calls, 1)
        payload_ok = json.loads(buf_ok.getvalue())
        self.assertEqual(payload_ok["overall_state"], STATE_OCCUPIED)
        self.assertEqual(payload_ok["active_room"], "living_room")
        self.assertTrue((contended_dir / "occupancy_state.json").exists())

        probe_after = LabInstanceLock(contended_dir / "rfmap.lock")
        self.assertTrue(
            probe_after.try_acquire().acquired,
            "rfmap.lock should be released after --once normal exit",
        )
        probe_after.release()

    def test_worker_daemon_handles_sigterm_and_sighup_cleanly(self) -> None:
        out_dir = self.tmpdir / "worker_sig_unit"
        out_dir.mkdir()
        b_live, b_quiet = self._write_variance_driven_calibration(out_dir)

        signals_to_test = [signal.SIGTERM]
        sighup = getattr(signal, "SIGHUP", None)
        if sighup is not None:
            signals_to_test.append(sighup)

        for sig in signals_to_test:
            stub = _StubWpaSignalClient(
                scan_results=[
                    ([{"bssid": b_live, "rssi_dbm": -64.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
                    ([{"bssid": b_live, "rssi_dbm": -56.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
                ]
            )
            sleep_count = [0]

            def _sleep_then_signal(_sec: float, target_sig: int = sig) -> None:
                sleep_count[0] += 1
                if sleep_count[0] >= 2:
                    os.kill(os.getpid(), target_sig)

            def _sentinel_handler(_signum: int, _frame: Any) -> None:
                pass

            orig_handlers = {s: signal.getsignal(s) for s in signals_to_test}
            try:
                for s in signals_to_test:
                    signal.signal(s, _sentinel_handler)

                with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
                     mock.patch.object(
                         rfmap_worker,
                         "_make_live_wpa_sampler",
                         return_value=rfmap_live_wpa.LiveWpaSampler(
                             client=stub, min_scan_interval_s=0.0, scan_settle_s=0.0
                         ),
                     ), \
                     mock.patch.object(rfmap_worker.time, "sleep", side_effect=_sleep_then_signal):
                    rc = rfmap_worker.main(["--out-dir", str(out_dir), "--interval-s", "0.2"])

                self.assertEqual(rc, 0)
                self.assertEqual(stub.close_calls, 1)
                for s in signals_to_test:
                    self.assertIs(signal.getsignal(s), _sentinel_handler)

                probe_lock = LabInstanceLock(out_dir / "rfmap.lock")
                lock_res = probe_lock.try_acquire()
                self.assertTrue(lock_res.acquired, "rfmap.lock should be released after signal shutdown")
                probe_lock.release()
            finally:
                for s, prev in orig_handlers.items():
                    signal.signal(s, prev)

        # Interrupting during --once burst sampling still closes LiveWpaSampler and restores handlers
        stub_once = _StubWpaSignalClient(
            scan_results=[
                ([{"bssid": b_live, "rssi_dbm": -60.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
            ]
        )

        def _burst_sleep_then_sigterm(_sec: float) -> None:
            os.kill(os.getpid(), signal.SIGTERM)

        def _sentinel_once(_signum: int, _frame: Any) -> None:
            pass

        orig_sigterm = signal.getsignal(signal.SIGTERM)
        try:
            signal.signal(signal.SIGTERM, _sentinel_once)
            with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
                 mock.patch.object(
                     rfmap_worker,
                     "_make_live_wpa_sampler",
                     return_value=rfmap_live_wpa.LiveWpaSampler(
                         client=stub_once,
                         min_scan_interval_s=0.0,
                         scan_settle_s=0.0,
                         sleep_fn=_burst_sleep_then_sigterm,
                     ),
                 ):
                rc_once = rfmap_worker.main(
                    ["--out-dir", str(out_dir), "--once", "--once-samples", "3", "--once-interval-s", "0.5"]
                )
            self.assertEqual(rc_once, 0)
            self.assertEqual(stub_once.close_calls, 1)
            self.assertIs(signal.getsignal(signal.SIGTERM), _sentinel_once)
            probe_once_lock = LabInstanceLock(out_dir / "rfmap.lock")
            self.assertTrue(
                probe_once_lock.try_acquire().acquired,
                "rfmap.lock should be released after --once SIGTERM shutdown",
            )
            probe_once_lock.release()
        finally:
            signal.signal(signal.SIGTERM, orig_sigterm)

        # Running main() from a background thread skips signal registration without failing
        stub_thread = _StubWpaSignalClient(
            scan_results=[
                ([{"bssid": b_live, "rssi_dbm": -60.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
            ]
        )
        thread_result: Dict[str, Any] = {}

        def _run_in_thread() -> None:
            try:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    thread_result["rc"] = rfmap_worker.main(
                        ["--out-dir", str(out_dir), "--once", "--once-samples", "1", "--once-interval-s", "0"]
                    )
            except BaseException as exc:  # pragma: no cover - surfaced by assertion below
                thread_result["exc"] = exc

        with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
             mock.patch.object(
                 rfmap_worker,
                 "_make_live_wpa_sampler",
                 return_value=rfmap_live_wpa.LiveWpaSampler(
                     client=stub_thread, min_scan_interval_s=0.0, scan_settle_s=0.0
                 ),
             ):
            worker_thread = threading.Thread(target=_run_in_thread)
            worker_thread.start()
            worker_thread.join(timeout=5.0)

        self.assertFalse(worker_thread.is_alive())
        self.assertNotIn("exc", thread_result)
        self.assertEqual(thread_result.get("rc"), 0)
        self.assertEqual(stub_thread.close_calls, 1)

    def test_worker_sigterm_during_fsync_cleans_up_temp_files(self) -> None:
        out_dir = self.tmpdir / "worker_sigterm_fsync"
        out_dir.mkdir()
        b_live, b_quiet = self._write_variance_driven_calibration(out_dir)

        stub = _StubWpaSignalClient(
            scan_results=[
                ([{"bssid": b_live, "rssi_dbm": -64.0}, {"bssid": b_quiet, "rssi_dbm": -62.0}], None),
            ]
        )

        saw_tmp_before_sigterm = [False]
        orig_fsync = os.fsync

        def _fsync_then_sigterm(fd: int) -> None:
            orig_fsync(fd)
            if any(p.name.startswith(".tmp_lab_") for p in out_dir.iterdir()):
                saw_tmp_before_sigterm[0] = True
                os.kill(os.getpid(), signal.SIGTERM)

        def _sentinel_handler(_signum: int, _frame: Any) -> None:
            pass

        signals_to_check = [signal.SIGTERM]
        sighup = getattr(signal, "SIGHUP", None)
        if sighup is not None:
            signals_to_check.append(sighup)
        orig_handlers = {s: signal.getsignal(s) for s in signals_to_check}

        try:
            for s in signals_to_check:
                signal.signal(s, _sentinel_handler)

            with mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}), \
                 mock.patch.object(
                     rfmap_worker,
                     "_make_live_wpa_sampler",
                     return_value=rfmap_live_wpa.LiveWpaSampler(
                         client=stub, min_scan_interval_s=0.0, scan_settle_s=0.0
                     ),
                 ), \
                 mock.patch.object(os, "fsync", side_effect=_fsync_then_sigterm):
                rc = rfmap_worker.main(["--out-dir", str(out_dir), "--interval-s", "0.2"])

            self.assertEqual(rc, 0)
            self.assertTrue(
                saw_tmp_before_sigterm[0],
                "SIGTERM should have fired while a .tmp_lab_* file was present during os.fsync",
            )
            self.assertEqual(stub.close_calls, 1)
            for s in signals_to_check:
                self.assertIs(signal.getsignal(s), _sentinel_handler)

            probe_lock = LabInstanceLock(out_dir / "rfmap.lock")
            lock_res = probe_lock.try_acquire()
            self.assertTrue(lock_res.acquired, "rfmap.lock should be released after SIGTERM during fsync")
            probe_lock.release()

            leftovers = [p.name for p in out_dir.iterdir() if p.name.startswith(".tmp_lab_")]
            self.assertEqual(leftovers, [], f"Leaked temp files after SIGTERM during fsync: {leftovers}")
        finally:
            for s, prev in orig_handlers.items():
                signal.signal(s, prev)

    def test_worker_subprocess_sigterm_unlinks_wpa_client_sockets(self) -> None:
        out_dir = self.tmpdir / "worker_sig_subproc"
        out_dir.mkdir()
        b_live, b_quiet = self._write_variance_driven_calibration(out_dir)

        sock_dir = self.tmpdir / "wpa"
        sock_dir.mkdir()
        sock_path = sock_dir / "wlan0"

        server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        server.bind(str(sock_path))
        server.settimeout(0.2)

        stop_server = threading.Event()
        scan_results_served = threading.Event()
        scan_reply = (
            "bssid / frequency / signal level / flags / ssid\n"
            f"{b_live}\t2412\t-60\t[WPA2-PSK-CCMP][ESS]\tLiveNet\n"
            f"{b_quiet}\t2437\t-62\t[WPA2-PSK-CCMP][ESS]\tQuietNet\n"
        ).encode("utf-8")

        def _serve_wpa() -> None:
            while not stop_server.is_set():
                try:
                    data, addr = server.recvfrom(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                cmd = data.strip()
                if cmd == b"SCAN":
                    reply = b"OK\n"
                elif cmd == b"SCAN_RESULTS":
                    reply = scan_reply
                    scan_results_served.set()
                else:
                    reply = b"FAIL\n"
                if addr:
                    try:
                        server.sendto(reply, addr)
                    except OSError:
                        pass

        srv_thread = threading.Thread(target=_serve_wpa, daemon=True)
        srv_thread.start()

        env = dict(os.environ)
        env["DECK_LAB_RFMAP"] = "1"
        env.pop("PYTHONPATH", None)

        signals_to_test = [signal.SIGTERM, signal.SIGTERM]
        sighup = getattr(signal, "SIGHUP", None)
        if sighup is not None:
            signals_to_test.append(sighup)

        try:
            for run_idx, sig in enumerate(signals_to_test):
                scan_results_served.clear()
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        str(REPO_ROOT / "deck" / "lab" / "rfmap" / "worker.py"),
                        "--out-dir",
                        str(out_dir),
                        "--wpa-sock",
                        str(sock_path),
                        "--interval-s",
                        "30",
                        "--min-scan-interval-s",
                        "0",
                        "--scan-settle-s",
                        "0",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=env,
                )
                try:
                    self.assertTrue(
                        scan_results_served.wait(timeout=5.0),
                        f"run {run_idx}: worker did not query SCAN_RESULTS",
                    )
                    # Confirm the worker bound its wpc_mlab_<pid>_* socket before signaling
                    bound_sockets = list(sock_dir.glob(f"wpc_mlab_{proc.pid}_*"))
                    self.assertTrue(
                        bound_sockets,
                        f"run {run_idx}: expected wpc_mlab_{proc.pid}_* socket before signal",
                    )

                    proc.send_signal(sig)
                    stdout, stderr = proc.communicate(timeout=5.0)
                    self.assertEqual(
                        proc.returncode,
                        0,
                        f"run {run_idx} (sig={sig}): rc={proc.returncode}, stdout={stdout!r}, stderr={stderr!r}",
                    )
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5.0)

                leftover = list(sock_dir.glob("wpc_mlab_*"))
                self.assertEqual(
                    leftover,
                    [],
                    f"run {run_idx}: leaked wpc_mlab_* sockets: {leftover}",
                )

                probe_lock = LabInstanceLock(out_dir / "rfmap.lock")
                lock_res = probe_lock.try_acquire()
                self.assertTrue(
                    lock_res.acquired,
                    f"run {run_idx}: rfmap.lock was not released after signal {sig}",
                )
                probe_lock.release()
        finally:
            stop_server.set()
            server.close()
            srv_thread.join(timeout=2.0)


class TestRfmapSoakRunnerAndHardenedGates(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="rfmap_soak_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_sample_pipeline_rss_reads_proc_and_tracks_production_pids(self) -> None:
        fake_proc = self.tmpdir / "proc"
        fake_proc.mkdir()
        (fake_proc / "meminfo").write_text(
            "MemTotal:        2048000 kB\nMemAvailable:    1024000 kB\n",
            encoding="utf-8",
        )

        entries = [
            ("101", b"python3\0/root/deck/deck_server.py\0", 61440),
            ("102", b"python3\0/root/deck/rf_collector.py\0", 40960),
            ("103", b"python3\0/root/deck/lte_watch.py\0", 20480),
            ("201", b"python3\0/root/deck/lab/rfmap/worker.py\0", 15360),
            ("999", b"/usr/sbin/sshd\0-D\0", 8192),
        ]
        for pid_str, cmdline, rss_kb in entries:
            pdir = fake_proc / pid_str
            pdir.mkdir()
            (pdir / "cmdline").write_bytes(cmdline)
            (pdir / "status").write_text(
                f"Name:\tproc\nVmRSS:\t{rss_kb} kB\n", encoding="utf-8"
            )

        sample = rfmap_soak.sample_pipeline_rss(proc_root=fake_proc)
        self.assertAlmostEqual(sample["production_rss_mb"], 120.0, places=2)
        self.assertAlmostEqual(sample["lab_rss_mb"], 15.0, places=2)
        self.assertAlmostEqual(sample["total_rss_mb"], 135.0, places=2)
        self.assertAlmostEqual(sample["mem_available_mb"], 1000.0, places=2)
        self.assertEqual(sample["process_count"], 4)
        self.assertEqual(
            sample["tracked_pids"],
            {
                "deck_server.py": [101],
                "rf_collector.py": [102],
                "lte_watch.py": [103],
            },
        )

    def test_run_soak_emits_atomic_reports_and_passes_gate_3(self) -> None:
        out_dir = self.tmpdir / "soak_pass"
        now_mono = [1000.0]
        sleeps: List[float] = []

        def _fake_sleep(sec: float) -> None:
            sleeps.append(sec)
            now_mono[0] += sec

        def _fake_sample() -> Dict[str, Any]:
            return {
                "ts": "2026-01-01T00:00:00Z",
                "production_rss_mb": 165.0,
                "lab_rss_mb": 22.5,
                "total_rss_mb": 187.5,
                "mem_available_mb": 812.0,
                "process_count": 4,
                "tracked_pids": {
                    "deck_server.py": [101],
                    "rf_collector.py": [102],
                    "lte_watch.py": [103],
                },
            }

        def _fake_oom() -> Dict[str, Any]:
            return {"accessible": True, "oom_events": []}

        report = rfmap_soak.run_soak(
            samples_count=21,
            interval_sec=60.0,
            out_dir=out_dir,
            sample_fn=_fake_sample,
            oom_fn=_fake_oom,
            sleep_fn=_fake_sleep,
            monotonic_fn=lambda: now_mono[0],
        )

        self.assertEqual(len(sleeps), 20)
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["elapsed_sec"], 1200.0)
        self.assertEqual(report["duration_nominal_sec"], 1200.0)
        self.assertEqual(report["peak_total_rss_mb"], 187.5)
        self.assertEqual(report["new_oom_events"], [])
        self.assertTrue(report["dmesg_accessible"])
        self.assertEqual(
            report["production_restarts"],
            {"deck_server.py": 0, "rf_collector.py": 0, "lte_watch.py": 0},
        )
        self.assertEqual(report["restarted_processes"], [])

        latest_path = out_dir / "latest_soak.json"
        self.assertTrue(latest_path.is_file())
        self.assertTrue(Path(report["soak_file"]).is_file())

        g3 = rfmap_gates.evaluate_gate_3(out_dir)
        self.assertEqual(g3["status"], "PASS", g3)
        self.assertEqual(g3["production_restarts"], 0)

    def test_run_soak_detects_pid_restarts_and_fails_gate_3(self) -> None:
        out_dir = self.tmpdir / "soak_restart"
        now_mono = [500.0]
        step = [0]

        def _fake_sleep(sec: float) -> None:
            now_mono[0] += sec

        def _fake_sample() -> Dict[str, Any]:
            idx = step[0]
            step[0] += 1
            # Simulate rf_collector.py disappearing on sample 1 and coming back with new PID on sample 2,
            # and deck_server.py changing PID on sample 3.
            deck_pid = 101 if idx < 3 else 401
            rf_pids = [102] if idx == 0 else ([] if idx == 1 else [502])
            return {
                "ts": f"2026-01-01T00:0{idx}:00Z",
                "production_rss_mb": 160.0,
                "lab_rss_mb": 20.0,
                "total_rss_mb": 180.0,
                "mem_available_mb": 800.0,
                "process_count": 4,
                "tracked_pids": {
                    "deck_server.py": [deck_pid],
                    "rf_collector.py": rf_pids,
                    "lte_watch.py": [103],
                },
            }

        report = rfmap_soak.run_soak(
            samples_count=5,
            interval_sec=300.0,
            out_dir=out_dir,
            sample_fn=_fake_sample,
            oom_fn=lambda: {"accessible": True, "oom_events": []},
            sleep_fn=_fake_sleep,
            monotonic_fn=lambda: now_mono[0],
        )

        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(
            report["production_restarts"],
            {"deck_server.py": 1, "rf_collector.py": 1, "lte_watch.py": 0},
        )
        self.assertEqual(
            report["restarted_processes"], ["deck_server.py", "rf_collector.py"]
        )

        g3 = rfmap_gates.evaluate_gate_3(out_dir)
        self.assertEqual(g3["status"], "FAIL")
        self.assertEqual(g3["production_restarts"], 2)
        self.assertIn("production restarts 2 > allowed 0", g3["reason"])

    def test_run_soak_detects_overlapping_restart_and_fails_gate_3(self) -> None:
        out_dir = self.tmpdir / "soak_overlap_restart"
        now_mono = [1000.0]
        step = [0]

        def _fake_sleep(sec: float) -> None:
            now_mono[0] += sec

        def _fake_sample() -> Dict[str, Any]:
            idx = step[0]
            step[0] += 1
            if idx == 0:
                deck_pids = [100]
            elif idx == 1:
                deck_pids = [100, 101]
            else:
                deck_pids = [101]
            return {
                "ts": f"2026-01-01T00:{idx:02d}:00Z",
                "production_rss_mb": 160.0,
                "lab_rss_mb": 20.0,
                "total_rss_mb": 180.0,
                "mem_available_mb": 800.0,
                "process_count": 4,
                "tracked_pids": {
                    "deck_server.py": deck_pids,
                    "rf_collector.py": [102],
                    "lte_watch.py": [103],
                },
            }

        report = rfmap_soak.run_soak(
            samples_count=21,
            interval_sec=60.0,
            out_dir=out_dir,
            sample_fn=_fake_sample,
            oom_fn=lambda: {"accessible": True, "oom_events": []},
            sleep_fn=_fake_sleep,
            monotonic_fn=lambda: now_mono[0],
        )

        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(
            report["production_restarts"],
            {"deck_server.py": 1, "rf_collector.py": 0, "lte_watch.py": 0},
        )
        self.assertEqual(report["restarted_processes"], ["deck_server.py"])

        g3 = rfmap_gates.evaluate_gate_3(out_dir)
        self.assertEqual(g3["status"], "FAIL")
        self.assertEqual(g3["production_restarts"], 1)
        self.assertIn("production restarts 1 > allowed 0", g3["reason"])

    def test_run_soak_detects_multi_sample_overlap_and_split_worker_respawn(self) -> None:
        out_dir = self.tmpdir / "soak_multi_overlap"
        now_mono = [2000.0]
        seq = iter(
            [
                {"deck_server.py": [100], "rf_collector.py": [200, 201], "lte_watch.py": []},
                {"deck_server.py": [100, 101], "rf_collector.py": [200], "lte_watch.py": []},
                {"deck_server.py": [100, 101], "rf_collector.py": [200], "lte_watch.py": []},
                {"deck_server.py": [100, 101], "rf_collector.py": [200, 202], "lte_watch.py": []},
                {"deck_server.py": [101], "rf_collector.py": [200, 202], "lte_watch.py": []},
            ]
        )

        def _fake_sleep(sec: float) -> None:
            now_mono[0] += sec

        def _fake_sample() -> Dict[str, Any]:
            return {
                "ts": "2026-01-01T00:00:00Z",
                "production_rss_mb": 160.0,
                "lab_rss_mb": 20.0,
                "total_rss_mb": 180.0,
                "mem_available_mb": 800.0,
                "process_count": 3,
                "tracked_pids": next(seq),
            }

        report = rfmap_soak.run_soak(
            samples_count=5,
            interval_sec=300.0,
            out_dir=out_dir,
            sample_fn=_fake_sample,
            oom_fn=lambda: {"accessible": True, "oom_events": []},
            sleep_fn=_fake_sleep,
            monotonic_fn=lambda: now_mono[0],
        )

        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(
            report["production_restarts"],
            {"deck_server.py": 1, "rf_collector.py": 1, "lte_watch.py": 0},
        )
        self.assertEqual(
            report["restarted_processes"], ["deck_server.py", "rf_collector.py"]
        )

        g3 = rfmap_gates.evaluate_gate_3(out_dir)
        self.assertEqual(g3["status"], "FAIL")
        self.assertEqual(g3["production_restarts"], 2)

    def test_run_soak_ignores_transient_child_and_counts_parent_replacement(self) -> None:
        out_child = self.tmpdir / "soak_transient_child"
        now_mono = [3000.0]
        seq_child = iter(
            [
                {"deck_server.py": [100], "rf_collector.py": [102], "lte_watch.py": [103]},
                {"deck_server.py": [100, 101], "rf_collector.py": [102], "lte_watch.py": [103]},
                {"deck_server.py": [100], "rf_collector.py": [102], "lte_watch.py": [103]},
            ]
        )

        def _fake_sleep(sec: float) -> None:
            now_mono[0] += sec

        report_child = rfmap_soak.run_soak(
            samples_count=3,
            interval_sec=600.0,
            out_dir=out_child,
            sample_fn=lambda: {
                "ts": "2026-01-01T00:00:00Z",
                "production_rss_mb": 160.0,
                "lab_rss_mb": 20.0,
                "total_rss_mb": 180.0,
                "mem_available_mb": 800.0,
                "process_count": 4,
                "tracked_pids": next(seq_child),
            },
            oom_fn=lambda: {"accessible": True, "oom_events": []},
            sleep_fn=_fake_sleep,
            monotonic_fn=lambda: now_mono[0],
        )

        self.assertEqual(report_child["status"], "PASS")
        self.assertEqual(
            report_child["production_restarts"],
            {"deck_server.py": 0, "rf_collector.py": 0, "lte_watch.py": 0},
        )
        self.assertEqual(report_child["restarted_processes"], [])
        g3_child = rfmap_gates.evaluate_gate_3(out_child)
        self.assertEqual(g3_child["status"], "PASS", g3_child)
        self.assertEqual(g3_child["production_restarts"], 0)

        out_both = self.tmpdir / "soak_child_and_parent_replace"
        now_mono_both = [4000.0]
        seq_both = iter(
            [
                {"deck_server.py": [100], "rf_collector.py": [102], "lte_watch.py": [103]},
                {"deck_server.py": [100, 101], "rf_collector.py": [102], "lte_watch.py": [103]},
                {"deck_server.py": [200], "rf_collector.py": [102], "lte_watch.py": [103]},
            ]
        )

        def _fake_sleep_both(sec: float) -> None:
            now_mono_both[0] += sec

        report_both = rfmap_soak.run_soak(
            samples_count=3,
            interval_sec=600.0,
            out_dir=out_both,
            sample_fn=lambda: {
                "ts": "2026-01-01T00:00:00Z",
                "production_rss_mb": 160.0,
                "lab_rss_mb": 20.0,
                "total_rss_mb": 180.0,
                "mem_available_mb": 800.0,
                "process_count": 4,
                "tracked_pids": next(seq_both),
            },
            oom_fn=lambda: {"accessible": True, "oom_events": []},
            sleep_fn=_fake_sleep_both,
            monotonic_fn=lambda: now_mono_both[0],
        )

        self.assertEqual(report_both["status"], "FAIL")
        self.assertEqual(
            report_both["production_restarts"],
            {"deck_server.py": 1, "rf_collector.py": 0, "lte_watch.py": 0},
        )
        self.assertEqual(report_both["restarted_processes"], ["deck_server.py"])
        g3_both = rfmap_gates.evaluate_gate_3(out_both)
        self.assertEqual(g3_both["status"], "FAIL")
        self.assertEqual(g3_both["production_restarts"], 1)

    def test_run_soak_detects_new_oom_events_and_cli_help(self) -> None:
        out_dir = self.tmpdir / "soak_oom"
        now_mono = [0.0]
        oom_calls = [0]

        def _fake_oom() -> Dict[str, Any]:
            oom_calls[0] += 1
            if oom_calls[0] == 1:
                return {"accessible": True, "oom_events": ["old oom-killer line"]}
            return {
                "accessible": True,
                "oom_events": [
                    "old oom-killer line",
                    "Out of memory: Killed process 102 (rf_collector.py)",
                ],
            }

        def _fake_sleep(sec: float) -> None:
            now_mono[0] += sec

        report = rfmap_soak.run_soak(
            samples_count=3,
            interval_sec=600.0,
            out_dir=out_dir,
            sample_fn=lambda: {
                "production_rss_mb": 150.0,
                "lab_rss_mb": 20.0,
                "total_rss_mb": 170.0,
                "mem_available_mb": 700.0,
                "processes": [
                    {"pid": 101, "cmdline": "python3 /root/deck/deck_server.py"},
                    {"pid": 102, "cmdline": "python3 /root/deck/rf_collector.py"},
                    {"pid": 103, "cmdline": "python3 /root/deck/lte_watch.py"},
                ],
            },
            oom_fn=_fake_oom,
            sleep_fn=_fake_sleep,
            monotonic_fn=lambda: now_mono[0],
        )

        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(len(report["new_oom_events"]), 1)
        g3 = rfmap_gates.evaluate_gate_3(out_dir)
        self.assertEqual(g3["status"], "FAIL")
        self.assertIn("1 OOM event(s) detected", g3["reason"])

        # Standalone CLI --help with clean PYTHONPATH
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "deck" / "lab" / "rfmap" / "soak.py"), "--help"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--rss-budget-mb", proc.stdout)

    def test_gate_3_fails_closed_on_malformed_duration_rss_cpu_and_oom_fields(self) -> None:
        def _write_and_eval(name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
            d = self.tmpdir / f"malformed_{name}"
            d.mkdir()
            # Intentionally write non-standard NaN/Inf JSON to verify gate_3 fails closed on corrupt files
            (d / "latest_soak.json").write_text(
                json.dumps(payload, allow_nan=True) + "\n",
                encoding="utf-8",
            )
            return rfmap_gates.evaluate_gate_3(d)

        base: Dict[str, Any] = {
            "status": "PASS",
            "elapsed_sec": 1205.0,
            "duration_nominal_sec": 1200.0,
            "peak_total_rss_mb": 185.0,
            "new_oom_events": [],
            "production_restarts": {
                "deck_server.py": 0,
                "rf_collector.py": 0,
                "lte_watch.py": 0,
            },
        }

        # 1. Invalid elapsed_sec values (NaN, Inf, -Inf rejected at JSON load; bool, None, string at field check)
        for label, bad_elapsed in (
            ("nan", float("nan")),
            ("pos_inf", float("inf")),
            ("neg_inf", float("-inf")),
            ("bool_true", True),
            ("bool_false", False),
            ("none", None),
            ("str", "1205.0"),
        ):
            p = dict(base, elapsed_sec=bad_elapsed)
            res = _write_and_eval(f"elapsed_{label}", p)
            self.assertEqual(res["status"], "FAIL", f"elapsed={label}: {res}")
            if label in ("nan", "pos_inf", "neg_inf"):
                self.assertIn("invalid json", res["reason"].lower())
            else:
                self.assertIn("elapsed_sec", res["reason"])

        missing_elapsed = dict(base)
        missing_elapsed.pop("elapsed_sec")
        res_missing_elapsed = _write_and_eval("elapsed_missing", missing_elapsed)
        self.assertEqual(res_missing_elapsed["status"], "FAIL")
        self.assertIn("elapsed_sec", res_missing_elapsed["reason"])

        # 2. Invalid new_oom_events (omitted, None, positive int, negative int, bool, dict, str, bad list)
        missing_oom = dict(base)
        missing_oom.pop("new_oom_events")
        res_missing_oom = _write_and_eval("oom_missing", missing_oom)
        self.assertEqual(res_missing_oom["status"], "FAIL")
        self.assertIn("new_oom_events", res_missing_oom["reason"])

        for label, bad_oom in (
            ("none", None),
            ("pos_int", 2),
            ("neg_int", -1),
            ("bool_true", True),
            ("bool_false", False),
            ("float_frac", 1.5),
            ("float_nan", float("nan")),
            ("str", "0"),
            ("dict", {"count": 0}),
            ("list_non_str", [123]),
            ("list_hit", ["Out of memory: Killed process 42"]),
        ):
            p = dict(base, new_oom_events=bad_oom)
            res = _write_and_eval(f"oom_{label}", p)
            self.assertEqual(res["status"], "FAIL", f"oom={label}: {res}")

        # Valid integer 0 for new_oom_events -> PASS
        res_oom_zero = _write_and_eval("oom_zero_int", dict(base, new_oom_events=0))
        self.assertEqual(res_oom_zero["status"], "PASS", res_oom_zero)

        # 3. NaN/Inf/bool for peak_total_rss_mb -> FAIL
        for label, bad_rss in (
            ("nan", float("nan")),
            ("inf", float("inf")),
            ("bool", True),
        ):
            res = _write_and_eval(f"rss_{label}", dict(base, peak_total_rss_mb=bad_rss))
            self.assertEqual(res["status"], "FAIL", f"rss={label}: {res}")

        # 4. Shared evaluate_soak_gate checks duration_nominal_sec and lab_cpu_pct with _as_finite_number
        for label, bad_val in (
            ("nan", float("nan")),
            ("inf", float("inf")),
            ("bool", True),
        ):
            d_nom = self.tmpdir / f"nom_{label}"
            d_nom.mkdir()
            (d_nom / "latest_soak.json").write_text(
                json.dumps(
                    {
                        "status": "PASS",
                        "duration_nominal_sec": bad_val,
                        "peak_total_rss_mb": 180.0,
                        "new_oom_events": [],
                    },
                    allow_nan=True,
                )
                + "\n",
                encoding="utf-8",
            )
            res_nom = lab_gates.evaluate_soak_gate(
                d_nom, gate_number=3, gate_name="nom_check", use_nominal_duration=True
            )
            self.assertEqual(res_nom["status"], "FAIL", f"nom={label}: {res_nom}")

            d_cpu = self.tmpdir / f"cpu_{label}"
            d_cpu.mkdir()
            (d_cpu / "latest_soak.json").write_text(
                json.dumps(
                    {
                        "status": "PASS",
                        "elapsed_sec": 1205.0,
                        "lab_cpu_pct": bad_val,
                        "peak_total_rss_mb": 180.0,
                        "new_oom_events": [],
                    },
                    allow_nan=True,
                )
                + "\n",
                encoding="utf-8",
            )
            res_cpu = lab_gates.evaluate_soak_gate(
                d_cpu,
                gate_number=2,
                gate_name="cpu_check",
                use_nominal_duration=False,
                max_cpu_pct=2.0,
            )
            self.assertEqual(res_cpu["status"], "FAIL", f"cpu={label}: {res_cpu}")

    def test_gate_3_distinguishes_missing_and_invalid_soak_report_files(self) -> None:
        from deck.lab.runtime import DEFAULT_MAX_JSON_READ_BYTES

        # 1. Missing soak report -> PENDING
        missing_dir = self.tmpdir / "g3_missing"
        missing_dir.mkdir()
        g3_missing = rfmap_gates.evaluate_gate_3(missing_dir)
        self.assertEqual(g3_missing["status"], "PENDING")
        self.assertIn("no soak report found", g3_missing["reason"])

        # 2. Truncated JSON -> FAIL
        trunc_dir = self.tmpdir / "g3_truncated"
        trunc_dir.mkdir()
        (trunc_dir / "latest_soak.json").write_text('{"status": "PASS"', encoding="utf-8")
        g3_trunc = rfmap_gates.evaluate_gate_3(trunc_dir)
        self.assertEqual(g3_trunc["status"], "FAIL")
        self.assertIn("invalid JSON", g3_trunc["reason"])

        # 3. Empty JSON object {} -> FAIL
        empty_dir = self.tmpdir / "g3_empty_obj"
        empty_dir.mkdir()
        (empty_dir / "latest_soak.json").write_text("{}\n", encoding="utf-8")
        g3_empty = rfmap_gates.evaluate_gate_3(empty_dir)
        self.assertEqual(g3_empty["status"], "FAIL")
        self.assertIn("soak status=None", g3_empty["reason"])

        # 4. JSON array -> FAIL
        arr_dir = self.tmpdir / "g3_array"
        arr_dir.mkdir()
        (arr_dir / "latest_soak.json").write_text("[]\n", encoding="utf-8")
        g3_arr = rfmap_gates.evaluate_gate_3(arr_dir)
        self.assertEqual(g3_arr["status"], "FAIL")
        self.assertIn("expected JSON object", g3_arr["reason"])

        # 5. Leaf symlink -> FAIL
        target = self.tmpdir / "g3_valid_target.json"
        target.write_text(
            json.dumps(
                {
                    "status": "PASS",
                    "elapsed_sec": 1205.0,
                    "peak_total_rss_mb": 180.0,
                    "new_oom_events": [],
                    "production_restarts": {
                        "deck_server.py": 0,
                        "rf_collector.py": 0,
                        "lte_watch.py": 0,
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        sym_dir = self.tmpdir / "g3_symlink"
        sym_dir.mkdir()
        os.symlink(target, sym_dir / "latest_soak.json")
        g3_sym = rfmap_gates.evaluate_gate_3(sym_dir)
        self.assertEqual(g3_sym["status"], "FAIL")
        self.assertIn("symlink", g3_sym["reason"].lower())

        # 6. Directory path -> FAIL
        dir_case = self.tmpdir / "g3_dir"
        dir_case.mkdir()
        (dir_case / "latest_soak.json").mkdir()
        g3_dir = rfmap_gates.evaluate_gate_3(dir_case)
        self.assertEqual(g3_dir["status"], "FAIL")
        self.assertIn("not a regular file", g3_dir["reason"])

        # 7. Oversized file above DEFAULT_MAX_JSON_READ_BYTES -> FAIL
        oversized_dir = self.tmpdir / "g3_oversized"
        oversized_dir.mkdir()
        padding = "x" * (DEFAULT_MAX_JSON_READ_BYTES + 16)
        (oversized_dir / "latest_soak.json").write_text(
            f'{{"pad": "{padding}"}}\n', encoding="utf-8"
        )
        g3_oversized = rfmap_gates.evaluate_gate_3(oversized_dir)
        self.assertEqual(g3_oversized["status"], "FAIL")
        self.assertIn("byte limit", g3_oversized["reason"])


class TestCalibrationValidationAndFailClosedWorker(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="rfmap_cal_validate_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_point3d_ap_anchor_and_floorplan_from_dict_reject_malformed_inputs(self) -> None:
        # Point3D.from_dict rejects non-mapping, missing axis, bool, NaN, inf, string
        for bad_pt in (
            "not_a_dict",
            [1.0, 2.0, 3.0],
            {"x": 1.0, "y": 2.0},
            {"x": True, "y": 2.0, "z": 1.0},
            {"x": False, "y": 2.0, "z": 1.0},
            {"x": float("nan"), "y": 2.0, "z": 1.0},
            {"x": 1.0, "y": float("inf"), "z": 1.0},
            {"x": 1.0, "y": 2.0, "z": "1.0"},
        ):
            with self.assertRaises(ValueError, msg=f"Point3D should reject {bad_pt!r}"):
                Point3D.from_dict(bad_pt)  # type: ignore[arg-type]

        # APAnchor.from_dict rejects bad bssid, non-mapping, bad coords, bad freq_mhz, bad label
        for bssid, bad_ap in (
            ("", {"x": 1.0, "y": 2.0, "z": 1.0}),
            ("aa:bb:cc:dd:ee:01", "not_a_dict"),
            ("aa:bb:cc:dd:ee:01", {"x": 1.0, "y": 2.0}),
            ("aa:bb:cc:dd:ee:01", {"x": True, "y": 2.0, "z": 1.0}),
            ("aa:bb:cc:dd:ee:01", {"x": 1.0, "y": 2.0, "z": 1.0, "freq_mhz": 0}),
            ("aa:bb:cc:dd:ee:01", {"x": 1.0, "y": 2.0, "z": 1.0, "freq_mhz": -2437}),
            ("aa:bb:cc:dd:ee:01", {"x": 1.0, "y": 2.0, "z": 1.0, "freq_mhz": float("nan")}),
            ("aa:bb:cc:dd:ee:01", {"x": 1.0, "y": 2.0, "z": 1.0, "freq_mhz": True}),
            ("aa:bb:cc:dd:ee:01", {"x": 1.0, "y": 2.0, "z": 1.0, "label": 123}),
        ):
            with self.assertRaises(ValueError, msg=f"APAnchor should reject {(bssid, bad_ap)!r}"):
                APAnchor.from_dict(bssid, bad_ap)  # type: ignore[arg-type]

        valid_fp = FloorplanConfig.default().to_dict()

        # Non-mapping top-level
        with self.assertRaises(ValueError):
            FloorplanConfig.from_dict("bad")  # type: ignore[arg-type]

        # Malformed meta fields
        bad_meta_cases: List[Any] = [
            "bad_meta",
            None,
            {"units_per_meter": 0},
            {"units_per_meter": -100.0},
            {"units_per_meter": float("nan")},
            {"units_per_meter": float("inf")},
            {"units_per_meter": True},
            {"units_per_meter": False},
            {"units_per_meter": "100"},
            {"ceiling_z_m": 0},
            {"ceiling_z_m": -2.6},
            {"ceiling_z_m": float("nan")},
            {"ceiling_z_m": float("inf")},
            {"ceiling_z_m": True},
            {"planRev": True},
            {"planRev": "20261112"},
            {"grid": 0},
            {"grid": False},
            {"name": ""},
            {"name": 42},
        ]
        for bad_meta in bad_meta_cases:
            payload = dict(valid_fp, meta=bad_meta)
            with self.assertRaises(ValueError, msg=f"meta should reject {bad_meta!r}"):
                FloorplanConfig.from_dict(payload)

        # Malformed tablet_anchor
        for bad_tablet in (
            None,
            "bad",
            [8.5, 5.5, 0.9],
            {"x": 8.5, "y": 5.5},
            {"x": float("nan"), "y": 5.5, "z": 0.9},
            {"x": True, "y": 5.5, "z": 0.9},
        ):
            payload = dict(valid_fp, tablet_anchor=bad_tablet)
            with self.assertRaises(ValueError, msg=f"tablet_anchor should reject {bad_tablet!r}"):
                FloorplanConfig.from_dict(payload)

        # Malformed rooms
        for bad_rooms in (
            None,
            "not_a_list",
            [],
            ["not_a_mapping"],
            [{"name": "Kitchen", "p": [[0, 0], [100, 0], [100, 100]]}],
            [{"id": "kitchen", "name": "", "p": [[0, 0], [100, 0], [100, 100]]}],
            [{"id": "kitchen", "name": "Kitchen", "p": [[0, 0], [100, 0]]}],
            [{"id": "kitchen", "name": "Kitchen", "p": "not_a_poly"}],
            [{"id": "kitchen", "name": "Kitchen", "p": [[0, 0], [100], [100, 100]]}],
            [{"id": "kitchen", "name": "Kitchen", "p": [[0, 0], [float("nan"), 0], [100, 100]]}],
            [{"id": "kitchen", "name": "Kitchen", "p": [[0, 0], [True, 0], [100, 100]]}],
            [
                {"id": "kitchen", "name": "Kitchen", "p": [[0, 0], [100, 0], [100, 100]]},
                {"id": "kitchen", "name": "Dup", "p": [[0, 0], [100, 0], [100, 100]]},
            ],
        ):
            payload = dict(valid_fp, rooms=bad_rooms)
            with self.assertRaises(ValueError, msg=f"rooms should reject {bad_rooms!r}"):
                FloorplanConfig.from_dict(payload)

        # Malformed ap_anchors
        for bad_aps in (
            None,
            "not_a_dict",
            {"aa:bb:cc:dd:ee:01": "not_a_dict"},
            {"aa:bb:cc:dd:ee:01": {"x": 1.0, "y": 2.0}},
            {"aa:bb:cc:dd:ee:01": {"x": 1.0, "y": float("inf"), "z": 1.0}},
        ):
            payload = dict(valid_fp, ap_anchors=bad_aps)
            with self.assertRaises(ValueError, msg=f"ap_anchors should reject {bad_aps!r}"):
                FloorplanConfig.from_dict(payload)

    def test_scorer_guards_corrupted_floorplan_quiet_baseline_and_bssid_profiles(self) -> None:
        now = 1_750_000_000.0
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=True)
        live = {
            b: (
                {"rssi_dbm": -66.0, "variance_dbm2": 4.0}
                if i == 0
                else {"rssi_dbm": -58.0, "variance_dbm2": 0.05}
            )
            for i, b in enumerate(bssids)
        }

        # 1. Corrupted calibration["floorplan"] falls back to default floorplan and UNCALIBRATED STANDBY
        bad_fp_cal = json.loads(json.dumps(cal))
        bad_fp_cal["floorplan"]["meta"]["units_per_meter"] = 0
        scorer = RoomOccupancyScorer(calibration=bad_fp_cal)
        self.assertIsNone(scorer.calibration)
        self.assertEqual(len(scorer.floorplan.rooms), 8)
        res = scorer.score(live, sample_ts=now, now=now)
        self.assertEqual(res["overall_state"], STATE_STANDBY)
        self.assertEqual(res["reason"], REASON_UNCALIBRATED)
        self.assertIsNone(res["active_room"])

        # 2. Malformed quiet_baseline entries are skipped cleanly instead of raising
        bad_quiet_entries: List[Any] = [
            "corrupted_entry",
            {},
            {"mean_rssi_dbm": "bad", "variance_dbm2": 0.1, "std_dbm": 0.3},
            {"mean_rssi_dbm": True, "variance_dbm2": 0.1, "std_dbm": 0.3},
            {"mean_rssi_dbm": -58.0, "variance_dbm2": -0.5, "std_dbm": 0.3},
            {"mean_rssi_dbm": -58.0, "variance_dbm2": float("nan"), "std_dbm": 0.3},
            {"mean_rssi_dbm": -58.0, "variance_dbm2": 0.1, "std_dbm": float("inf")},
            {"mean_rssi_dbm": -58.0, "variance_dbm2": 0.1, "std_dbm": False},
        ]
        for idx, bad_q in enumerate(bad_quiet_entries):
            bad_q_cal = json.loads(json.dumps(cal))
            bad_q_cal["quiet_baseline"] = {b: bad_q for b in bssids}
            q_scorer = RoomOccupancyScorer(floorplan=fp, calibration=bad_q_cal)
            q_res = q_scorer.score(live, sample_ts=now, now=now)
            self.assertEqual(
                q_res["overall_state"],
                STATE_STANDBY,
                f"quiet_baseline case {idx} ({bad_q!r}) should degrade to STANDBY",
            )
            self.assertIsNone(q_res["active_room"])

        # 3. Malformed bssid_profiles perturbation_score values (bool, NaN, inf, neg, str, None) are skipped
        for bad_pert in (True, False, float("nan"), float("inf"), -1.0, "bad", None):
            bad_p_cal = json.loads(json.dumps(cal))
            for room_prof in bad_p_cal["rooms"].values():
                for b_prof in room_prof["bssid_profiles"].values():
                    b_prof["perturbation_score"] = bad_pert
            p_scorer = RoomOccupancyScorer(floorplan=fp, calibration=bad_p_cal)
            p_res = p_scorer.score(live, sample_ts=now, now=now)
            self.assertEqual(
                p_res["overall_state"],
                STATE_STANDBY,
                f"perturbation_score={bad_pert!r} should degrade to STANDBY",
            )
            self.assertEqual(p_res["reason"], REASON_UNCALIBRATED)
            self.assertIsNone(p_res["active_room"])

    def test_worker_survives_all_7_calibration_mutations_and_recovers(self) -> None:
        now = 1_750_000_000.0
        _, valid_cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=True)
        # Live observation matching room 0 ('closet')
        live_closet = {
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

        def _mut_units_zero(c: Dict[str, Any]) -> None:
            c["floorplan"]["meta"]["units_per_meter"] = 0

        def _mut_meta_bad(c: Dict[str, Any]) -> None:
            c["floorplan"]["meta"] = "corrupted_meta"

        def _mut_tablet_anchor_bad(c: Dict[str, Any]) -> None:
            c["floorplan"]["tablet_anchor"] = {"x": "not_a_float"}

        def _mut_rooms_bad(c: Dict[str, Any]) -> None:
            c["floorplan"]["rooms"] = "not_a_list"

        def _mut_ap_anchors_bad(c: Dict[str, Any]) -> None:
            c["floorplan"]["ap_anchors"][bssids[0]] = {"x": 1.0}

        def _mut_quiet_baseline_bad(c: Dict[str, Any]) -> None:
            for b in list(c["quiet_baseline"].keys()):
                c["quiet_baseline"][b] = {"mean_rssi_dbm": "bad", "variance_dbm2": "bad"}

        def _mut_bssid_profile_bad(c: Dict[str, Any]) -> None:
            for room_prof in c["rooms"].values():
                for b_prof in room_prof["bssid_profiles"].values():
                    b_prof["perturbation_score"] = "not_a_number"

        mutations = [
            ("units_per_meter_zero", _mut_units_zero, REASON_UNCALIBRATED),
            ("meta_non_mapping", _mut_meta_bad, REASON_UNCALIBRATED),
            ("tablet_anchor_invalid", _mut_tablet_anchor_bad, REASON_UNCALIBRATED),
            ("rooms_non_list", _mut_rooms_bad, REASON_UNCALIBRATED),
            ("ap_anchor_missing_coords", _mut_ap_anchors_bad, REASON_UNCALIBRATED),
            ("quiet_baseline_malformed", _mut_quiet_baseline_bad, REASON_UNCALIBRATED),
            ("bssid_profile_perturbation_str", _mut_bssid_profile_bad, REASON_UNCALIBRATED),
        ]

        out_dir = self.tmpdir / "worker_mutations"
        out_dir.mkdir()
        cal_path = out_dir / "room_calibration.json"
        worker = rfmap_worker.RfmapInferenceWorker(out_dir=out_dir)

        for idx, (label, mutator, expected_reason) in enumerate(mutations):
            tick_ts = now + idx * 10.0

            # 1. Start from valid calibration -> OCCUPIED in closet
            write_json_atomic(cal_path, valid_cal)
            ok_res = worker.run_once(live_closet, sample_ts=tick_ts, now=tick_ts)
            self.assertEqual(ok_res["overall_state"], STATE_OCCUPIED, label)
            self.assertEqual(ok_res["active_room"], "closet", label)

            # 2. Corrupt room_calibration.json -> STANDBY without crashing
            mutated = json.loads(json.dumps(valid_cal))
            mutator(mutated)
            write_json_atomic(cal_path, mutated)

            bad_res = worker.run_once(live_closet, sample_ts=tick_ts + 2.0, now=tick_ts + 2.0)
            self.assertEqual(bad_res["overall_state"], STATE_STANDBY, label)
            self.assertEqual(bad_res["reason"], expected_reason, label)
            self.assertIsNone(bad_res["active_room"], label)
            self.assertEqual(len(bad_res["rooms"]), 8, label)

            saved = load_json_opt(out_dir / "occupancy_state.json")
            self.assertIsNotNone(saved)
            assert saved is not None
            self.assertEqual(saved["overall_state"], STATE_STANDBY, label)
            self.assertEqual(saved["reason"], expected_reason, label)

            # 3. Restore valid room_calibration.json -> recovers cleanly back to OCCUPIED
            write_json_atomic(cal_path, valid_cal)
            rec_res = worker.run_once(live_closet, sample_ts=tick_ts + 4.0, now=tick_ts + 4.0)
            self.assertEqual(rec_res["overall_state"], STATE_OCCUPIED, label)
            self.assertEqual(rec_res["active_room"], "closet", label)

        # Verify state transitions were recorded in occupancy_events.jsonl
        events_lines = (out_dir / "occupancy_events.jsonl").read_text(encoding="utf-8").splitlines()
        events = [json.loads(line) for line in events_lines if line.strip()]
        states = [ev["overall_state"] for ev in events]
        self.assertIn(STATE_OCCUPIED, states)
        self.assertIn(STATE_STANDBY, states)
        # First tick OCCUPIED, then for each of 7 mutations: STANDBY -> OCCUPIED
        self.assertEqual(len(events), 1 + 2 * len(mutations))

    def test_worker_run_once_catches_unexpected_calibration_exceptions_and_writes_standby(
        self,
    ) -> None:
        now = 1_750_000_000.0
        out_dir = self.tmpdir / "worker_exc_fallback"
        out_dir.mkdir()
        explicit_fp = FloorplanConfig.default(ceiling_z_m=3.1)
        worker = rfmap_worker.RfmapInferenceWorker(
            out_dir=out_dir,
            floorplan=explicit_fp,
        )

        for exc in (
            ValueError("bad value"),
            TypeError("bad type"),
            KeyError("missing_key"),
            ZeroDivisionError("div by zero"),
        ):
            with mock.patch.object(worker, "_build_scorer", side_effect=exc):
                res = worker.run_once(
                    {"aa:bb:cc:dd:ee:01": {"rssi_dbm": -60.0, "variance_dbm2": 0.1}},
                    sample_ts=now,
                    now=now,
                )
            self.assertEqual(res["overall_state"], STATE_STANDBY)
            self.assertEqual(res["reason"], REASON_UNCALIBRATED)
            self.assertIsNone(res["active_room"])
            self.assertEqual(res["ceiling_z_m"], 3.1)
            self.assertEqual(len(res["rooms"]), 8)
            for room_entry in res["rooms"]:
                self.assertEqual(room_entry["state"], STATE_STANDBY)
                self.assertEqual(room_entry["reason"], REASON_UNCALIBRATED)
                self.assertIsNone(room_entry["probability"])

            saved = load_json_opt(out_dir / "occupancy_state.json")
            self.assertIsNotNone(saved)
            assert saved is not None
            self.assertEqual(saved["overall_state"], STATE_STANDBY)
            self.assertEqual(saved["reason"], REASON_UNCALIBRATED)

    def test_gate_2_wall_clock_freshness_bounds_and_consistency(self) -> None:
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=True)
        now = 1_750_000_000.0
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        live_quiet = scorer.score(
            {b: {"rssi_dbm": -58.0, "variance_dbm2": 0.04} for b in bssids},
            sample_ts=now - 1.0,
            now=now,
        )
        live_occupied = scorer.score(
            {
                b: (
                    {"rssi_dbm": -66.0, "variance_dbm2": 3.5}
                    if idx == 0
                    else {"rssi_dbm": -58.0, "variance_dbm2": 0.04}
                )
                for idx, b in enumerate(bssids)
            },
            sample_ts=now - 1.0,
            now=now,
        )
        self.assertEqual(live_occupied["overall_state"], STATE_OCCUPIED)
        occupied_room_id = live_occupied["active_room"]
        self.assertIsInstance(occupied_room_id, str)

        def _eval_case(
            name: str,
            cal_obj: Dict[str, Any],
            state_obj: Dict[str, Any],
            *,
            eval_now: Optional[float] = now,
            max_state_age_s: float = 30.0,
        ) -> Dict[str, Any]:
            d = self.tmpdir / f"g2_hardened_{name}"
            d.mkdir()
            write_json_atomic(d / "room_calibration.json", cal_obj)
            write_json_atomic(d / "occupancy_state.json", state_obj)
            return rfmap_gates.evaluate_gate_2(
                d, now=eval_now, max_state_age_s=max_state_age_s
            )

        # 1. Invalid now / max_state_age_s inputs raise ValueError cleanly
        empty_dir = self.tmpdir / "g2_invalid_args"
        empty_dir.mkdir()
        for bad_now in (0.0, -10.0, float("nan"), float("inf"), float("-inf"), True, False):
            with self.assertRaises(ValueError):
                rfmap_gates.evaluate_gate_2(empty_dir, now=bad_now)  # type: ignore[arg-type]
        for bad_age in (0.0, -1.0, float("nan"), float("inf"), float("-inf"), True, False):
            with self.assertRaises(ValueError):
                rfmap_gates.evaluate_gate_2(
                    empty_dir, now=now, max_state_age_s=bad_age  # type: ignore[arg-type]
                )

        # 2. Stale wall-clock ts & sample_ts (ts == sample_ts, but old relative to now) -> FAIL
        old_state = dict(live_quiet, ts=now - 31.0, sample_ts=now - 31.0)
        res_old = _eval_case("stale_wall_clock", cal, old_state)
        self.assertEqual(res_old["status"], "FAIL")
        self.assertIn("ts is stale", res_old["reason"])
        self.assertIn("sample_ts is stale", res_old["reason"])

        # 3. Future-skewed wall-clock ts & sample_ts -> FAIL
        future_wall = dict(live_quiet, ts=now + 31.0, sample_ts=now + 31.0)
        res_future = _eval_case("future_wall_clock", cal, future_wall)
        self.assertEqual(res_future["status"], "FAIL")
        self.assertIn("ts is in the future", res_future["reason"])
        self.assertIn("sample_ts is in the future", res_future["reason"])

        # 4. Exact boundary wall-clock age (== max_state_age_s) -> PASS
        boundary_state = dict(live_quiet, ts=now - 10.0, sample_ts=now - 30.0)
        res_boundary = _eval_case("boundary_age", cal, boundary_state, max_state_age_s=30.0)
        self.assertEqual(res_boundary["status"], "PASS", res_boundary)

        # 5. Live fresh time.time() default (now=None) -> PASS; old artifact with now=None -> FAIL
        fresh_now = time.time()
        fresh_live = scorer.score(
            {b: {"rssi_dbm": -58.0, "variance_dbm2": 0.04} for b in bssids},
            sample_ts=fresh_now - 0.5,
            now=fresh_now,
        )
        res_fresh = _eval_case("fresh_live_time", cal, fresh_live, eval_now=None)
        self.assertEqual(res_fresh["status"], "PASS", res_fresh)

        res_old_real_clock = _eval_case("old_real_clock", cal, live_quiet, eval_now=None)
        self.assertEqual(res_old_real_clock["status"], "FAIL")
        self.assertIn("ts is stale", res_old_real_clock["reason"])

        # 6. Out-of-range and bool probabilities -> FAIL; boundary 0.0 and 1.0 -> PASS
        for label, bad_prob in (
            ("neg", -99.5),
            ("neg_eps", -0.0001),
            ("gt_one", 1.0001),
            ("bool_true", True),
            ("bool_false", False),
        ):
            rooms_bad = [dict(r) for r in live_quiet["rooms"]]
            rooms_bad[0]["probability"] = bad_prob
            res_prob = _eval_case(f"bad_prob_{label}", cal, dict(live_quiet, rooms=rooms_bad))
            self.assertEqual(res_prob["status"], "FAIL", (label, res_prob))
            if isinstance(bad_prob, bool):
                self.assertIn("non-numeric probability", res_prob["reason"])
            else:
                self.assertIn("out-of-range probability", res_prob["reason"])

        # Single calibrated room with out-of-range probability is excluded from scored_calibrated_ids
        partial_cal = dict(cal)
        partial_cal["rooms"] = {"living_room": cal["rooms"]["living_room"]}
        partial_scorer = RoomOccupancyScorer(floorplan=fp, calibration=partial_cal)
        partial_quiet = partial_scorer.score(
            {b: {"rssi_dbm": -58.0, "variance_dbm2": 0.04} for b in bssids},
            sample_ts=now,
            now=now,
        )
        partial_bad_rooms = [dict(r) for r in partial_quiet["rooms"]]
        for r in partial_bad_rooms:
            if r["room_id"] == "living_room":
                r["probability"] = -0.5
        res_partial_oob = _eval_case(
            "partial_oob", partial_cal, dict(partial_quiet, rooms=partial_bad_rooms)
        )
        self.assertEqual(res_partial_oob["status"], "FAIL")
        self.assertIn("out-of-range probability", res_partial_oob["reason"])
        self.assertIn("zero calibrated rooms scored", res_partial_oob["reason"])

        # Boundary probabilities 0.0 and 1.0 -> PASS
        boundary_prob_rooms = [dict(r) for r in live_occupied["rooms"]]
        for r in boundary_prob_rooms:
            r["probability"] = 1.0 if r["room_id"] == occupied_room_id else 0.0
        res_prob_bounds = _eval_case(
            "valid_prob_bounds", cal, dict(live_occupied, rooms=boundary_prob_rooms)
        )
        self.assertEqual(res_prob_bounds["status"], "PASS", res_prob_bounds)

        # 7. Cross-field consistency: OCCUPIED requires active_room to be a calibrated OCCUPIED room
        for label, bad_active in (
            ("none", None),
            ("int", 123),
            ("list", [occupied_room_id]),
            ("unknown", "garage"),
        ):
            res_act = _eval_case(
                f"occ_active_{label}", cal, dict(live_occupied, active_room=bad_active)
            )
            self.assertEqual(res_act["status"], "FAIL", (label, res_act))
            self.assertIn("active_room", res_act["reason"])

        # active_room pointing to a calibrated QUIET room -> FAIL
        quiet_other_id = next(
            r["room_id"] for r in live_occupied["rooms"] if r["room_id"] != occupied_room_id
        )
        res_act_quiet = _eval_case(
            "occ_active_quiet_room", cal, dict(live_occupied, active_room=quiet_other_id)
        )
        self.assertEqual(res_act_quiet["status"], "FAIL")
        self.assertIn("active_room", res_act_quiet["reason"])

        # active_room pointing to a calibrated STANDBY room -> FAIL
        standby_rooms = [dict(r) for r in live_occupied["rooms"]]
        for r in standby_rooms:
            if r["room_id"] == quiet_other_id:
                r["state"] = STATE_STANDBY
                r["reason"] = REASON_NO_OVERLAPPING_BSSIDS
                r["probability"] = None
                r["matched_bssids"] = 0
        res_act_standby = _eval_case(
            "occ_active_standby_room",
            cal,
            dict(live_occupied, active_room=quiet_other_id, rooms=standby_rooms),
        )
        self.assertEqual(res_act_standby["status"], "FAIL")
        self.assertIn("active_room", res_act_standby["reason"])

        # active_room pointing to an uncalibrated room -> FAIL
        partial_occ_rooms = [dict(r) for r in partial_quiet["rooms"]]
        for r in partial_occ_rooms:
            if r["room_id"] == "living_room":
                r["state"] = STATE_OCCUPIED
                r["probability"] = 0.9
        res_act_uncal = _eval_case(
            "occ_active_uncal_room",
            partial_cal,
            dict(
                partial_quiet,
                overall_state=STATE_OCCUPIED,
                active_room="closet",
                rooms=partial_occ_rooms,
            ),
        )
        self.assertEqual(res_act_uncal["status"], "FAIL")
        self.assertIn("not a calibrated room", res_act_uncal["reason"])

        # Multiple calibrated rooms OCCUPIED with active_room naming one of them -> PASS
        multi_occ_rooms = [dict(r) for r in live_occupied["rooms"]]
        for r in multi_occ_rooms:
            if r["room_id"] == quiet_other_id:
                r["state"] = STATE_OCCUPIED
                r["probability"] = 0.75
        res_multi_occ = _eval_case(
            "multi_occ_pass",
            cal,
            dict(live_occupied, active_room=quiet_other_id, rooms=multi_occ_rooms),
        )
        self.assertEqual(res_multi_occ["status"], "PASS", res_multi_occ)

        # 8. Cross-field consistency: QUIET requires active_room=None and zero OCCUPIED rooms
        res_quiet_active = _eval_case(
            "quiet_with_active_room", cal, dict(live_quiet, active_room="living_room")
        )
        self.assertEqual(res_quiet_active["status"], "FAIL")
        self.assertIn("active_room=None", res_quiet_active["reason"])

        quiet_contradict_rooms = [dict(r) for r in live_quiet["rooms"]]
        quiet_contradict_rooms[0]["state"] = STATE_OCCUPIED
        res_quiet_occ_room = _eval_case(
            "quiet_with_occupied_room",
            cal,
            dict(live_quiet, active_room=None, rooms=quiet_contradict_rooms),
        )
        self.assertEqual(res_quiet_occ_room["status"], "FAIL")
        self.assertIn("contradicts OCCUPIED room(s)", res_quiet_occ_room["reason"])

        # 9. Exact 0e837c6f reproduction: 3+ year old contradictory state with probability=-99.5 -> FAIL
        repro_rooms = [dict(r) for r in partial_quiet["rooms"]]
        for r in repro_rooms:
            if r["room_id"] == "living_room":
                r["state"] = STATE_QUIET
                r["probability"] = -99.5
        repro_state = dict(
            partial_quiet,
            ts=1_700_000_000.0,
            sample_ts=1_700_000_000.0,
            overall_state=STATE_OCCUPIED,
            active_room=None,
            rooms=repro_rooms,
        )
        res_repro = _eval_case("repro_0e837c6f", partial_cal, repro_state, eval_now=None)
        self.assertEqual(res_repro["status"], "FAIL")
        self.assertIn("ts is stale", res_repro["reason"])
        self.assertIn("out-of-range probability", res_repro["reason"])
        self.assertIn("active_room", res_repro["reason"])

    def test_nonfinite_and_bool_sample_ts_fail_closed_in_parser_scorer_and_worker(
        self,
    ) -> None:
        now = 1_750_000_000.0
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=True)
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        live_closet = {
            b: (
                {"rssi_dbm": -66.0, "variance_dbm2": 4.0}
                if i == 0
                else (
                    {"rssi_dbm": -59.5, "variance_dbm2": 0.16}
                    if i == 1
                    else {"rssi_dbm": -58.0, "variance_dbm2": 0.06}
                )
            )
            for i, b in enumerate(bssids)
        }

        def _parse_strict_rfc8259_json(raw_text: str) -> Dict[str, Any]:
            def _reject_constant(token: str) -> Any:
                raise AssertionError(f"Non-RFC-8259 JSON constant emitted: {token}")

            parsed = json.loads(raw_text, parse_constant=_reject_constant)
            self.assertIsInstance(parsed, dict)
            return parsed

        # Sanity check: valid finite timestamp scores OCCUPIED in closet
        valid_res = scorer.score(live_closet, sample_ts=now, now=now)
        self.assertEqual(valid_res["overall_state"], STATE_OCCUPIED)
        self.assertEqual(valid_res["active_room"], "closet")
        self.assertEqual(valid_res["sample_ts"], now)

        # 1. parse_finite_timestamp accepts finite numbers/numeric strings (including 0.0)
        for raw_ok, expected in (
            (0, 0.0),
            (0.0, 0.0),
            ("0", 0.0),
            (now, now),
            (str(now), now),
            (-12.5, -12.5),
        ):
            self.assertEqual(parse_finite_timestamp(raw_ok), expected, f"raw_ok={raw_ok!r}")

        invalid_ts_values: Tuple[Any, ...] = (
            "nan",
            "NaN",
            "inf",
            "-inf",
            "Infinity",
            "-Infinity",
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
            None,
            "not_a_number",
        )

        # 2. parse_finite_timestamp and parse_live_snapshot reject non-finite and bool timestamps
        for bad_ts in invalid_ts_values:
            self.assertIsNone(
                parse_finite_timestamp(bad_ts), f"parse_finite_timestamp({bad_ts!r}) should be None"
            )
            obs_ts, parsed_ts = rfmap_worker.parse_live_snapshot(
                {"ts": bad_ts, "bssids": live_closet}
            )
            self.assertIsNotNone(obs_ts)
            self.assertIsNone(parsed_ts, f"parse_live_snapshot(ts={bad_ts!r}) should return None")

            obs_sts, parsed_sts = rfmap_worker.parse_live_snapshot(
                {"sample_ts": bad_ts, "ts": now, "bssids": live_closet}
            )
            self.assertIsNotNone(obs_sts)
            self.assertIsNone(
                parsed_sts,
                f"parse_live_snapshot(sample_ts={bad_ts!r}, ts=now) should fail closed to None",
            )

        # 3. RoomOccupancyScorer.score fails closed to STANDBY (NO_RF_INPUT) with sample_ts=None
        for bad_ts in invalid_ts_values:
            res = scorer.score(live_closet, sample_ts=bad_ts, now=now)
            self.assertEqual(res["overall_state"], STATE_STANDBY, f"bad_ts={bad_ts!r}")
            self.assertEqual(res["reason"], REASON_NO_RF_INPUT, f"bad_ts={bad_ts!r}")
            self.assertIsNone(res["sample_ts"], f"bad_ts={bad_ts!r}")
            self.assertIsNone(res["active_room"], f"bad_ts={bad_ts!r}")
            self.assertIsNone(res["perturbation_energy"], f"bad_ts={bad_ts!r}")
            self.assertEqual(len(res["rooms"]), 8)
            for room_entry in res["rooms"]:
                self.assertEqual(room_entry["state"], STATE_STANDBY)
                self.assertEqual(room_entry["reason"], REASON_NO_RF_INPUT)
                self.assertIsNone(room_entry["probability"])
            # Must be strictly RFC 8259 JSON serializable
            json.dumps(res, allow_nan=False)

            # Also verify missing observations + invalid sample_ts does not leak NaN/Inf/1.0
            res_empty = scorer.score(None, sample_ts=bad_ts, now=now)
            self.assertEqual(res_empty["overall_state"], STATE_STANDBY)
            self.assertEqual(res_empty["reason"], REASON_NO_RF_INPUT)
            self.assertIsNone(res_empty["sample_ts"])
            json.dumps(res_empty, allow_nan=False)

        # 4. Finite out-of-window sample_ts=0.0 remains valid and triggers STALE_RF_INPUT
        obs_zero, ts_zero = rfmap_worker.parse_live_snapshot(
            {"ts": 0.0, "bssids": live_closet}
        )
        self.assertEqual(ts_zero, 0.0)
        res_zero = scorer.score(obs_zero, sample_ts=ts_zero, now=now)
        self.assertEqual(res_zero["overall_state"], STATE_STANDBY)
        self.assertEqual(res_zero["reason"], REASON_STALE_RF_INPUT)
        self.assertEqual(res_zero["sample_ts"], 0.0)

        # 5. RfmapInferenceWorker.run_once writes strict RFC 8259 JSON for all invalid timestamps
        out_dir = self.tmpdir / "worker_bad_sample_ts"
        out_dir.mkdir()
        write_json_atomic(out_dir / "room_calibration.json", cal)
        worker = rfmap_worker.RfmapInferenceWorker(out_dir=out_dir)

        for bad_ts in ("nan", "inf", "-inf", float("nan"), float("inf"), float("-inf"), True, False):
            # Direct worker.run_once call with invalid sample_ts
            res_direct = worker.run_once(live_closet, sample_ts=bad_ts, now=now)
            self.assertEqual(res_direct["overall_state"], STATE_STANDBY, f"direct bad_ts={bad_ts!r}")
            self.assertEqual(res_direct["reason"], REASON_NO_RF_INPUT, f"direct bad_ts={bad_ts!r}")
            self.assertIsNone(res_direct["sample_ts"], f"direct bad_ts={bad_ts!r}")

            raw_disk = (out_dir / "occupancy_state.json").read_text(encoding="utf-8")
            parsed_disk = _parse_strict_rfc8259_json(raw_disk)
            self.assertEqual(parsed_disk["overall_state"], STATE_STANDBY)
            self.assertEqual(parsed_disk["reason"], REASON_NO_RF_INPUT)
            self.assertIsNone(parsed_disk["sample_ts"])

            # Parsed snapshot -> worker.run_once flow
            obs_parsed, ts_parsed = rfmap_worker.parse_live_snapshot(
                {"ts": bad_ts, "bssids": live_closet}
            )
            res_parsed = worker.run_once(obs_parsed, sample_ts=ts_parsed, now=now)
            self.assertEqual(res_parsed["overall_state"], STATE_STANDBY)
            self.assertEqual(res_parsed["reason"], REASON_NO_RF_INPUT)
            self.assertIsNone(res_parsed["sample_ts"])
            parsed_disk2 = _parse_strict_rfc8259_json(
                (out_dir / "occupancy_state.json").read_text(encoding="utf-8")
            )
            self.assertIsNone(parsed_disk2["sample_ts"])

            # Standby uncalibrated exception fallback also sanitizes sample_ts via shared helper
            with mock.patch.object(worker, "_build_scorer", side_effect=ValueError("boom")):
                res_fallback = worker.run_once(live_closet, sample_ts=bad_ts, now=now)
            self.assertEqual(res_fallback["overall_state"], STATE_STANDBY)
            self.assertEqual(res_fallback["reason"], REASON_UNCALIBRATED)
            self.assertIsNone(res_fallback["sample_ts"])
            parsed_fallback = _parse_strict_rfc8259_json(
                (out_dir / "occupancy_state.json").read_text(encoding="utf-8")
            )
            self.assertIsNone(parsed_fallback["sample_ts"])

    def test_build_room_profile_validates_quiet_baseline_entries(self) -> None:
        b_valid = "aa:bb:cc:dd:ee:01"
        b_bad = "aa:bb:cc:dd:ee:02"
        frames = [
            {"bssids": {b_valid: -65.0 + (i % 2) * 1.0, b_bad: -62.0}}
            for i in range(6)
        ]

        # 1. Non-mapping quiet_baseline returns uncalibrated profile instead of raising
        for bad_qb in (None, [], "corrupt", 42):
            with self.subTest(quiet_baseline=bad_qb):
                prof = build_room_profile("kitchen", frames, bad_qb)  # type: ignore[arg-type]
                self.assertFalse(prof["calibrated"])
                self.assertEqual(prof["bssid_profiles"], {})
                self.assertEqual(prof["sample_count"], 0)

        # 2. Malformed quiet_baseline entries are skipped cleanly
        malformed_entries: List[Any] = [
            "corrupt",
            None,
            [],
            123,
            {},
            {"mean_rssi_dbm": "NaN", "variance_dbm2": 0.1, "std_dbm": 0.3},
            {"mean_rssi_dbm": float("nan"), "variance_dbm2": 0.1, "std_dbm": 0.3},
            {"mean_rssi_dbm": float("inf"), "variance_dbm2": 0.1, "std_dbm": 0.3},
            {"mean_rssi_dbm": float("-inf"), "variance_dbm2": 0.1, "std_dbm": 0.3},
            {"mean_rssi_dbm": -58.0, "variance_dbm2": float("nan"), "std_dbm": 0.3},
            {"mean_rssi_dbm": -58.0, "variance_dbm2": float("inf"), "std_dbm": 0.3},
            {"mean_rssi_dbm": -58.0, "variance_dbm2": 0.1, "std_dbm": float("nan")},
            {"mean_rssi_dbm": -58.0, "variance_dbm2": 0.1, "std_dbm": float("inf")},
            {"mean_rssi_dbm": True, "variance_dbm2": 0.1, "std_dbm": 0.3},
            {"mean_rssi_dbm": False, "variance_dbm2": 0.1, "std_dbm": 0.3},
            {"mean_rssi_dbm": True, "variance_dbm2": -5.0},
            {"mean_rssi_dbm": -58.0, "variance_dbm2": True, "std_dbm": 0.3},
            {"mean_rssi_dbm": -58.0, "variance_dbm2": 0.1, "std_dbm": False},
            {"mean_rssi_dbm": -58.0, "variance_dbm2": -0.5, "std_dbm": 0.3},
            {"mean_rssi_dbm": -58.0, "variance_dbm2": 0.1, "std_dbm": -0.2},
            {"mean_rssi_dbm": 0.0, "variance_dbm2": 0.1, "std_dbm": 0.3},
            {"mean_rssi_dbm": -150.0, "variance_dbm2": 0.1, "std_dbm": 0.3},
        ]
        for idx, bad_entry in enumerate(malformed_entries):
            with self.subTest(case=idx, bad_entry=bad_entry):
                prof = build_room_profile(
                    "kitchen",
                    frames,
                    {b_valid: bad_entry, b_bad: bad_entry},
                )
                self.assertFalse(prof["calibrated"])
                self.assertEqual(prof["bssid_profiles"], {})
                self.assertEqual(prof["sample_count"], 0)

        # 3. Mixed valid and malformed BSSIDs: malformed skipped, valid preserved accurately
        mixed_frames = [
            {"bssids": {b_valid: -65.0 + (i % 2) * 1.0, b_bad: -62.0}}
            for i in range(6)
        ] + [{"bssids": {b_bad: -62.0}} for _ in range(4)]  # b_bad has 10 samples > b_valid's 6
        valid_q_entry = {"mean_rssi_dbm": -58.0, "variance_dbm2": 0.25, "std_dbm": 0.5}
        mixed_prof = build_room_profile(
            "kitchen",
            mixed_frames,
            {b_valid: valid_q_entry, b_bad: {"mean_rssi_dbm": True, "variance_dbm2": -5.0}},
        )
        clean_prof = build_room_profile("kitchen", mixed_frames, {b_valid: valid_q_entry})
        self.assertTrue(mixed_prof["calibrated"])
        self.assertEqual(list(mixed_prof["bssid_profiles"].keys()), [b_valid])
        self.assertEqual(mixed_prof["sample_count"], 6)
        self.assertEqual(
            mixed_prof["bssid_profiles"][b_valid],
            clean_prof["bssid_profiles"][b_valid],
        )

        # 4. Valid entry omitting optional variance_dbm2 / std_dbm uses _parse_quiet_baseline_entry defaults
        minimal_qb = {b_valid: {"mean_rssi_dbm": -58.0}}
        minimal_prof = build_room_profile("kitchen", frames, minimal_qb)
        self.assertTrue(minimal_prof["calibrated"])
        self.assertTrue(is_room_calibrated(minimal_prof, minimal_qb))
        self.assertAlmostEqual(
            minimal_prof["bssid_profiles"][b_valid]["delta_rssi_dbm"],
            -6.5,
            places=4,
        )

    def test_run_calibration_room_skips_malformed_quiet_baseline_and_preserves_standby(
        self,
    ) -> None:
        b1 = "11:22:33:44:55:01"
        b2 = "11:22:33:44:55:02"
        b3 = "11:22:33:44:55:03"
        room_frames = [
            {"bssids": {b1: -66.0 + (i % 2) * 1.0, b2: -63.0, b3: -64.0}}
            for i in range(6)
        ]

        # 1. All overlapping quiet_baseline entries malformed -> STANDBY without calling store.save
        all_bad_cases: List[Tuple[str, Dict[str, Any]]] = [
            ("non_mapping_string", {b1: "corrupt", b2: None}),
            ("nan_string_and_bool", {b1: {"mean_rssi_dbm": "NaN", "variance_dbm2": 0.1}, b2: {"mean_rssi_dbm": True, "variance_dbm2": -5.0}}),
            ("negative_var_and_std", {b1: {"mean_rssi_dbm": -58.0, "variance_dbm2": -1.0}, b2: {"mean_rssi_dbm": -58.0, "variance_dbm2": 0.1, "std_dbm": -0.5}}),
        ]
        for label, bad_qb in all_bad_cases:
            with self.subTest(case=label):
                case_dir = self.tmpdir / f"cal_bad_{label}"
                case_dir.mkdir()
                cal_path = case_dir / "room_calibration.json"
                fp = FloorplanConfig.default()
                initial_payload = {
                    "schema_version": SCHEMA_VERSION,
                    "created_utc": "2026-12-30T00:00:00Z",
                    "updated_utc": "2026-12-30T00:00:00Z",
                    "floorplan": fp.to_dict(),
                    "quiet_baseline_epoch": "epoch-bad-test",
                    "quiet_baseline": bad_qb,
                    "rooms": {},
                }
                write_json_atomic(cal_path, initial_payload)
                before_text = cal_path.read_text(encoding="utf-8")

                with mock.patch.object(
                    RoomCalibrationStore, "save", side_effect=AssertionError("save must not be called")
                ):
                    res = rfmap_calibrate.run_calibration(
                        mode="room",
                        room_id="kitchen",
                        calibration_path=cal_path,
                        frames=room_frames,
                    )

                self.assertEqual(res["status"], STATE_STANDBY)
                self.assertEqual(res["reason"], "INSUFFICIENT_ROOM_SAMPLES")
                self.assertEqual(res["room_id"], "kitchen")
                self.assertEqual(res["bssids_matched"], 0)
                self.assertEqual(cal_path.read_text(encoding="utf-8"), before_text)

        # 2. Mixed valid and malformed quiet_baseline entries -> OK, persists only valid BSSID
        mixed_dir = self.tmpdir / "cal_mixed_qb"
        mixed_dir.mkdir()
        mixed_cal_path = mixed_dir / "room_calibration.json"
        fp = FloorplanConfig.default()
        mixed_qb = {
            b1: {"mean_rssi_dbm": -58.0, "variance_dbm2": 0.2, "std_dbm": math.sqrt(0.2)},
            b2: "corrupt",
            b3: {"mean_rssi_dbm": True, "variance_dbm2": -5.0},
        }
        write_json_atomic(
            mixed_cal_path,
            {
                "schema_version": SCHEMA_VERSION,
                "created_utc": "2026-12-30T00:00:00Z",
                "updated_utc": "2026-12-30T00:00:00Z",
                "floorplan": fp.to_dict(),
                "quiet_baseline_epoch": "epoch-mixed-test",
                "quiet_baseline": mixed_qb,
                "rooms": {},
            },
        )
        res_mixed = rfmap_calibrate.run_calibration(
            mode="room",
            room_id="kitchen",
            calibration_path=mixed_cal_path,
            frames=room_frames,
        )
        self.assertEqual(res_mixed["status"], "OK")
        self.assertEqual(res_mixed["room_id"], "kitchen")
        self.assertEqual(res_mixed["bssids_matched"], 1)
        self.assertEqual(res_mixed["sample_count"], 6)

        def _reject_json_constant(token: str) -> Any:
            raise ValueError(f"Non-standard JSON constant: {token}")

        saved_data = json.loads(
            mixed_cal_path.read_text(encoding="utf-8"),
            parse_constant=_reject_json_constant,
        )
        kitchen_prof = saved_data["rooms"]["kitchen"]
        self.assertTrue(kitchen_prof["calibrated"])
        self.assertEqual(list(kitchen_prof["bssid_profiles"].keys()), [b1])
        self.assertTrue(
            is_room_calibrated(
                kitchen_prof,
                saved_data["quiet_baseline"],
                quiet_baseline_epoch="epoch-mixed-test",
                expected_tablet_anchor=fp.tablet_anchor.to_dict(),
                expected_ceiling_z_m=fp.ceiling_z_m,
            )
        )


class TestCalibrationLockSerialization(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="rfmap_cal_lock_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    @staticmethod
    def _quiet_frames(bssids: List[str], rssi: float = -58.0, count: int = 5) -> List[Dict[str, Any]]:
        return [{"bssids": {b: rssi for b in bssids}} for _ in range(count)]

    @staticmethod
    def _room_frames(bssids: List[str], primary_idx: int, count: int = 5) -> List[Dict[str, Any]]:
        frames: List[Dict[str, Any]] = []
        for i in range(count):
            obs: Dict[str, float] = {}
            for idx, b in enumerate(bssids):
                if idx == primary_idx:
                    obs[b] = -66.0 + (i % 2) * 2.0
                else:
                    obs[b] = -58.0
            frames.append({"bssids": obs})
        return frames

    def test_store_lock_path_defaults_and_does_not_conflict_with_worker_lock(self) -> None:
        out_dir = self.tmpdir / "store_lock"
        cal_path = out_dir / "room_calibration.json"
        store = RoomCalibrationStore(cal_path)
        self.assertEqual(store.lock_path, out_dir / "room_calibration.lock")
        self.assertNotEqual(store.lock_path, out_dir / "rfmap.lock")

        custom_lock = self.tmpdir / "custom_cal.lock"
        custom_store = RoomCalibrationStore(cal_path, lock_path=custom_lock)
        self.assertEqual(custom_store.lock_path, custom_lock)

        # Holding the worker lock (rfmap.lock) must not block calibration
        bssids = ["aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"]
        worker_lock = LabInstanceLock(out_dir / "rfmap.lock")
        worker_lock.acquire()
        try:
            res = rfmap_calibrate.run_calibration(
                mode="quiet",
                calibration_path=cal_path,
                frames=self._quiet_frames(bssids),
            )
            self.assertEqual(res["status"], "OK")
        finally:
            worker_lock.release()

    def test_overlapping_run_calibration_calls_serialize_and_prevent_lost_updates(self) -> None:
        out_dir = self.tmpdir / "overlap_rmw"
        cal_path = out_dir / "room_calibration.json"
        bssids = ["aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"]

        # Seed quiet baseline first
        seed = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=cal_path,
            frames=self._quiet_frames(bssids, rssi=-58.0),
        )
        self.assertEqual(seed["status"], "OK")
        initial_epoch = seed["quiet_baseline_epoch"]

        # Pause thread 1 inside RoomCalibrationStore.save while it holds room_calibration.lock
        entered_save = threading.Event()
        release_save = threading.Event()
        orig_save = RoomCalibrationStore.save

        def _slow_save(store_self: RoomCalibrationStore, payload: Dict[str, Any]) -> None:
            entered_save.set()
            release_save.wait(timeout=5.0)
            orig_save(store_self, payload)

        t1_result: Dict[str, Any] = {}
        t1_exc: List[BaseException] = []

        def _run_kitchen() -> None:
            try:
                t1_result.update(
                    rfmap_calibrate.run_calibration(
                        mode="room",
                        calibration_path=cal_path,
                        frames=self._room_frames(bssids, primary_idx=0),
                        room_id="kitchen",
                    )
                )
            except BaseException as exc:  # pragma: no cover - diagnostic
                t1_exc.append(exc)

        with mock.patch.object(RoomCalibrationStore, "save", _slow_save):
            t1 = threading.Thread(target=_run_kitchen)
            t1.start()
            self.assertTrue(entered_save.wait(timeout=5.0), "thread 1 did not enter save()")

            # Concurrent room calibration must fail closed with STANDBY_LOCK_CONTENDED
            contended_room = rfmap_calibrate.run_calibration(
                mode="room",
                calibration_path=cal_path,
                frames=self._room_frames(bssids, primary_idx=1),
                room_id="bedroom",
            )
            self.assertEqual(contended_room["status"], STATE_STANDBY)
            self.assertEqual(contended_room["reason"], REASON_LOCK_CONTENDED)
            self.assertEqual(contended_room["owner_pid"], os.getpid())
            self.assertEqual(contended_room["lock_path"], str(out_dir / "room_calibration.lock"))
            self.assertEqual(contended_room["mode"], "room")
            self.assertEqual(contended_room["room_id"], "bedroom")
            self.assertEqual(contended_room["calibration_path"], str(cal_path))

            # Concurrent quiet recalibration must also fail closed without reverting baseline
            contended_quiet = rfmap_calibrate.run_calibration(
                mode="quiet",
                calibration_path=cal_path,
                frames=self._quiet_frames(bssids, rssi=-60.0),
            )
            self.assertEqual(contended_quiet["status"], STATE_STANDBY)
            self.assertEqual(contended_quiet["reason"], REASON_LOCK_CONTENDED)
            self.assertEqual(contended_quiet["mode"], "quiet")
            self.assertEqual(contended_quiet["lock_path"], str(out_dir / "room_calibration.lock"))
            self.assertEqual(contended_quiet["calibration_path"], str(cal_path))

            release_save.set()
            t1.join(timeout=5.0)

        self.assertFalse(t1_exc, f"unexpected error in thread 1: {t1_exc}")
        self.assertEqual(t1_result.get("status"), "OK")

        # Verify kitchen was persisted and quiet_baseline_epoch was not reverted
        saved = RoomCalibrationStore(cal_path).load()
        self.assertIsNotNone(saved)
        assert saved is not None
        self.assertIn("kitchen", saved["rooms"])
        self.assertNotIn("bedroom", saved["rooms"])
        self.assertEqual(saved["quiet_baseline_epoch"], initial_epoch)

        # Once thread 1 finishes, lock is released and bedroom calibration succeeds without dropping kitchen
        res_bedroom = rfmap_calibrate.run_calibration(
            mode="room",
            calibration_path=cal_path,
            frames=self._room_frames(bssids, primary_idx=1),
            room_id="bedroom",
        )
        self.assertEqual(res_bedroom["status"], "OK")
        saved_final = RoomCalibrationStore(cal_path).load()
        assert saved_final is not None
        self.assertIn("kitchen", saved_final["rooms"])
        self.assertIn("bedroom", saved_final["rooms"])

    def test_validation_runs_before_lock_acquisition(self) -> None:
        out_dir = self.tmpdir / "validate_first"
        cal_path = out_dir / "room_calibration.json"
        bssids = ["aa:bb:cc:dd:ee:01"]
        frames = self._quiet_frames(bssids)

        # Even with lock held, invalid min_samples, mode, and room_id raise ValueError immediately
        held = LabInstanceLock(RoomCalibrationStore(cal_path).lock_path)
        held.acquire()
        try:
            with self.assertRaises(ValueError):
                rfmap_calibrate.run_calibration(
                    mode="quiet",
                    calibration_path=cal_path,
                    frames=frames,
                    min_samples=1,
                )
            with self.assertRaises(ValueError):
                rfmap_calibrate.run_calibration(
                    mode="invalid_mode",
                    calibration_path=cal_path,
                    frames=frames,
                )
            with self.assertRaises(ValueError):
                rfmap_calibrate.run_calibration(
                    mode="room",
                    calibration_path=cal_path,
                    frames=frames,
                    room_id="nonexistent_room",
                )
        finally:
            held.release()

        # Without a pre-existing lock file, invalid inputs should not create the lock file
        fresh_dir = self.tmpdir / "validate_no_lock_created"
        fresh_cal = fresh_dir / "room_calibration.json"
        with self.assertRaises(ValueError):
            rfmap_calibrate.run_calibration(
                mode="bad",
                calibration_path=fresh_cal,
                frames=frames,
            )
        self.assertFalse((fresh_dir / "room_calibration.lock").exists())

    def test_cli_main_fails_fast_on_contention_before_sampling_and_holds_lock(self) -> None:
        out_dir = self.tmpdir / "cli_contended"
        cal_path = out_dir / "room_calibration.json"
        lock_path = RoomCalibrationStore(cal_path).lock_path
        bssids = ["aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"]

        # 1. Held lock -> main() skips live sampling and exits 1 with STANDBY JSON
        held = LabInstanceLock(lock_path)
        held.acquire()
        try:
            buf_json = io.StringIO()
            with (
                mock.patch.object(
                    rfmap_calibrate,
                    "collect_live_wpa_frames",
                    side_effect=AssertionError("live sampling must not run when contended"),
                ),
                contextlib.redirect_stdout(buf_json),
            ):
                rc_live = rfmap_calibrate.main(
                    ["--mode", "quiet", "--out-dir", str(out_dir), "--json"]
                )
            self.assertEqual(rc_live, 1)
            payload = json.loads(buf_json.getvalue())
            self.assertEqual(payload["status"], STATE_STANDBY)
            self.assertEqual(payload["reason"], REASON_LOCK_CONTENDED)
            self.assertEqual(payload["owner_pid"], os.getpid())
            self.assertEqual(payload["lock_path"], str(lock_path))
            self.assertEqual(payload["mode"], "quiet")
            self.assertEqual(payload["calibration_path"], str(cal_path))
            self.assertFalse(cal_path.exists())

            # Text mode also exits 1 and reports STANDBY_LOCK_CONTENDED without loading input file
            input_file = self.tmpdir / "unused_input.json"
            write_json_atomic(input_file, self._quiet_frames(bssids))
            buf_text = io.StringIO()
            with (
                mock.patch.object(
                    rfmap_calibrate,
                    "load_frames_from_file",
                    side_effect=AssertionError("input file must not be read when contended"),
                ),
                contextlib.redirect_stdout(buf_text),
            ):
                rc_text = rfmap_calibrate.main(
                    [
                        "--mode",
                        "room",
                        "--room-id",
                        "kitchen",
                        "--out-dir",
                        str(out_dir),
                        "--input-file",
                        str(input_file),
                    ]
                )
            self.assertEqual(rc_text, 1)
            self.assertIn(STATE_STANDBY, buf_text.getvalue())
            self.assertIn(REASON_LOCK_CONTENDED, buf_text.getvalue())
        finally:
            held.release()

        # 2. Normal live CLI run holds room_calibration.lock during live sampling and releases on exit
        lock_held_during_sample: List[bool] = []

        def _fake_collect(**_kwargs: Any) -> List[Dict[str, Any]]:
            probe = LabInstanceLock(lock_path)
            res = probe.try_acquire()
            lock_held_during_sample.append(
                (not res.acquired) and res.reason == REASON_LOCK_CONTENDED
            )
            probe.release()
            return self._quiet_frames(bssids)

        buf_ok = io.StringIO()
        with (
            mock.patch.object(
                rfmap_calibrate, "collect_live_wpa_frames", side_effect=_fake_collect
            ),
            contextlib.redirect_stdout(buf_ok),
        ):
            rc_ok = rfmap_calibrate.main(
                ["--mode", "quiet", "--out-dir", str(out_dir), "--json"]
            )
        self.assertEqual(rc_ok, 0)
        self.assertEqual(lock_held_during_sample, [True])
        self.assertEqual(json.loads(buf_ok.getvalue())["status"], "OK")

        # Lock must be released after main() returns
        probe_after = LabInstanceLock(lock_path)
        self.assertTrue(probe_after.try_acquire().acquired)
        probe_after.release()

    def test_lock_released_after_standby_and_errors(self) -> None:
        out_dir = self.tmpdir / "release_on_err"
        cal_path = out_dir / "room_calibration.json"
        lock_path = RoomCalibrationStore(cal_path).lock_path
        bssids = ["aa:bb:cc:dd:ee:01"]

        # 1. run_calibration STANDBY (insufficient samples) releases lock
        res_standby = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=cal_path,
            frames=[],
        )
        self.assertEqual(res_standby["status"], STATE_STANDBY)
        self.assertEqual(res_standby["reason"], "INSUFFICIENT_QUIET_SAMPLES")
        probe = LabInstanceLock(lock_path)
        self.assertTrue(probe.try_acquire().acquired)
        probe.release()

        # 2. run_calibration exception releases lock
        with mock.patch.object(
            RoomCalibrationStore, "save", side_effect=RuntimeError("disk full")
        ):
            with self.assertRaises(RuntimeError):
                rfmap_calibrate.run_calibration(
                    mode="quiet",
                    calibration_path=cal_path,
                    frames=self._quiet_frames(bssids),
                )
        probe2 = LabInstanceLock(lock_path)
        self.assertTrue(probe2.try_acquire().acquired)
        probe2.release()

        # 3. main() exception during live sampling releases lock
        with mock.patch.object(
            rfmap_calibrate,
            "collect_live_wpa_frames",
            side_effect=RuntimeError("wpa boom"),
        ):
            with self.assertRaises(RuntimeError):
                rfmap_calibrate.main(["--mode", "quiet", "--out-dir", str(out_dir)])
        probe3 = LabInstanceLock(lock_path)
        self.assertTrue(probe3.try_acquire().acquired)
        probe3.release()

    def test_symlink_lock_refusal_and_io_error_propagation(self) -> None:
        bssids = ["aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"]
        frames = self._quiet_frames(bssids)

        # 1. Unsafe symlink lockfile -> STANDBY_LOCK_UNSAFE_SYMLINK in run_calibration and main()
        sym_dir = self.tmpdir / "symlink_lock"
        sym_dir.mkdir()
        target = self.tmpdir / "symlink_target.txt"
        target.write_text("do-not-touch", encoding="utf-8")
        sym_cal = sym_dir / "room_calibration.json"
        sym_lock = sym_dir / "room_calibration.lock"
        sym_lock.symlink_to(target)

        res_sym = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=sym_cal,
            frames=frames,
        )
        self.assertEqual(res_sym["status"], STATE_STANDBY)
        self.assertEqual(res_sym["reason"], STANDBY_LOCK_UNSAFE_SYMLINK)
        self.assertEqual(res_sym["lock_path"], str(sym_lock))
        self.assertEqual(res_sym["mode"], "quiet")
        self.assertEqual(res_sym["calibration_path"], str(sym_cal))
        self.assertFalse(sym_cal.exists())
        self.assertEqual(target.read_text(encoding="utf-8"), "do-not-touch")

        buf_sym = io.StringIO()
        with (
            mock.patch.object(
                rfmap_calibrate,
                "collect_live_wpa_frames",
                side_effect=AssertionError("sampling must not run on unsafe symlink"),
            ),
            contextlib.redirect_stdout(buf_sym),
        ):
            rc_sym = rfmap_calibrate.main(
                ["--mode", "quiet", "--out-dir", str(sym_dir), "--json"]
            )
        self.assertEqual(rc_sym, 1)
        payload_sym = json.loads(buf_sym.getvalue())
        self.assertEqual(payload_sym["status"], STATE_STANDBY)
        self.assertEqual(payload_sym["reason"], STANDBY_LOCK_UNSAFE_SYMLINK)
        self.assertFalse(sym_cal.exists())

        # 2. Lock I/O error (parent path is a regular file) -> STANDBY_LOCK_IO_ERROR:*
        blocker = self.tmpdir / "file_not_dir"
        blocker.write_text("blocker", encoding="utf-8")
        bad_cal = blocker / "room_calibration.json"

        res_io = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=bad_cal,
            frames=frames,
        )
        self.assertEqual(res_io["status"], STATE_STANDBY)
        self.assertTrue(
            str(res_io["reason"]).startswith(STANDBY_LOCK_IO_ERROR_PREFIX),
            f"expected {STANDBY_LOCK_IO_ERROR_PREFIX}*, got {res_io['reason']!r}",
        )

        buf_io = io.StringIO()
        with (
            mock.patch.object(
                rfmap_calibrate,
                "collect_live_wpa_frames",
                side_effect=AssertionError("sampling must not run on lock IO error"),
            ),
            contextlib.redirect_stdout(buf_io),
        ):
            rc_io = rfmap_calibrate.main(
                ["--mode", "quiet", "--out-dir", str(blocker), "--json"]
            )
        self.assertEqual(rc_io, 1)
        payload_io = json.loads(buf_io.getvalue())
        self.assertEqual(payload_io["status"], STATE_STANDBY)
        self.assertTrue(
            str(payload_io["reason"]).startswith(STANDBY_LOCK_IO_ERROR_PREFIX),
            f"expected {STANDBY_LOCK_IO_ERROR_PREFIX}*, got {payload_io['reason']!r}",
        )

    def test_worker_run_once_survives_event_log_symlink_and_enospc_and_recovers(
        self,
    ) -> None:
        now = 1_750_000_000.0
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=False)
        out_dir = self.tmpdir / "worker_event_log_faults"
        out_dir.mkdir(parents=True, exist_ok=True)
        RoomCalibrationStore(out_dir / "room_calibration.json").save(cal)

        quiet_live = {
            b: {"rssi_dbm": -58.0, "variance_dbm2": 0.04} for b in bssids
        }

        def _occupied_live(room_id: str) -> Dict[str, Dict[str, float]]:
            room_idx = [r.room_id for r in fp.rooms].index(room_id)
            return {
                b: (
                    {"rssi_dbm": -66.0, "variance_dbm2": 4.0}
                    if b_idx == room_idx
                    else (
                        {"rssi_dbm": -59.5, "variance_dbm2": 0.16}
                        if b_idx == (room_idx + 1) % 8
                        else {"rssi_dbm": -58.0, "variance_dbm2": 0.06}
                    )
                )
                for b_idx, b in enumerate(bssids)
            }

        victim = self.tmpdir / "events_victim.txt"
        victim.write_text("DO_NOT_MODIFY\n", encoding="utf-8")
        events_path = out_dir / "occupancy_events.jsonl"
        os.symlink(victim, events_path)

        worker = rfmap_worker.RfmapInferenceWorker(
            out_dir=out_dir,
            floorplan=fp,
        )

        with mock.patch.object(
            rfmap_worker, "write_json_atomic", wraps=write_json_atomic
        ) as mock_write:
            # Cycle 1: symlinked event log fails non-fatally; state does NOT latch
            res1 = worker.run_once(quiet_live, sample_ts=now, now=now)
            self.assertEqual(mock_write.call_count, 1)
            self.assertEqual(res1["overall_state"], STATE_QUIET)
            self.assertIsNone(worker._last_overall_state)
            self.assertIsNone(worker._last_active_room)
            self.assertIsNone(worker._last_reason)
            self.assertEqual(res1["event_log"]["status"], EVENT_LOG_DEGRADED)
            self.assertEqual(res1["event_log"]["reason"], EVENT_LOG_UNSAFE_SYMLINK)
            self.assertEqual(res1["event_log"]["errno"], errno.ELOOP)
            self.assertEqual(res1["event_log"]["dropped_count"], 1)
            self.assertEqual(victim.read_text(encoding="utf-8"), "DO_NOT_MODIFY\n")

            persisted1 = load_json_opt(worker.state_path)
            assert persisted1 is not None
            self.assertEqual(persisted1["event_log"], res1["event_log"])

            # Cycle 2: same state while symlink persists retries append and increments dropped_count
            res2 = worker.run_once(quiet_live, sample_ts=now + 1.0, now=now + 1.0)
            self.assertEqual(mock_write.call_count, 2)
            self.assertIsNone(worker._last_overall_state)
            self.assertIsNone(worker._last_active_room)
            self.assertIsNone(worker._last_reason)
            self.assertEqual(res2["event_log"]["status"], EVENT_LOG_DEGRADED)
            self.assertEqual(res2["event_log"]["reason"], EVENT_LOG_UNSAFE_SYMLINK)
            self.assertEqual(res2["event_log"]["dropped_count"], 2)

            # Cycle 3: clear symlink fault -> next same-state tick recovers to OK and latches
            events_path.unlink()
            res3 = worker.run_once(quiet_live, sample_ts=now + 2.0, now=now + 2.0)
            self.assertEqual(mock_write.call_count, 3)
            self.assertEqual(res3["overall_state"], STATE_QUIET)
            self.assertIsNone(res3["active_room"])
            self.assertEqual(worker._last_overall_state, STATE_QUIET)
            self.assertIsNone(worker._last_active_room)
            self.assertEqual(worker._last_reason, REASON_OK)
            self.assertEqual(res3["event_log"]["status"], EVENT_LOG_OK)
            self.assertEqual(res3["event_log"]["reason"], EVENT_LOG_OK)
            self.assertIsNone(res3["event_log"]["errno"])
            self.assertEqual(res3["event_log"]["dropped_count"], 2)

            persisted3 = load_json_opt(worker.state_path)
            assert persisted3 is not None
            self.assertEqual(persisted3["event_log"], res3["event_log"])
            lines_after_3 = events_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines_after_3), 1)
            self.assertEqual(json.loads(lines_after_3[0])["overall_state"], STATE_QUIET)
            self.assertEqual(json.loads(lines_after_3[0])["reason"], REASON_OK)

            # Cycle 4: steady-state same-state tick after recovery skips duplicate append
            res4 = worker.run_once(quiet_live, sample_ts=now + 3.0, now=now + 3.0)
            self.assertEqual(mock_write.call_count, 4)
            self.assertEqual(res4["event_log"]["status"], EVENT_LOG_OK)
            self.assertEqual(res4["event_log"]["dropped_count"], 2)
            self.assertEqual(
                len(events_path.read_text(encoding="utf-8").splitlines()), 1
            )

            # Cycle 5: simulated ENOSPC on transition fails non-fatally and preserves prior latched state
            with mock.patch.object(
                worker._events_writer,
                "append",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ):
                res5 = worker.run_once(
                    _occupied_live("kitchen"), sample_ts=now + 4.0, now=now + 4.0
                )
            self.assertEqual(mock_write.call_count, 5)
            self.assertEqual(res5["overall_state"], STATE_OCCUPIED)
            self.assertEqual(res5["active_room"], "kitchen")
            self.assertEqual(worker._last_overall_state, STATE_QUIET)
            self.assertIsNone(worker._last_active_room)
            self.assertEqual(worker._last_reason, REASON_OK)
            self.assertEqual(res5["event_log"]["status"], EVENT_LOG_DEGRADED)
            self.assertEqual(
                res5["event_log"]["reason"],
                f"{EVENT_LOG_IO_ERROR_PREFIX}{errno.ENOSPC}",
            )
            self.assertEqual(res5["event_log"]["errno"], errno.ENOSPC)
            self.assertEqual(res5["event_log"]["dropped_count"], 3)

            # Cycle 6: ENOSPC clears -> same-state OCCUPIED tick recovers to OK and latches
            res6 = worker.run_once(
                _occupied_live("kitchen"), sample_ts=now + 5.0, now=now + 5.0
            )
            self.assertEqual(mock_write.call_count, 6)
            self.assertEqual(res6["overall_state"], STATE_OCCUPIED)
            self.assertEqual(res6["active_room"], "kitchen")
            self.assertEqual(worker._last_overall_state, STATE_OCCUPIED)
            self.assertEqual(worker._last_active_room, "kitchen")
            self.assertEqual(worker._last_reason, REASON_OK)
            self.assertEqual(res6["event_log"]["status"], EVENT_LOG_OK)
            self.assertEqual(res6["event_log"]["reason"], EVENT_LOG_OK)
            self.assertIsNone(res6["event_log"]["errno"])
            self.assertEqual(res6["event_log"]["dropped_count"], 3)
            lines_after_6 = events_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines_after_6), 2)
            self.assertEqual(json.loads(lines_after_6[1])["active_room"], "kitchen")

    def test_worker_run_once_records_consecutive_standby_reason_transitions(
        self,
    ) -> None:
        now = 1_750_000_000.0
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=False)
        out_dir = self.tmpdir / "worker_standby_reasons"
        out_dir.mkdir(parents=True, exist_ok=True)
        cal_path = out_dir / "room_calibration.json"
        events_path = out_dir / "occupancy_events.jsonl"

        worker = rfmap_worker.RfmapInferenceWorker(
            out_dir=out_dir,
            floorplan=fp,
        )

        valid_live = {
            b: {"rssi_dbm": -58.0, "variance_dbm2": 0.04} for b in bssids
        }
        non_overlapping_live = {
            "ff:ee:dd:cc:bb:01": {"rssi_dbm": -62.0, "variance_dbm2": 0.25},
        }

        # 1. STANDBY / NO_RF_INPUT (empty observations, no calibration yet)
        res1 = worker.run_once(None, sample_ts=None, now=now)
        self.assertEqual(res1["overall_state"], STATE_STANDBY)
        self.assertEqual(res1["reason"], REASON_NO_RF_INPUT)

        # Duplicate NO_RF_INPUT tick should not append a second record
        res1_dup = worker.run_once(None, sample_ts=None, now=now + 1.0)
        self.assertEqual(res1_dup["overall_state"], STATE_STANDBY)
        self.assertEqual(res1_dup["reason"], REASON_NO_RF_INPUT)

        # 2. STANDBY / UNCALIBRATED (fresh RF observations, calibration file missing)
        res2 = worker.run_once(valid_live, sample_ts=now + 2.0, now=now + 2.0)
        self.assertEqual(res2["overall_state"], STATE_STANDBY)
        self.assertEqual(res2["reason"], REASON_UNCALIBRATED)

        # 3. STANDBY / STALE_RF_INPUT (calibration present, sample older than max_stale_sec)
        RoomCalibrationStore(cal_path).save(cal)
        stale_ts = now + 3.0 - (worker.scorer_config.max_stale_sec + 5.0)
        res3 = worker.run_once(valid_live, sample_ts=stale_ts, now=now + 3.0)
        self.assertEqual(res3["overall_state"], STATE_STANDBY)
        self.assertEqual(res3["reason"], REASON_STALE_RF_INPUT)

        # 4. STANDBY / NO_OVERLAPPING_BSSIDS (calibration present, fresh non-overlapping BSSIDs)
        res4 = worker.run_once(
            non_overlapping_live, sample_ts=now + 4.0, now=now + 4.0
        )
        self.assertEqual(res4["overall_state"], STATE_STANDBY)
        self.assertEqual(res4["reason"], REASON_NO_OVERLAPPING_BSSIDS)

        events = [
            json.loads(line)
            for line in events_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(events), 4)
        self.assertEqual(
            [(ev["overall_state"], ev["reason"]) for ev in events],
            [
                (STATE_STANDBY, REASON_NO_RF_INPUT),
                (STATE_STANDBY, REASON_UNCALIBRATED),
                (STATE_STANDBY, REASON_STALE_RF_INPUT),
                (STATE_STANDBY, REASON_NO_OVERLAPPING_BSSIDS),
            ],
        )
        self.assertEqual(worker._last_overall_state, STATE_STANDBY)
        self.assertIsNone(worker._last_active_room)
        self.assertEqual(worker._last_reason, REASON_NO_OVERLAPPING_BSSIDS)

    def test_validate_occupancy_state_geometry_energy_and_room_evidence(self) -> None:
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=True)
        now = 1_750_000_000.0
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        live_quiet = scorer.score(
            {b: {"rssi_dbm": -58.0, "variance_dbm2": 0.04} for b in bssids},
            sample_ts=now - 1.0,
            now=now,
        )
        occ_obs = {
            b: (
                {"rssi_dbm": -66.0, "variance_dbm2": 4.0}
                if idx == 0
                else {"rssi_dbm": -58.0, "variance_dbm2": 0.04}
            )
            for idx, b in enumerate(bssids)
        }
        live_occupied = scorer.score(occ_obs, sample_ts=now - 1.0, now=now)
        self.assertEqual(live_quiet["overall_state"], STATE_QUIET)
        self.assertEqual(live_occupied["overall_state"], STATE_OCCUPIED)

        # 1. Valid scorer outputs pass (with and without calibrated_room_ids)
        self.assertEqual(
            validate_occupancy_state(
                live_quiet, floorplan=fp, calibrated_room_ids=ROOM_IDS
            ),
            [],
        )
        self.assertEqual(
            validate_occupancy_state(
                live_occupied, floorplan=fp, calibrated_room_ids=ROOM_IDS
            ),
            [],
        )
        self.assertEqual(
            validate_occupancy_state(live_occupied, floorplan=fp),
            [],
        )
        standby_state = scorer.score(None, sample_ts=None, now=now)
        self.assertEqual(
            validate_occupancy_state(
                standby_state,
                floorplan=fp,
                calibrated_room_ids=ROOM_IDS,
                require_active=False,
            ),
            [],
        )

        # 2. Within-tolerance geometry (<= GEOMETRY_TOL_M) passes; outside tolerance fails
        within_tol = dict(
            live_occupied,
            ceiling_z_m=fp.ceiling_z_m + GEOMETRY_TOL_M * 0.5,
            tablet_anchor={
                "x": fp.tablet_anchor.x + GEOMETRY_TOL_M * 0.5,
                "y": fp.tablet_anchor.y - GEOMETRY_TOL_M * 0.5,
                "z": fp.tablet_anchor.z,
            },
        )
        self.assertEqual(
            validate_occupancy_state(
                within_tol, floorplan=fp, calibrated_room_ids=ROOM_IDS
            ),
            [],
        )

        bad_anchor = dict(
            live_occupied,
            tablet_anchor={
                "x": fp.tablet_anchor.x + 0.05,
                "y": fp.tablet_anchor.y,
                "z": fp.tablet_anchor.z,
            },
        )
        errs_anchor = validate_occupancy_state(
            bad_anchor, floorplan=fp, calibrated_room_ids=ROOM_IDS
        )
        self.assertTrue(any("tablet_anchor" in e for e in errs_anchor), errs_anchor)

        bad_ceiling = dict(live_occupied, ceiling_z_m=fp.ceiling_z_m + 0.01)
        errs_ceiling = validate_occupancy_state(
            bad_ceiling, floorplan=fp, calibrated_room_ids=ROOM_IDS
        )
        self.assertTrue(any("ceiling_z_m" in e for e in errs_ceiling), errs_ceiling)

        for bad_rev in (fp.plan_rev + 1, str(fp.plan_rev), float(fp.plan_rev), True, None):
            errs_rev = validate_occupancy_state(
                dict(live_occupied, floorplan_rev=bad_rev),
                floorplan=fp,
                calibrated_room_ids=ROOM_IDS,
            )
            self.assertTrue(
                any("floorplan_rev" in e for e in errs_rev), (bad_rev, errs_rev)
            )

        # 3. Invalid perturbation_energy rejected on OCCUPIED and QUIET; 0.0 accepted
        self.assertEqual(
            validate_occupancy_state(
                dict(live_quiet, perturbation_energy=0.0),
                floorplan=fp,
                calibrated_room_ids=ROOM_IDS,
            ),
            [],
        )
        for base_state in (live_occupied, live_quiet):
            for bad_energy in (
                None,
                -0.01,
                float("nan"),
                float("inf"),
                True,
                False,
                "0.5",
            ):
                errs_energy = validate_occupancy_state(
                    dict(base_state, perturbation_energy=bad_energy),
                    floorplan=fp,
                    calibrated_room_ids=ROOM_IDS,
                )
                self.assertTrue(
                    any("perturbation_energy" in e for e in errs_energy),
                    (base_state["overall_state"], bad_energy, errs_energy),
                )

        # 4. Zero-evidence OCCUPIED and QUIET rooms rejected
        for base_state in (live_occupied, live_quiet):
            target_idx = 0
            for bad_matched in (0, -1, True, 1.0, None):
                rooms = [dict(r) for r in base_state["rooms"]]
                rooms[target_idx]["matched_bssids"] = bad_matched
                errs = validate_occupancy_state(
                    dict(base_state, rooms=rooms),
                    floorplan=fp,
                    calibrated_room_ids=ROOM_IDS,
                )
                self.assertTrue(
                    any("matched_bssids" in e for e in errs),
                    (base_state["overall_state"], bad_matched, errs),
                )

            for bad_vc in (None, -0.01, 1.01, float("nan"), float("inf"), True, "0.5"):
                rooms = [dict(r) for r in base_state["rooms"]]
                rooms[target_idx]["volume_confidence"] = bad_vc
                errs = validate_occupancy_state(
                    dict(base_state, rooms=rooms),
                    floorplan=fp,
                    calibrated_room_ids=ROOM_IDS,
                )
                self.assertTrue(
                    any("volume_confidence" in e for e in errs),
                    (base_state["overall_state"], bad_vc, errs),
                )

            for bad_reason in (REASON_UNCALIBRATED, REASON_NO_OVERLAPPING_BSSIDS, None, ""):
                rooms = [dict(r) for r in base_state["rooms"]]
                rooms[target_idx]["reason"] = bad_reason
                errs = validate_occupancy_state(
                    dict(base_state, rooms=rooms),
                    floorplan=fp,
                    calibrated_room_ids=ROOM_IDS,
                )
                self.assertTrue(
                    any("reason" in e for e in errs),
                    (base_state["overall_state"], bad_reason, errs),
                )

            # Boundary volume_confidence 0.0 and 1.0 accepted
            for ok_vc in (0.0, 1.0):
                rooms = [dict(r) for r in base_state["rooms"]]
                rooms[target_idx]["volume_confidence"] = ok_vc
                self.assertEqual(
                    validate_occupancy_state(
                        dict(base_state, rooms=rooms),
                        floorplan=fp,
                        calibrated_room_ids=ROOM_IDS,
                    ),
                    [],
                )

        # 5. STANDBY rooms (calibrated and uncalibrated) require volume_confidence=None and matched_bssids=0
        partial_cal = dict(cal)
        partial_cal["rooms"] = {"living_room": cal["rooms"]["living_room"]}
        partial_scorer = RoomOccupancyScorer(floorplan=fp, calibration=partial_cal)
        partial_live = partial_scorer.score(
            {b: {"rssi_dbm": -58.0, "variance_dbm2": 0.04} for b in bssids},
            sample_ts=now - 1.0,
            now=now,
        )
        self.assertEqual(
            validate_occupancy_state(
                partial_live, floorplan=fp, calibrated_room_ids=["living_room"]
            ),
            [],
        )

        # Uncalibrated STANDBY room with non-null volume_confidence -> FAIL
        uncal_vc_rooms = [dict(r) for r in partial_live["rooms"]]
        for r in uncal_vc_rooms:
            if r["room_id"] == "closet":
                r["volume_confidence"] = 0.5
        errs_uncal_vc = validate_occupancy_state(
            dict(partial_live, rooms=uncal_vc_rooms),
            floorplan=fp,
            calibrated_room_ids=["living_room"],
        )
        self.assertTrue(
            any("volume_confidence" in e and "ZERO-MOCK" in e for e in errs_uncal_vc),
            errs_uncal_vc,
        )

        # Uncalibrated STANDBY room with matched_bssids=1 -> FAIL
        uncal_mb_rooms = [dict(r) for r in partial_live["rooms"]]
        for r in uncal_mb_rooms:
            if r["room_id"] == "closet":
                r["matched_bssids"] = 1
        errs_uncal_mb = validate_occupancy_state(
            dict(partial_live, rooms=uncal_mb_rooms),
            floorplan=fp,
            calibrated_room_ids=["living_room"],
        )
        self.assertTrue(
            any("matched_bssids" in e and "ZERO-MOCK" in e for e in errs_uncal_mb),
            errs_uncal_mb,
        )

        # Uncalibrated STANDBY room with reason != UNCALIBRATED -> FAIL
        uncal_rsn_rooms = [dict(r) for r in partial_live["rooms"]]
        for r in uncal_rsn_rooms:
            if r["room_id"] == "closet":
                r["reason"] = REASON_OK
        errs_uncal_rsn = validate_occupancy_state(
            dict(partial_live, rooms=uncal_rsn_rooms),
            floorplan=fp,
            calibrated_room_ids=["living_room"],
        )
        self.assertTrue(
            any("reason" in e and "ZERO-MOCK" in e for e in errs_uncal_rsn),
            errs_uncal_rsn,
        )

        # Calibrated STANDBY room with non-null volume_confidence -> FAIL
        cal_standby_vc_rooms = [dict(r) for r in live_quiet["rooms"]]
        cal_standby_vc_rooms[1]["state"] = STATE_STANDBY
        cal_standby_vc_rooms[1]["reason"] = REASON_NO_OVERLAPPING_BSSIDS
        cal_standby_vc_rooms[1]["probability"] = None
        cal_standby_vc_rooms[1]["matched_bssids"] = 0
        cal_standby_vc_rooms[1]["volume_confidence"] = 0.25
        errs_cal_vc = validate_occupancy_state(
            dict(live_quiet, rooms=cal_standby_vc_rooms),
            floorplan=fp,
            calibrated_room_ids=ROOM_IDS,
        )
        self.assertTrue(
            any("volume_confidence" in e for e in errs_cal_vc),
            errs_cal_vc,
        )

    def test_gate_2_rejects_mismatched_geometry_and_zero_evidence_repro_cases(
        self,
    ) -> None:
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=True)
        now = 1_750_000_000.0
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        occ_obs = {
            b: (
                {"rssi_dbm": -66.0, "variance_dbm2": 4.0}
                if idx == 0
                else {"rssi_dbm": -58.0, "variance_dbm2": 0.04}
            )
            for idx, b in enumerate(bssids)
        }
        live_occupied = scorer.score(occ_obs, sample_ts=now - 1.0, now=now)
        self.assertEqual(live_occupied["overall_state"], STATE_OCCUPIED)

        def _eval_case(name: str, state_obj: Dict[str, Any]) -> Dict[str, Any]:
            d = self.tmpdir / f"g2_repro_{name}"
            d.mkdir()
            write_json_atomic(d / "room_calibration.json", cal)
            write_json_atomic(d / "occupancy_state.json", state_obj)
            return rfmap_gates.evaluate_gate_2(d, now=now)

        # Baseline valid state -> PASS
        res_ok = _eval_case("valid_baseline", live_occupied)
        self.assertEqual(res_ok["status"], "PASS", res_ok)

        # Repro Case 1: Mismatched geometry (tablet_anchor, ceiling_z_m, floorplan_rev) -> FAIL
        stale_geom_state = dict(
            live_occupied,
            tablet_anchor={"x": 9.9, "y": 8.8, "z": 1.5},
            ceiling_z_m=fp.ceiling_z_m + 0.5,
            floorplan_rev=fp.plan_rev + 1,
        )
        res_geom = _eval_case("mismatched_geometry", stale_geom_state)
        self.assertEqual(res_geom["status"], "FAIL", res_geom)
        self.assertIn("tablet_anchor", res_geom["reason"])
        self.assertIn("ceiling_z_m", res_geom["reason"])
        self.assertIn("floorplan_rev", res_geom["reason"])

        # Repro Case 2: Zero-evidence OCCUPIED state -> FAIL
        zero_ev_rooms = [dict(r) for r in live_occupied["rooms"]]
        for r in zero_ev_rooms:
            if r["room_id"] == live_occupied["active_room"]:
                r["matched_bssids"] = 0
                r["volume_confidence"] = None
                r["reason"] = REASON_UNCALIBRATED
        zero_ev_state = dict(
            live_occupied,
            perturbation_energy=None,
            rooms=zero_ev_rooms,
        )
        res_zero_ev = _eval_case("zero_evidence_occupied", zero_ev_state)
        self.assertEqual(res_zero_ev["status"], "FAIL", res_zero_ev)
        self.assertIn("perturbation_energy", res_zero_ev["reason"])
        self.assertIn("matched_bssids", res_zero_ev["reason"])
        self.assertIn("volume_confidence", res_zero_ev["reason"])
        self.assertIn("reason", res_zero_ev["reason"])

        # Repro Case 3: Both mismatched geometry and zero-evidence OCCUPIED combined -> FAIL
        combined_state = dict(
            zero_ev_state,
            tablet_anchor={"x": 9.9, "y": 8.8, "z": 1.5},
            ceiling_z_m=fp.ceiling_z_m + 0.5,
            floorplan_rev=fp.plan_rev + 1,
        )
        res_combined = _eval_case("combined_geometry_and_zero_evidence", combined_state)
        self.assertEqual(res_combined["status"], "FAIL", res_combined)
        for expected_field in (
            "tablet_anchor",
            "ceiling_z_m",
            "floorplan_rev",
            "perturbation_energy",
            "matched_bssids",
            "volume_confidence",
            "reason",
        ):
            self.assertIn(expected_field, res_combined["reason"])

    def test_gate_2_fails_closed_on_corrupt_symlink_non_object_and_empty_artifacts(
        self,
    ) -> None:
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=True)
        now = 1_750_000_000.0
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        live_quiet = scorer.score(
            {b: {"rssi_dbm": -58.0, "variance_dbm2": 0.04} for b in bssids},
            sample_ts=now - 1.0,
            now=now,
        )

        # 1. Truly missing room_calibration.json -> PENDING
        missing_cal_dir = self.tmpdir / "g2_missing_cal"
        missing_cal_dir.mkdir()
        res_missing_cal = rfmap_gates.evaluate_gate_2(missing_cal_dir, now=now)
        self.assertEqual(res_missing_cal["status"], "PENDING", res_missing_cal)
        self.assertEqual(res_missing_cal["calibrated_rooms"], 0)
        self.assertIn("no calibration profile found", res_missing_cal["reason"])

        # 2. Valid calibration + truly missing occupancy_state.json -> PENDING
        missing_state_dir = self.tmpdir / "g2_missing_state"
        missing_state_dir.mkdir()
        write_json_atomic(missing_state_dir / "room_calibration.json", cal)
        res_missing_state = rfmap_gates.evaluate_gate_2(missing_state_dir, now=now)
        self.assertEqual(res_missing_state["status"], "PENDING", res_missing_state)
        self.assertEqual(res_missing_state["calibrated_rooms"], 8)
        self.assertIn("no live state", res_missing_state["reason"])

        # 3. Corrupt JSON, symlink, non-object JSON, and empty {} in room_calibration.json -> FAIL
        cal_target = self.tmpdir / "g2_real_cal_target.json"
        write_json_atomic(cal_target, cal)

        for case_name, setup_fn, expected_substr in (
            (
                "cal_corrupt_json",
                lambda p: p.write_text("{not valid json", encoding="utf-8"),
                "invalid JSON",
            ),
            (
                "cal_symlink",
                lambda p: p.symlink_to(cal_target),
                "symlink",
            ),
            (
                "cal_non_object",
                lambda p: p.write_text("[1, 2, 3]", encoding="utf-8"),
                "expected JSON object",
            ),
            (
                "cal_empty_object",
                lambda p: p.write_text("{}", encoding="utf-8"),
                "schema_version",
            ),
        ):
            d = self.tmpdir / f"g2_{case_name}"
            d.mkdir()
            setup_fn(d / "room_calibration.json")
            write_json_atomic(d / "occupancy_state.json", live_quiet)
            res = rfmap_gates.evaluate_gate_2(d, now=now)
            self.assertEqual(res["status"], "FAIL", (case_name, res))
            self.assertEqual(res["calibrated_rooms"], 0, (case_name, res))
            self.assertIn(expected_substr, res["reason"], (case_name, res))

        # 4. Corrupt JSON, symlink, non-object JSON, and empty {} in occupancy_state.json -> FAIL
        state_target = self.tmpdir / "g2_real_state_target.json"
        write_json_atomic(state_target, live_quiet)

        for case_name, setup_fn, expected_substr in (
            (
                "state_corrupt_json",
                lambda p: p.write_text("{corrupt", encoding="utf-8"),
                "invalid JSON",
            ),
            (
                "state_symlink",
                lambda p: p.symlink_to(state_target),
                "symlink",
            ),
            (
                "state_non_object",
                lambda p: p.write_text("[]", encoding="utf-8"),
                "expected JSON object",
            ),
            (
                "state_empty_object",
                lambda p: p.write_text("{}", encoding="utf-8"),
                "sample_ts",
            ),
        ):
            d = self.tmpdir / f"g2_{case_name}"
            d.mkdir()
            write_json_atomic(d / "room_calibration.json", cal)
            setup_fn(d / "occupancy_state.json")
            res = rfmap_gates.evaluate_gate_2(d, now=now)
            self.assertEqual(res["status"], "FAIL", (case_name, res))
            self.assertEqual(res["calibrated_rooms"], 8, (case_name, res))
            self.assertIn(expected_substr, res["reason"], (case_name, res))

        # 5. Calibration schema failures + corrupt/symlinked occupancy_state.json -> FAIL surfacing both
        combined_dir = self.tmpdir / "g2_cal_schema_and_corrupt_state"
        combined_dir.mkdir()
        (combined_dir / "room_calibration.json").write_text("{}", encoding="utf-8")
        (combined_dir / "occupancy_state.json").write_text("{bad", encoding="utf-8")
        res_both = rfmap_gates.evaluate_gate_2(combined_dir, now=now)
        self.assertEqual(res_both["status"], "FAIL", res_both)
        self.assertEqual(res_both["calibrated_rooms"], 0, res_both)
        self.assertIn("schema_version", res_both["reason"])
        self.assertIn("invalid JSON", res_both["reason"])


class TestRfmapNumericAndCliBoundaryValidation(unittest.TestCase):
    """Regression tests for NaN/Inf/bool/out-of-domain rejection across rfmap boundaries."""

    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="rfmap_val_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_scorer_config_rejects_invalid_numeric_inputs(self) -> None:
        # Default config is valid
        cfg = ScorerConfig()
        self.assertGreater(cfg.max_stale_sec, 0.0)

        # Positive float fields must reject NaN, +/-Inf, 0, negative, and booleans
        for field_name in ("max_stale_sec", "min_std_dbm", "min_perturbation_std"):
            for bad in (
                float("nan"),
                float("inf"),
                float("-inf"),
                0.0,
                -1.0,
                True,
                False,
            ):
                with self.subTest(field=field_name, value=bad):
                    with self.assertRaises(ValueError):
                        ScorerConfig(**{field_name: bad})

        # Non-negative float fields accept 0.0 and reject NaN, +/-Inf, negative, booleans
        for field_name in (
            "quiet_energy_threshold",
            "cosine_weight",
            "bayes_weight",
            "fresnel_alpha",
        ):
            ok_cfg = ScorerConfig(**{field_name: 0.0})
            self.assertEqual(getattr(ok_cfg, field_name), 0.0)
            for bad in (
                float("nan"),
                float("inf"),
                float("-inf"),
                -0.01,
                True,
                False,
            ):
                with self.subTest(field=field_name, value=bad):
                    with self.assertRaises(ValueError):
                        ScorerConfig(**{field_name: bad})

        # Bounded [0.0, 1.0] field accepts endpoints and rejects out-of-bounds/non-finite/bool
        self.assertEqual(ScorerConfig(occupied_prob_threshold=0.0).occupied_prob_threshold, 0.0)
        self.assertEqual(ScorerConfig(occupied_prob_threshold=1.0).occupied_prob_threshold, 1.0)
        for bad in (
            float("nan"),
            float("inf"),
            float("-inf"),
            -0.01,
            1.01,
            True,
            False,
        ):
            with self.subTest(field="occupied_prob_threshold", value=bad):
                with self.assertRaises(ValueError):
                    ScorerConfig(occupied_prob_threshold=bad)

        # Positive integer fields (>= 1) reject 0, negative, floats, NaN, and booleans
        for field_name in ("min_calibration_samples", "target_calibration_samples"):
            self.assertEqual(getattr(ScorerConfig(**{field_name: 1}), field_name), 1)
            for bad in (0, -1, 1.5, float("nan"), float("inf"), True, False):
                with self.subTest(field=field_name, value=bad):
                    with self.assertRaises(ValueError):
                        ScorerConfig(**{field_name: bad})

    def test_scorer_staleness_guard_fails_closed_on_non_finite_now_and_mutated_config(
        self,
    ) -> None:
        fp, cal, bssids = _build_synthetic_8room_fixture()
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        now = 1_750_000_000.0
        # Live observation matching room 0 ("closet")
        live_closet = {
            b: {"rssi_dbm": -58.0 - (7.0 if idx == 0 else 0.0), "variance_dbm2": 3.5 if idx == 0 else 0.1}
            for idx, b in enumerate(bssids)
        }
        baseline_res = scorer.score(live_closet, sample_ts=now, now=now)
        self.assertEqual(baseline_res["overall_state"], STATE_OCCUPIED)

        # Mutated non-finite / non-positive / boolean max_stale_sec fails closed to STANDBY
        for bad_stale in (
            float("nan"),
            float("inf"),
            float("-inf"),
            0.0,
            -5.0,
            True,
            False,
        ):
            with self.subTest(mutated_max_stale_sec=bad_stale):
                scorer.cfg.max_stale_sec = bad_stale  # type: ignore[assignment]
                res = scorer.score(live_closet, sample_ts=1000.0, now=now)
                self.assertEqual(res["overall_state"], STATE_STANDBY)
                self.assertEqual(res["reason"], REASON_STALE_RF_INPUT)
                self.assertIsNone(res["active_room"])
                self.assertTrue(
                    all(
                        r["state"] == STATE_STANDBY and r["reason"] == REASON_STALE_RF_INPUT
                        for r in res["rooms"]
                    )
                )

        # Non-finite / non-positive / boolean `now` fails closed to STANDBY with valid finite ts
        scorer.cfg.max_stale_sec = 30.0
        for bad_now in (
            float("nan"),
            float("inf"),
            float("-inf"),
            0.0,
            -10.0,
            True,
            False,
        ):
            with self.subTest(now=bad_now):
                res = scorer.score(live_closet, sample_ts=now, now=bad_now)  # type: ignore[arg-type]
                self.assertEqual(res["overall_state"], STATE_STANDBY)
                self.assertEqual(res["reason"], REASON_STALE_RF_INPUT)
                self.assertIsNone(res["active_room"])
                self.assertTrue(math.isfinite(res["ts"]))
                self.assertIsInstance(res["ts_utc"], str)

    def test_live_wpa_sampler_rejects_invalid_numeric_inputs(self) -> None:
        stub = _StubWpaSignalClient(scan_results=[])

        # window_max_age_s must be positive finite float
        for bad in (float("nan"), float("inf"), float("-inf"), 0.0, -5.0, True, False):
            with self.subTest(param="window_max_age_s", value=bad):
                with self.assertRaises(ValueError):
                    rfmap_live_wpa.LiveWpaSampler(window_max_age_s=bad, client=stub)

        # min_scan_interval_s and scan_settle_s must be non-negative finite floats
        for param in ("min_scan_interval_s", "scan_settle_s"):
            with rfmap_live_wpa.LiveWpaSampler(**{param: 0.0, "client": stub}) as ok_sampler:
                self.assertEqual(getattr(ok_sampler, param), 0.0)
            for bad in (float("nan"), float("inf"), float("-inf"), -0.1, True, False):
                with self.subTest(param=param, value=bad):
                    with self.assertRaises(ValueError):
                        rfmap_live_wpa.LiveWpaSampler(**{param: bad, "client": stub})

        # window_max_samples and max_tracked_bssids must be integers >= 1
        for param in ("window_max_samples", "max_tracked_bssids"):
            for bad in (0, -1, 2.5, float("nan"), float("inf"), True, False):
                with self.subTest(param=param, value=bad):
                    with self.assertRaises(ValueError):
                        rfmap_live_wpa.LiveWpaSampler(**{param: bad, "client": stub})

        # sample_burst rejects invalid samples and interval_s
        with rfmap_live_wpa.LiveWpaSampler(client=stub, sleep_fn=lambda _s: None) as sampler:
            for bad_samples in (0, -1, 1.5, float("nan"), True, False):
                with self.subTest(burst_samples=bad_samples):
                    with self.assertRaises(ValueError):
                        sampler.sample_burst(samples=bad_samples, interval_s=0.0)  # type: ignore[arg-type]
            for bad_interval in (float("nan"), float("inf"), float("-inf"), -0.1, True, False):
                with self.subTest(burst_interval=bad_interval):
                    with self.assertRaises(ValueError):
                        sampler.sample_burst(samples=1, interval_s=bad_interval)  # type: ignore[arg-type]

    def test_worker_cli_rejects_malformed_numeric_flags_without_writing_state(self) -> None:
        fp, cal, bssids = _build_synthetic_8room_fixture()
        out_dir = self.tmpdir / "worker_out"
        RoomCalibrationStore(out_dir / "room_calibration.json").save(cal)
        stale_snap = self.tmpdir / "stale_snapshot.json"
        write_json_atomic(
            stale_snap,
            {
                "ts": 1000.0,
                "bssids": {
                    b: {"rssi_dbm": -58.0 - (7.0 if idx == 0 else 0.0), "variance_dbm2": 3.5}
                    for idx, b in enumerate(bssids)
                },
            },
        )
        state_path = out_dir / "occupancy_state.json"

        bad_flag_cases = [
            ("--max-stale-sec", "nan"),
            ("--max-stale-sec", "inf"),
            ("--max-stale-sec", "-inf"),
            ("--max-stale-sec", "0"),
            ("--max-stale-sec", "-5"),
            ("--interval-s", "nan"),
            ("--interval-s", "inf"),
            ("--interval-s", "0"),
            ("--interval-s", "-1"),
            ("--window-age-s", "nan"),
            ("--window-age-s", "inf"),
            ("--window-age-s", "0"),
            ("--window-age-s", "-1"),
            ("--once-interval-s", "nan"),
            ("--once-interval-s", "inf"),
            ("--once-interval-s", "-0.5"),
            ("--min-scan-interval-s", "nan"),
            ("--min-scan-interval-s", "inf"),
            ("--min-scan-interval-s", "-0.5"),
            ("--scan-settle-s", "nan"),
            ("--scan-settle-s", "inf"),
            ("--scan-settle-s", "-0.5"),
            ("--once-samples", "0"),
            ("--once-samples", "-1"),
            ("--once-samples", "1.5"),
            ("--window-samples", "0"),
            ("--window-samples", "-1"),
            ("--window-samples", "nan"),
        ]
        for flag, val in bad_flag_cases:
            with self.subTest(flag=flag, val=val):
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    with self.assertRaises(SystemExit) as ctx:
                        rfmap_worker.main(
                            [
                                "--out-dir",
                                str(out_dir),
                                "--input-file",
                                str(stale_snap),
                                flag,
                                val,
                            ]
                        )
                self.assertEqual(ctx.exception.code, 2)
                self.assertFalse(state_path.exists())

        # Direct subprocess execution verifies chroot script fallback and exit code
        for bad_val in ("nan", "inf"):
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck" / "lab" / "rfmap" / "worker.py"),
                    "--out-dir",
                    str(out_dir),
                    "--input-file",
                    str(stale_snap),
                    "--max-stale-sec",
                    bad_val,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(state_path.exists())

    def test_calibrate_cli_and_runtime_reject_malformed_numeric_inputs(self) -> None:
        out_dir = self.tmpdir / "cal_out"
        bad_cli_cases = [
            ("--interval-s", "nan"),
            ("--interval-s", "inf"),
            ("--interval-s", "-inf"),
            ("--interval-s", "-0.1"),
            ("--min-scan-interval-s", "nan"),
            ("--min-scan-interval-s", "inf"),
            ("--min-scan-interval-s", "-0.1"),
            ("--scan-settle-s", "nan"),
            ("--scan-settle-s", "inf"),
            ("--scan-settle-s", "-0.1"),
            ("--ceiling-z", "nan"),
            ("--ceiling-z", "inf"),
            ("--ceiling-z", "0"),
            ("--ceiling-z", "-2.5"),
            ("--samples", "0"),
            ("--samples", "-1"),
            ("--samples", "2.5"),
            ("--min-samples", "0"),
            ("--min-samples", "-1"),
            ("--min-samples", "2"),
            ("--min-samples", "3.5"),
        ]
        for flag, val in bad_cli_cases:
            with self.subTest(flag=flag, val=val):
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    with self.assertRaises(SystemExit) as ctx:
                        rfmap_calibrate.main(
                            [
                                "--mode",
                                "quiet",
                                "--out-dir",
                                str(out_dir),
                                flag,
                                val,
                            ]
                        )
                self.assertEqual(ctx.exception.code, 2)
                self.assertFalse((out_dir / "room_calibration.json").exists())

        # Direct subprocess check matching acceptance criteria
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "deck" / "lab" / "rfmap" / "calibrate.py"),
                "--mode",
                "quiet",
                "--out-dir",
                str(out_dir),
                "--interval-s",
                "nan",
                "--min-scan-interval-s",
                "nan",
                "--scan-settle-s",
                "nan",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse((out_dir / "room_calibration.json").exists())

        # Direct Python caller validation for collect_live_wpa_frames
        stub = _StubWpaSignalClient(scan_results=[])
        for bad_samples in (0, -1, 1.5, float("nan"), True, False):
            with self.subTest(collect_samples=bad_samples):
                with self.assertRaises(ValueError):
                    rfmap_calibrate.collect_live_wpa_frames(
                        samples=bad_samples,  # type: ignore[arg-type]
                        interval_s=0.0,
                        wpa_client=stub,
                    )
        for param in ("interval_s", "min_scan_interval_s", "scan_settle_s"):
            for bad in (float("nan"), float("inf"), float("-inf"), -0.1, True, False):
                kwargs: Dict[str, Any] = {
                    "samples": 1,
                    "interval_s": 0.0,
                    "wpa_client": stub,
                }
                kwargs[param] = bad
                with self.subTest(collect_param=param, value=bad):
                    with self.assertRaises(ValueError):
                        rfmap_calibrate.collect_live_wpa_frames(**kwargs)

        # Direct Python caller validation for run_calibration
        cal_path = out_dir / "room_calibration.json"
        for bad_min in (0, 2, 3.5, float("nan"), True, False):
            with self.subTest(min_samples=bad_min):
                with self.assertRaises(ValueError):
                    rfmap_calibrate.run_calibration(
                        mode="quiet",
                        calibration_path=cal_path,
                        frames=[],
                        min_samples=bad_min,  # type: ignore[arg-type]
                    )
        for bad_z in (float("nan"), float("inf"), float("-inf"), 0.0, -1.0, True, False):
            with self.subTest(ceiling_z_m=bad_z):
                with self.assertRaises(ValueError):
                    rfmap_calibrate.run_calibration(
                        mode="quiet",
                        calibration_path=cal_path,
                        frames=[],
                        ceiling_z_m=bad_z,  # type: ignore[arg-type]
                    )

    def test_soak_cli_and_run_soak_reject_malformed_numeric_inputs(self) -> None:
        out_dir = self.tmpdir / "soak_out"
        bad_cli_cases = [
            ("--interval", "nan"),
            ("--interval", "inf"),
            ("--interval", "-inf"),
            ("--interval", "0"),
            ("--interval", "-1"),
            ("--rss-budget-mb", "nan"),
            ("--rss-budget-mb", "inf"),
            ("--rss-budget-mb", "-inf"),
            ("--rss-budget-mb", "0"),
            ("--rss-budget-mb", "-10"),
            ("--samples", "0"),
            ("--samples", "-1"),
            ("--samples", "1.5"),
            ("--samples", "nan"),
        ]
        for flag, val in bad_cli_cases:
            with self.subTest(flag=flag, val=val):
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    with self.assertRaises(SystemExit) as ctx:
                        rfmap_soak.main(["--out-dir", str(out_dir), flag, val])
                self.assertEqual(ctx.exception.code, 2)
                self.assertFalse(out_dir.exists())

        # Direct subprocess checks matching acceptance criteria
        for flag, val in (("--interval", "nan"), ("--rss-budget-mb", "inf")):
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck" / "lab" / "rfmap" / "soak.py"),
                    "--out-dir",
                    str(out_dir),
                    flag,
                    val,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(out_dir.exists())

        # Direct Python caller validation for run_soak
        for bad_samples in (0, -1, 1.5, float("nan"), True, False):
            with self.subTest(soak_samples=bad_samples):
                with self.assertRaises(ValueError):
                    rfmap_soak.run_soak(
                        samples_count=bad_samples,  # type: ignore[arg-type]
                        interval_sec=1.0,
                        out_dir=out_dir,
                    )
        for param in ("interval_sec", "rss_budget_mb"):
            for bad in (float("nan"), float("inf"), float("-inf"), 0.0, -5.0, True, False):
                kwargs: Dict[str, Any] = {
                    "samples_count": 1,
                    "interval_sec": 1.0,
                    "out_dir": out_dir,
                    "rss_budget_mb": 350.0,
                }
                kwargs[param] = bad
                with self.subTest(soak_param=param, value=bad):
                    with self.assertRaises(ValueError):
                        rfmap_soak.run_soak(**kwargs)
        self.assertFalse(out_dir.exists())

    def test_room_calibration_store_and_frame_loader_reject_corrupt_utf8_and_nonfinite(
        self,
    ) -> None:
        case_dir = self.tmpdir / "strict_rfmap_io"
        case_dir.mkdir()

        # 1. RoomCalibrationStore.load rejects invalid UTF-8 bytes (no mutated room keys)
        utf8_cal_path = case_dir / "utf8_corrupt_calibration.json"
        utf8_cal_path.write_bytes(
            b'{"schema_version": 1, "rooms": {"kit\xff\xfechen": {"calibrated": true}}}\n'
        )
        utf8_store = RoomCalibrationStore(utf8_cal_path)
        self.assertIsNone(utf8_store.load())
        reinit_cal = utf8_store.load_or_init()
        self.assertEqual(reinit_cal["rooms"], {})
        utf8_store.save(reinit_cal)
        self.assertIsNotNone(utf8_store.load())

        # 2. RoomCalibrationStore.load rejects NaN/Infinity/-Infinity so save() never crashes
        for label, literal in (
            ("nan", "NaN"),
            ("pos_inf", "Infinity"),
            ("neg_inf", "-Infinity"),
        ):
            with self.subTest(calibration_constant=label):
                cal_path = case_dir / f"const_{label}_calibration.json"
                cal_path.write_text(
                    (
                        '{"schema_version": 1, "quiet_baseline": '
                        f'{{"aa:bb:cc:dd:ee:01": {{"mean_dbm": {literal}}}}}, "rooms": {{}}}}\n'
                    ),
                    encoding="utf-8",
                )
                store = RoomCalibrationStore(cal_path)
                self.assertIsNone(store.load())
                fresh = store.load_or_init()
                store.save(fresh)
                reloaded = store.load()
                self.assertIsNotNone(reloaded)

        # 3. load_frames_from_file rejects invalid UTF-8 and non-finite constants in JSON files
        bad_utf8_frames = case_dir / "bad_utf8_frames.json"
        bad_utf8_frames.write_bytes(
            b'{"frames": [{"bssids": {"aa:bb:cc:\xff:ee:01": -55.0}}]}\n'
        )
        self.assertEqual(rfmap_calibrate.load_frames_from_file(bad_utf8_frames), [])

        for label, literal in (
            ("nan", "NaN"),
            ("pos_inf", "Infinity"),
            ("neg_inf", "-Infinity"),
        ):
            with self.subTest(frames_json_constant=label):
                bad_list_json = case_dir / f"bad_list_{label}.json"
                bad_list_json.write_text(
                    f'[{{"bssids": {{"aa:bb:cc:dd:ee:01": {literal}}}}}]\n',
                    encoding="utf-8",
                )
                self.assertEqual(
                    rfmap_calibrate.load_frames_from_file(bad_list_json),
                    [],
                )

                bad_obj_json = case_dir / f"bad_obj_{label}.json"
                bad_obj_json.write_text(
                    f'{{"frames": [{{"bssids": {{"aa:bb:cc:dd:ee:01": {literal}}}}}]}}\n',
                    encoding="utf-8",
                )
                self.assertEqual(
                    rfmap_calibrate.load_frames_from_file(bad_obj_json),
                    [],
                )

        # 4. load_frames_from_file on .jsonl skips corrupt UTF-8 / NaN lines and preserves valid siblings
        mixed_jsonl = case_dir / "mixed_frames.jsonl"
        mixed_jsonl.write_bytes(
            b'{"bssids": {"aa:bb:cc:dd:ee:01": -55.0}}\n'
            b'{"bssids": {"aa:bb:cc:\xff:ee:01": -60.0}}\n'
            b'{"bssids": {"aa:bb:cc:dd:ee:01": NaN}}\n'
            b'{"bssids": {"aa:bb:cc:dd:ee:01": Infinity}}\n'
            b'{"bssids": {"aa:bb:cc:dd:ee:01": -Infinity}}\n'
            b'{"bssids": {"aa:bb:cc:dd:ee:01": -58.5}}\n'
        )
        self.assertEqual(
            rfmap_calibrate.load_frames_from_file(mixed_jsonl),
            [
                {"bssids": {"aa:bb:cc:dd:ee:01": -55.0}},
                {"bssids": {"aa:bb:cc:dd:ee:01": -58.5}},
            ],
        )


class TestRoomMapStateBridge(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="rfmap_bridge_test_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_parse_room_map_state_extracts_vectors_weights_and_adapters(self) -> None:
        now = 1_750_000_000.0
        payload = {
            "ts": "2025-06-15T12:00:00Z",
            "ts_epoch": now,
            "status": "LIVE",
            "reason": "OK",
            "perturbation_vectors": [
                {
                    "bssid": "AA:BB:CC:DD:EE:01",
                    "band": "5 GHz",
                    "channel_width": "80 MHz",
                    "rssi_dbm": -61.5,
                    "short_var": 3.4,
                    "weight": 1.62,
                },
                {
                    "bssid": "aa:bb:cc:dd:ee:02",
                    "band": "2.4 GHz",
                    "channel_width": "40 MHz",
                    "rssi_dbm": -58.0,
                    "short_var": 0.2,
                },
                {"bssid": "invalid", "rssi_dbm": -55.0},
            ],
            "adapters": {
                "lte_phy_tap": {
                    "adapter": "lte_phy_tap",
                    "status": "LIVE",
                    "reason": "OK",
                    "confidence_boost": 0.09,
                },
                "rtl_sdr": {
                    "adapter": "rtl_sdr",
                    "status": "LIVE",
                    "reason": "OK",
                    "confidence_boost": 0.07,
                },
                "sensor_probe": {
                    "adapter": "sensor_probe",
                    "status": "LIVE",
                    "reason": "STATIONARY_CONFIRMED",
                    "stationary": True,
                    "tilt_delta_deg": 0.4,
                    "confidence_boost": 0.08,
                },
            },
        }
        obs, sample_ts, weights, adapters = rfmap_worker.parse_room_map_state(payload)
        self.assertEqual(sample_ts, now)
        assert obs is not None and weights is not None and adapters is not None
        self.assertEqual(
            obs["aa:bb:cc:dd:ee:01"], {"rssi_dbm": -61.5, "variance_dbm2": 3.4}
        )
        self.assertEqual(
            obs["aa:bb:cc:dd:ee:02"], {"rssi_dbm": -58.0, "variance_dbm2": 0.2}
        )
        self.assertNotIn("invalid", obs)
        self.assertAlmostEqual(weights["aa:bb:cc:dd:ee:01"], 1.62, places=4)
        # Derived fallback from 2.4 GHz (1.0) * 40 MHz (1.1)
        self.assertAlmostEqual(weights["aa:bb:cc:dd:ee:02"], 1.1, places=4)
        self.assertEqual(adapters["sensor_probe"]["stationary"], True)
        self.assertEqual(adapters["lte_phy_tap"]["confidence_boost"], 0.09)
        self.assertEqual(adapters["rtl_sdr"]["confidence_boost"], 0.07)

        # Malformed / missing payloads fail closed
        self.assertEqual(
            rfmap_worker.parse_room_map_state(None), (None, None, None, None)
        )
        self.assertEqual(
            rfmap_worker.parse_room_map_state({"status": "STANDBY", "ts_epoch": now}),
            (None, now, None, None),
        )

        # Upstream STANDBY caused by tilt shift preserves vectors + adapters for tilt guard
        tilted_payload = dict(payload)
        tilted_payload["status"] = "STANDBY"
        tilted_payload["reason"] = "DEVICE_ORIENTATION_SHIFTED"
        tilted_payload["adapters"] = dict(payload["adapters"])
        tilted_payload["adapters"]["sensor_probe"] = {
            "status": "LIVE",
            "reason": "DEVICE_ORIENTATION_SHIFTED",
            "stationary": False,
            "tilt_delta_deg": 24.5,
            "confidence_boost": -0.25,
        }
        t_obs, t_ts, _t_w, t_ad = rfmap_worker.parse_room_map_state(tilted_payload)
        self.assertIsNotNone(t_obs)
        self.assertEqual(t_ts, now)
        assert t_ad is not None
        self.assertIs(t_ad["sensor_probe"]["stationary"], False)

    def test_scorer_applies_link_weights_adapter_boosts_and_tilt_guard(self) -> None:
        now = 1_750_000_000.0
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=False)
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)

        # Perturb living_room (index 6)
        living_idx = [r.room_id for r in fp.rooms].index("living_room")
        live = {
            b: (
                {"rssi_dbm": -66.0, "variance_dbm2": 4.0}
                if i == living_idx
                else (
                    {"rssi_dbm": -59.5, "variance_dbm2": 0.16}
                    if i == (living_idx + 1) % 8
                    else {"rssi_dbm": -58.0, "variance_dbm2": 0.04}
                )
            )
            for i, b in enumerate(bssids)
        }

        base_res = scorer.score(live, sample_ts=now - 1.0, now=now)
        self.assertEqual(base_res["overall_state"], STATE_OCCUPIED)
        self.assertEqual(base_res["active_room"], "living_room")
        self.assertNotIn("adapters", base_res)
        base_living = next(
            r for r in base_res["rooms"] if r["room_id"] == "living_room"
        )

        # Apply 5 GHz / 80 MHz link weights + LIVE multi-radio confidence boosts
        link_weights = {
            b: (1.62 if i == living_idx else 1.0) for i, b in enumerate(bssids)
        }
        adapters = {
            "lte_phy_tap": {
                "status": "LIVE",
                "reason": "OK",
                "confidence_boost": 0.08,
            },
            "rtl_sdr": {
                "status": "LIVE",
                "reason": "OK",
                "confidence_boost": 0.06,
            },
            "sensor_probe": {
                "status": "LIVE",
                "reason": "STATIONARY_CONFIRMED",
                "stationary": True,
                "tilt_delta_deg": 0.3,
                "confidence_boost": 0.08,
            },
        }
        boosted_res = scorer.score(
            live,
            sample_ts=now - 1.0,
            now=now,
            link_weights=link_weights,
            adapter_metadata=adapters,
        )
        self.assertEqual(boosted_res["overall_state"], STATE_OCCUPIED)
        self.assertEqual(boosted_res["active_room"], "living_room")
        self.assertEqual(
            validate_occupancy_state(boosted_res, floorplan=fp, require_active=True),
            [],
        )
        boosted_living = next(
            r for r in boosted_res["rooms"] if r["room_id"] == "living_room"
        )
        self.assertGreater(
            boosted_living["volume_confidence"],
            base_living["volume_confidence"],
        )
        self.assertLessEqual(boosted_living["volume_confidence"], 1.0)
        self.assertGreater(
            boosted_res["perturbation_energy"], base_res["perturbation_energy"]
        )
        self.assertIn("adapters", boosted_res)

        # Tilt guard: sensor_probe stationary=False -> STANDBY across all 8 rooms
        tilted_adapters = {
            "sensor_probe": {
                "status": "LIVE",
                "reason": "DEVICE_ORIENTATION_SHIFTED",
                "stationary": False,
                "tilt_delta_deg": 18.0,
                "confidence_boost": -0.25,
            }
        }
        tilted_res = scorer.score(
            live,
            sample_ts=now - 1.0,
            now=now,
            link_weights=link_weights,
            adapter_metadata=tilted_adapters,
        )
        self.assertEqual(tilted_res["overall_state"], STATE_STANDBY)
        self.assertEqual(tilted_res["reason"], REASON_DEVICE_ORIENTATION_SHIFTED)
        self.assertIsNone(tilted_res["active_room"])
        self.assertEqual(len(tilted_res["rooms"]), 8)
        for r in tilted_res["rooms"]:
            self.assertEqual(r["state"], STATE_STANDBY)
            self.assertIsNone(r["probability"])
            self.assertIsNone(r["volume_confidence"])

        # Stale timestamp still triggers STALE_RF_INPUT even when tilted
        stale_tilted = scorer.score(
            live,
            sample_ts=now - 120.0,
            now=now,
            link_weights=link_weights,
            adapter_metadata=tilted_adapters,
        )
        self.assertEqual(stale_tilted["overall_state"], STATE_STANDBY)
        self.assertEqual(stale_tilted["reason"], REASON_STALE_RF_INPUT)

    def test_worker_cli_room_map_state_fresh_stale_missing_malformed_and_tilted(
        self,
    ) -> None:
        out_dir = Path(self.tmpdir) / "rfmap_out"
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=True)
        RoomCalibrationStore(out_dir / "room_calibration.json").save(cal)

        kitchen_idx = [r.room_id for r in fp.rooms].index("kitchen")
        state_file = Path(self.tmpdir) / "room_map_state.json"

        def _make_state(
            *, ts_epoch: float, stationary: bool = True, status: str = "LIVE"
        ) -> Dict[str, Any]:
            vectors = []
            for i, b in enumerate(bssids):
                if i == kitchen_idx:
                    rssi, var, weight = -66.0, 4.0, 1.62
                elif i == (kitchen_idx + 1) % 8:
                    rssi, var, weight = -59.5, 0.16, 1.1
                else:
                    rssi, var, weight = -58.0, 0.04, 1.0
                vectors.append(
                    {
                        "bssid": b,
                        "band": "5 GHz" if i == kitchen_idx else "2.4 GHz",
                        "channel_width": "80 MHz" if i == kitchen_idx else "20 MHz",
                        "rssi_dbm": rssi,
                        "short_var": var,
                        "weight": weight,
                    }
                )
            return {
                "ts": "2027-01-01T00:00:00Z",
                "ts_epoch": ts_epoch,
                "status": status,
                "reason": "OK" if status == "LIVE" else "DEVICE_ORIENTATION_SHIFTED",
                "perturbation_vectors": vectors,
                "adapters": {
                    "lte_phy_tap": {
                        "status": "LIVE",
                        "reason": "OK",
                        "confidence_boost": 0.07,
                    },
                    "rtl_sdr": {
                        "status": "STANDBY",
                        "reason": "RTL_SDR_ABSENT",
                        "confidence_boost": 0.0,
                    },
                    "sensor_probe": {
                        "status": "LIVE",
                        "reason": (
                            "STATIONARY_CONFIRMED"
                            if stationary
                            else "DEVICE_ORIENTATION_SHIFTED"
                        ),
                        "stationary": stationary,
                        "tilt_delta_deg": 0.2 if stationary else 22.0,
                        "confidence_boost": 0.08 if stationary else -0.25,
                    },
                },
            }

        # 1. Fresh valid room_map_state.json -> OCCUPIED kitchen
        write_json_atomic(state_file, _make_state(ts_epoch=time.time()))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rfmap_worker.main(
                [
                    "--out-dir",
                    str(out_dir),
                    "--room-map-state",
                    str(state_file),
                    "--once",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        res = json.loads(buf.getvalue())
        self.assertEqual(res["overall_state"], STATE_OCCUPIED)
        self.assertEqual(res["active_room"], "kitchen")
        self.assertEqual(
            validate_occupancy_state(res, floorplan=fp, require_active=True), []
        )
        persisted = load_json_opt(out_dir / "occupancy_state.json")
        self.assertIsNotNone(persisted)
        assert persisted is not None
        self.assertEqual(persisted["active_room"], "kitchen")

        # 2. Stale room_map_state.json -> STANDBY (STALE_RF_INPUT) across all 8 rooms
        write_json_atomic(state_file, _make_state(ts_epoch=time.time() - 120.0))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rfmap_worker.main(
                [
                    "--out-dir",
                    str(out_dir),
                    "--room-map-state",
                    str(state_file),
                    "--max-stale-sec",
                    "30",
                    "--once",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        stale_res = json.loads(buf.getvalue())
        self.assertEqual(stale_res["overall_state"], STATE_STANDBY)
        self.assertEqual(stale_res["reason"], REASON_STALE_RF_INPUT)
        self.assertEqual(len(stale_res["rooms"]), 8)
        self.assertTrue(all(r["probability"] is None for r in stale_res["rooms"]))

        # 3. Tilted sensor_probe -> STANDBY (DEVICE_ORIENTATION_SHIFTED) across all 8 rooms
        write_json_atomic(
            state_file,
            _make_state(ts_epoch=time.time(), stationary=False, status="STANDBY"),
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rfmap_worker.main(
                [
                    "--out-dir",
                    str(out_dir),
                    "--room-map-state",
                    str(state_file),
                    "--once",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        tilted_res = json.loads(buf.getvalue())
        self.assertEqual(tilted_res["overall_state"], STATE_STANDBY)
        self.assertEqual(tilted_res["reason"], REASON_DEVICE_ORIENTATION_SHIFTED)
        self.assertEqual(len(tilted_res["rooms"]), 8)
        self.assertTrue(all(r["probability"] is None for r in tilted_res["rooms"]))

        # 4. Malformed JSON -> STANDBY (NO_RF_INPUT) across all 8 rooms
        state_file.write_text("{not valid json", encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rfmap_worker.main(
                [
                    "--out-dir",
                    str(out_dir),
                    "--room-map-state",
                    str(state_file),
                    "--once",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        bad_res = json.loads(buf.getvalue())
        self.assertEqual(bad_res["overall_state"], STATE_STANDBY)
        self.assertEqual(bad_res["reason"], REASON_NO_RF_INPUT)
        self.assertEqual(len(bad_res["rooms"]), 8)
        self.assertTrue(all(r["probability"] is None for r in bad_res["rooms"]))

        # 5. Missing file -> STANDBY (NO_RF_INPUT) across all 8 rooms
        missing_file = Path(self.tmpdir) / "does_not_exist.json"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rfmap_worker.main(
                [
                    "--out-dir",
                    str(out_dir),
                    "--room-map-state",
                    str(missing_file),
                    "--once",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        missing_res = json.loads(buf.getvalue())
        self.assertEqual(missing_res["overall_state"], STATE_STANDBY)
        self.assertEqual(missing_res["reason"], REASON_NO_RF_INPUT)
        self.assertEqual(len(missing_res["rooms"]), 8)
        self.assertTrue(all(r["probability"] is None for r in missing_res["rooms"]))

        # 6. Continuous --room-map-state polling loop with DECK_LAB_RFMAP=1
        write_json_atomic(state_file, _make_state(ts_epoch=time.time()))
        with (
            mock.patch.dict(os.environ, {"DECK_LAB_RFMAP": "1"}),
            mock.patch.object(
                rfmap_worker.time,
                "sleep",
                side_effect=KeyboardInterrupt,
            ),
        ):
            rc = rfmap_worker.main(
                [
                    "--out-dir",
                    str(out_dir),
                    "--room-map-state",
                    str(state_file),
                    "--interval-s",
                    "0.2",
                ]
            )
        self.assertEqual(rc, 0)
        persisted = load_json_opt(out_dir / "occupancy_state.json")
        assert persisted is not None
        self.assertEqual(persisted["overall_state"], STATE_OCCUPIED)
        self.assertEqual(persisted["active_room"], "kitchen")

    def test_lab_proc_patterns_includes_rf_room_map_and_soak_counts_rss(self) -> None:
        self.assertIn("rf_room_map.py", LAB_PROC_PATTERNS)

        fake_proc = Path(self.tmpdir) / "proc"
        (fake_proc / "101").mkdir(parents=True)
        (fake_proc / "101" / "cmdline").write_bytes(
            b"python3\x00/root/deck/deck_server.py\x00"
        )
        (fake_proc / "101" / "status").write_text(
            "Name:\tpython3\nVmRSS:\t102400 kB\n", encoding="utf-8"
        )
        (fake_proc / "202").mkdir(parents=True)
        (fake_proc / "202" / "cmdline").write_bytes(
            b"python3\x00/root/deck/lab/rf_room_map.py\x00"
        )
        (fake_proc / "202" / "status").write_text(
            "Name:\tpython3\nVmRSS:\t20480 kB\n", encoding="utf-8"
        )
        (fake_proc / "303").mkdir(parents=True)
        (fake_proc / "303" / "cmdline").write_bytes(
            b"python3\x00/root/deck/lab/rfmap/worker.py\x00--room-map-state\x00/data/local/lab/rf_room_map/room_map_state.json\x00"
        )
        (fake_proc / "303" / "status").write_text(
            "Name:\tpython3\nVmRSS:\t15360 kB\n", encoding="utf-8"
        )
        (fake_proc / "meminfo").write_text(
            "MemTotal:\t4000000 kB\nMemAvailable:\t2048000 kB\n", encoding="utf-8"
        )

        sample = rfmap_soak.sample_pipeline_rss(proc_root=fake_proc)
        self.assertAlmostEqual(sample["production_rss_mb"], 100.0, places=2)
        self.assertAlmostEqual(sample["lab_rss_mb"], 35.0, places=2)
        self.assertAlmostEqual(sample["total_rss_mb"], 135.0, places=2)

    def test_graduation_md_cites_updated_deck_server_lines_and_two_daemon_soak(
        self,
    ) -> None:
        grad_text = (
            REPO_ROOT / "deck" / "lab" / "rfmap" / "GRADUATION.md"
        ).read_text(encoding="utf-8")
        self.assertIn("L3459", grad_text)
        self.assertIn("L3597", grad_text)
        self.assertNotIn("L2915", grad_text)
        self.assertNotIn("L3059", grad_text)
        self.assertIn("rf_room_map.py", grad_text)
        self.assertIn("--room-map-state", grad_text)


if __name__ == "__main__":
    unittest.main()
