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
from deck.lab.wifi_motion_lab import WpaSignalClient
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

    def test_fresnel_anchor_weight_polarity_never_inverts_room_attribution(self) -> None:
        now = 1_750_000_000.0
        base_fp = FloorplanConfig.default()
        living = base_fp.get_room("living_room")
        assert living is not None

        b1 = "aa:bb:cc:dd:01:01"
        b2 = "aa:bb:cc:dd:01:02"
        ap_anchors = {
            b1: APAnchor(
                bssid=b1,
                position=Point3D(x=living.centroid_m.x, y=living.centroid_m.y, z=2.2),
                freq_mhz=2437.0,
                label="living_room",
            )
        }
        fp = FloorplanConfig.default(ap_anchors=ap_anchors)
        quiet = {
            b1: {"mean_rssi_dbm": -60.0, "variance_dbm2": 1.0, "std_dbm": 1.0, "sample_count": 6},
            b2: {"mean_rssi_dbm": -60.0, "variance_dbm2": 1.0, "std_dbm": 1.0, "sample_count": 6},
        }
        # Equal residuals on single Fresnel-weighted BSSID: living_room must not lose to patio
        single_prof = {
            "calibrated": True,
            "sample_count": 6,
            "bssid_profiles": {
                b1: {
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
        scorer_eq = RoomOccupancyScorer(
            floorplan=fp,
            calibration={
                "schema_version": SCHEMA_VERSION,
                "floorplan": fp.to_dict(),
                "quiet_baseline": quiet,
                "rooms": {
                    "living_room": dict(single_prof, room_id="living_room"),
                    "patio": dict(single_prof, room_id="patio"),
                },
            },
        )
        res_eq = scorer_eq.score(
            {b1: {"rssi_dbm": -64.5, "variance_dbm2": 1.0}},
            sample_ts=now,
            now=now,
        )
        by_id = {r["room_id"]: r for r in res_eq["rooms"]}
        self.assertGreater(by_id["living_room"]["fresnel_score"], 0.0)
        self.assertEqual(by_id["patio"]["fresnel_score"], 0.0)
        self.assertGreaterEqual(
            by_id["living_room"]["bayesian_posterior"],
            by_id["patio"]["bayesian_posterior"],
        )
        self.assertGreaterEqual(
            by_id["living_room"]["probability"],
            by_id["patio"]["probability"],
        )

        # Mixed residuals: when Fresnel-intersecting BSSID matches better than non-intersecting BSSID,
        # living_room gets strictly higher posterior than patio.
        two_prof = {
            "calibrated": True,
            "sample_count": 6,
            "bssid_profiles": {
                b1: {
                    "mean_rssi_dbm": -66.0,
                    "variance_dbm2": 1.0,
                    "std_dbm": 1.0,
                    "delta_rssi_dbm": -6.0,
                    "variance_ratio": 1.0,
                    "perturbation_score": 6.0,
                    "sample_count": 6,
                },
                b2: {
                    "mean_rssi_dbm": -66.0,
                    "variance_dbm2": 1.0,
                    "std_dbm": 1.0,
                    "delta_rssi_dbm": -6.0,
                    "variance_ratio": 1.0,
                    "perturbation_score": 6.0,
                    "sample_count": 6,
                },
            },
        }
        scorer_mix = RoomOccupancyScorer(
            floorplan=fp,
            calibration={
                "schema_version": SCHEMA_VERSION,
                "floorplan": fp.to_dict(),
                "quiet_baseline": quiet,
                "rooms": {
                    "living_room": dict(two_prof, room_id="living_room"),
                    "patio": dict(two_prof, room_id="patio"),
                },
            },
        )
        res_mix = scorer_mix.score(
            {
                b1: {"rssi_dbm": -65.8, "variance_dbm2": 1.0},  # tiny residual on Fresnel link
                b2: {"rssi_dbm": -63.0, "variance_dbm2": 1.0},  # larger residual on non-Fresnel link
            },
            sample_ts=now,
            now=now,
        )
        mix_by_id = {r["room_id"]: r for r in res_mix["rooms"]}
        self.assertGreater(
            mix_by_id["living_room"]["bayesian_posterior"],
            mix_by_id["patio"]["bayesian_posterior"],
        )

    def test_twenty_ap_ambient_dilution_preserves_occupancy_for_narrow_and_wide_profiles(self) -> None:
        now = 1_750_000_000.0
        fp = FloorplanConfig.default()
        bssids = [f"22:33:44:55:66:{i + 1:02x}" for i in range(20)]
        quiet = {
            b: {
                "mean_rssi_dbm": -60.0,
                "variance_dbm2": 1.0,
                "std_dbm": 1.0,
                "sample_count": 6,
            }
            for b in bssids
        }
        live_occupied = {
            b: (
                {"rssi_dbm": -62.5, "variance_dbm2": 1.0}
                if i < 2
                else {"rssi_dbm": -60.0, "variance_dbm2": 1.0}
            )
            for i, b in enumerate(bssids)
        }
        live_quiet = {
            b: {"rssi_dbm": -60.0, "variance_dbm2": 1.0}
            for b in bssids
        }

        for profile_bssids in (bssids[:2], bssids):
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
            scorer = RoomOccupancyScorer(
                floorplan=fp,
                calibration={
                    "schema_version": SCHEMA_VERSION,
                    "floorplan": fp.to_dict(),
                    "quiet_baseline": quiet,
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
            res = scorer.score(live_occupied, sample_ts=now, now=now)
            self.assertEqual(res["overall_state"], STATE_OCCUPIED)
            self.assertEqual(res["active_room"], "living_room")
            self.assertGreaterEqual(res["perturbation_energy"], 0.85)

            res_q = scorer.score(live_quiet, sample_ts=now, now=now)
            self.assertEqual(res_q["overall_state"], STATE_QUIET)
            self.assertIsNone(res_q["active_room"])

    def test_signed_rssi_deltas_distinguish_shadowing_from_reflection_and_legacy_fallback(self) -> None:
        now = 1_750_000_000.0
        fp = FloorplanConfig.default()
        b1 = "aa:11:22:33:44:55"
        quiet = build_quiet_baseline([{"bssids": {b1: -60.0}} for _ in range(5)])
        living_prof = build_room_profile(
            "living_room",
            [{"bssids": {b1: -66.0}} for _ in range(5)],
            quiet,
        )
        kitchen_prof = build_room_profile(
            "kitchen",
            [{"bssids": {b1: -54.0}} for _ in range(5)],
            quiet,
        )

        # 1. Single-room shadowing profile rejects opposite-sign +6 dB reflection
        single_scorer = RoomOccupancyScorer(
            floorplan=fp,
            calibration={
                "schema_version": SCHEMA_VERSION,
                "floorplan": fp.to_dict(),
                "quiet_baseline": quiet,
                "rooms": {"living_room": living_prof},
            },
        )
        res_shadow = single_scorer.score(
            {b1: {"rssi_dbm": -66.0, "variance_dbm2": 0.0}},
            sample_ts=now,
            now=now,
        )
        res_reflect = single_scorer.score(
            {b1: {"rssi_dbm": -54.0, "variance_dbm2": 0.0}},
            sample_ts=now,
            now=now,
        )
        shadow_lr = {r["room_id"]: r for r in res_shadow["rooms"]}["living_room"]
        reflect_lr = {r["room_id"]: r for r in res_reflect["rooms"]}["living_room"]
        self.assertLess(reflect_lr["probability"], shadow_lr["probability"])
        self.assertLess(reflect_lr["bayesian_posterior"], shadow_lr["bayesian_posterior"])
        self.assertLess(reflect_lr["cosine_similarity"], shadow_lr["cosine_similarity"])
        self.assertEqual(reflect_lr["cosine_similarity"], 0.0)

        # 2. Two rooms with opposite-sign deltas on same BSSID attribute distinctly
        dual_scorer = RoomOccupancyScorer(
            floorplan=fp,
            calibration={
                "schema_version": SCHEMA_VERSION,
                "floorplan": fp.to_dict(),
                "quiet_baseline": quiet,
                "rooms": {"living_room": living_prof, "kitchen": kitchen_prof},
            },
        )
        res_neg = dual_scorer.score(
            {b1: {"rssi_dbm": -66.0, "variance_dbm2": 0.0}},
            sample_ts=now,
            now=now,
        )
        res_pos = dual_scorer.score(
            {b1: {"rssi_dbm": -54.0, "variance_dbm2": 0.0}},
            sample_ts=now,
            now=now,
        )
        self.assertEqual(res_neg["overall_state"], STATE_OCCUPIED)
        self.assertEqual(res_neg["active_room"], "living_room")
        self.assertEqual(res_pos["overall_state"], STATE_OCCUPIED)
        self.assertEqual(res_pos["active_room"], "kitchen")

        # 3. Legacy SCHEMA_VERSION=1 profile omitting delta_rssi_dbm and mean_rssi_dbm
        legacy_scorer = RoomOccupancyScorer(
            floorplan=fp,
            calibration={
                "schema_version": SCHEMA_VERSION,
                "floorplan": fp.to_dict(),
                "quiet_baseline": quiet,
                "rooms": {
                    "kitchen": {
                        "room_id": "kitchen",
                        "calibrated": True,
                        "sample_count": 5,
                        "bssid_profiles": {
                            b1: {"perturbation_score": 17.142857, "sample_count": 5}
                        },
                    }
                },
            },
        )
        res_legacy = legacy_scorer.score(
            {b1: {"rssi_dbm": -54.0, "variance_dbm2": 0.0}},
            sample_ts=now,
            now=now,
        )
        self.assertEqual(res_legacy["overall_state"], STATE_OCCUPIED)
        self.assertEqual(res_legacy["active_room"], "kitchen")

    def test_non_finite_timestamps_return_standby_and_strict_json(self) -> None:
        now = 1_750_000_000.0
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=True)
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        live = {b: {"rssi_dbm": -66.0, "variance_dbm2": 4.0} for b in bssids}

        for bad_ts in (float("nan"), float("inf"), float("-inf")):
            res = scorer.score(live, sample_ts=bad_ts, now=now)
            self.assertEqual(res["overall_state"], STATE_STANDBY)
            self.assertEqual(res["reason"], REASON_STALE_RF_INPUT)
            self.assertIsNone(res["active_room"])
            self.assertIsNone(res["sample_ts"])
            for r in res["rooms"]:
                self.assertEqual(r["state"], STATE_STANDBY)
                self.assertIsNone(r["probability"])
            serialized = json.dumps(res, allow_nan=False)
            self.assertIsInstance(serialized, str)

        for bad_now in (float("nan"), float("inf")):
            res_bad_now = scorer.score(live, sample_ts=now, now=bad_now)
            self.assertEqual(res_bad_now["overall_state"], STATE_STANDBY)
            self.assertIsNone(res_bad_now["active_room"])
            self.assertIsNone(res_bad_now["sample_ts"])
            json.dumps(res_bad_now, allow_nan=False)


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

    def test_worker_parse_live_snapshot_and_run_once_reject_non_finite_timestamps(self) -> None:
        out_dir = self.tmpdir / "nan_worker"
        out_dir.mkdir()
        fp, cal, bssids = _build_synthetic_8room_fixture(with_ap_anchors=True)
        write_json_atomic(out_dir / "room_calibration.json", cal)
        worker = rfmap_worker.RfmapInferenceWorker(out_dir=out_dir)
        now = 1_750_000_000.0

        for bad_ts in (float("nan"), float("inf"), float("-inf")):
            obs, parsed_ts = rfmap_worker.parse_live_snapshot(
                {
                    "ts": bad_ts,
                    "bssids": {
                        bssids[0]: {
                            "rssi_dbm": -66.0,
                            "variance_dbm2": float("nan"),
                        }
                    },
                }
            )
            self.assertIsNotNone(obs)
            assert obs is not None
            self.assertNotIn("variance_dbm2", obs[bssids[0]])
            self.assertIsNone(parsed_ts)

            res = worker.run_once(obs, sample_ts=bad_ts, now=now)
            self.assertEqual(res["overall_state"], STATE_STANDBY)
            self.assertIsNone(res["active_room"])
            self.assertIsNone(res["sample_ts"])
            json.dumps(res, allow_nan=False)
            saved = load_json_opt(out_dir / "occupancy_state.json")
            self.assertIsNotNone(saved)
            json.dumps(saved, allow_nan=False)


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


if __name__ == "__main__":
    unittest.main()
