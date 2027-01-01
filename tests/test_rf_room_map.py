#!/usr/bin/env python3
"""Unit and integration tests for deck/lab/rf_room_map.py and wifi_motion_lab bssid_vectors."""

from __future__ import annotations

import contextlib
import errno
import io
import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab import rf_room_map as rrm
from deck.lab import runtime
from deck.lab import wifi_motion_lab as wml
from deck.lab import wifi_phy_probe as wpp


def _make_obs(ts: float, vectors: list[dict]) -> dict:
    return {
        "ts": ts,
        "state": "MOTION",
        "sensing_mode": "unassociated_scan",
        "bssid_vectors": vectors,
    }


class TestWifiMotionLabBssidVectors(unittest.TestCase):
    def test_unassociated_scan_emits_bounded_bssid_vectors_and_preserves_legacy_fields(self) -> None:
        cfg = wml.DetectorConfig(
            ambient_top_k=3,
            ambient_warmup_samples=3,
            variance_threshold=1.5,
            z_threshold=2.5,
        )
        det = wml.MotionDetector(cfg)

        # Feed 4 APs so ambient_top_k=3 bounds bssid_vectors to 3 strongest
        rssis_seq = [
            (-50.0, -55.0, -62.0, -78.0),
            (-50.0, -55.0, -62.0, -78.0),
            (-50.0, -55.0, -62.0, -78.0),
            (-58.0, -63.0, -62.0, -78.0),
        ]
        last_res = None
        for idx, (r1, r2, r3, r4) in enumerate(rssis_seq):
            reading = {
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "scan_fresh": True,
                "ambient_bssids": [
                    {"bssid": "aa:00:00:00:00:01", "freq": 5180, "rssi_dbm": r1},
                    {"bssid": "aa:00:00:00:00:02", "freq": 5240, "rssi_dbm": r2},
                    {"bssid": "aa:00:00:00:00:03", "freq": 2437, "rssi_dbm": r3},
                    {"bssid": "aa:00:00:00:00:04", "freq": 2412, "rssi_dbm": r4},
                ],
            }
            last_res = det.update(100.0 + idx * 5.0, reading)

        assert last_res is not None
        # Backward-compatible aggregate fields remain intact
        self.assertEqual(last_res["state"], "MOTION")
        self.assertIsNotNone(last_res["variance"])
        self.assertIsNotNone(last_res["z_score"])
        # Bounded bssid_vectors with full required schema
        vecs = last_res["bssid_vectors"]
        self.assertEqual(len(vecs), 3)
        required_keys = {"bssid", "freq_mhz", "rssi_dbm", "ewma_dbm", "short_var", "z_score"}
        for v in vecs:
            self.assertTrue(required_keys.issubset(v.keys()))
            self.assertIsNotNone(v["short_var"])
            self.assertIsNotNone(v["z_score"])
        by_bssid = {v["bssid"]: v for v in vecs}
        self.assertEqual(by_bssid["aa:00:00:00:00:01"]["freq_mhz"], 5180)
        self.assertEqual(by_bssid["aa:00:00:00:00:03"]["freq_mhz"], 2437)
        self.assertNotIn("aa:00:00:00:00:04", by_bssid)

    def test_associated_mode_and_standby_bssid_vectors(self) -> None:
        cfg = wml.DetectorConfig(warmup_samples=3)
        det = wml.MotionDetector(cfg)
        for i in range(4):
            res = det.update(
                10.0 + i * 0.5,
                {
                    "rssi_dbm": -54.0,
                    "source": "signal_poll",
                    "bssid": "11:22:33:44:55:66",
                    "frequency_mhz": 5220,
                },
            )
        self.assertEqual(res["state"], "STILL")
        self.assertEqual(len(res["bssid_vectors"]), 1)
        vec = res["bssid_vectors"][0]
        self.assertEqual(vec["bssid"], "11:22:33:44:55:66")
        self.assertEqual(vec["freq_mhz"], 5220)
        self.assertEqual(vec["rssi_dbm"], -54.0)
        self.assertIsNotNone(vec["short_var"])
        self.assertIsNotNone(vec["z_score"])

        standby = det.update(20.0, None, error_reason="WIFI_DISCONNECTED")
        self.assertEqual(standby["state"], "STANDBY")
        self.assertEqual(standby["bssid_vectors"], [])


class TestBaselineCalibrationAndPhyEnrichment(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="rf_room_map_cal_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_baseline_calibration_records_mean_var_band_and_width(self) -> None:
        # Populate isolated wifi_phy_probe SQLite DB with 2.4 GHz (20 MHz) and 5 GHz (80 MHz) BSSs
        phy_db = os.path.join(self.tmpdir, "wifi_phy.db")
        conn = wpp.init_lab_db(phy_db)
        now = 1_750_000_100.0
        conn.execute(
            "INSERT INTO bss_phy VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now - 5.0, "aa:00:00:00:00:01", "Room5G", 5180, -52, -92, 40, 1, 100, "80 MHz", None, 1, 0, "[]"),
        )
        conn.execute(
            "INSERT INTO bss_phy VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now - 5.0, "aa:00:00:00:00:02", "Room24G", 2437, -60, -90, 30, 1, 100, "20 MHz", None, 0, 0, "[]"),
        )
        conn.commit()
        conn.close()

        phy_meta, phy_status = rrm.read_wifi_phy_metadata(db_path=phy_db, jsonl_path=None, now=now)
        self.assertEqual(phy_status, "LIVE")
        self.assertEqual(phy_meta["aa:00:00:00:00:01"]["band"], "5 GHz")
        self.assertEqual(phy_meta["aa:00:00:00:00:01"]["channel_width"], "80 MHz")
        self.assertEqual(phy_meta["aa:00:00:00:00:02"]["band"], "2.4 GHz")
        self.assertEqual(phy_meta["aa:00:00:00:00:02"]["channel_width"], "20 MHz")

        observations = [
            _make_obs(
                now - 15.0 + i * 3.0,
                [
                    {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": r5},
                    {"bssid": "aa:00:00:00:00:02", "freq_mhz": 2437, "rssi_dbm": r24},
                ],
            )
            for i, (r5, r24) in enumerate([(-52.0, -60.0), (-52.5, -60.0), (-51.5, -61.0), (-52.0, -59.0)])
        ]

        baseline = rrm.calibrate_room_baseline(
            observations,
            phy_metadata=phy_meta,
            min_samples=3,
            window_s=30.0,
            now=now,
        )
        self.assertEqual(baseline["status"], "CALIBRATED")
        self.assertEqual(baseline["bssid_count"], 2)

        l1 = baseline["links"]["aa:00:00:00:00:01"]
        l2 = baseline["links"]["aa:00:00:00:00:02"]
        self.assertAlmostEqual(l1["mean_rssi_dbm"], -52.0, places=2)
        self.assertGreater(l1["baseline_var"], 0.0)
        self.assertEqual(l1["band"], "5 GHz")
        self.assertEqual(l1["channel_width"], "80 MHz")
        self.assertTrue(l1["ftm_responder"])

        self.assertAlmostEqual(l2["mean_rssi_dbm"], -60.0, places=2)
        self.assertEqual(l2["band"], "2.4 GHz")
        self.assertEqual(l2["channel_width"], "20 MHz")
        self.assertGreater(l1["weight"], l2["weight"])

        # Round-trip atomic persistence
        base_path = os.path.join(self.tmpdir, "room_baseline.json")
        rrm.save_room_baseline(baseline, base_path)
        loaded = rrm.load_room_baseline(base_path)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded["bssid_count"], 2)

    def test_baseline_calibration_standby_when_insufficient_samples(self) -> None:
        baseline = rrm.calibrate_room_baseline([], min_samples=3, now=1_750_000_000.0)
        self.assertEqual(baseline["status"], "STANDBY")
        self.assertEqual(baseline["reason"], "INSUFFICIENT_CALIBRATION_SAMPLES")
        self.assertEqual(baseline["bssid_count"], 0)
        self.assertEqual(baseline["links"], {})


class TestPerturbationClusteringAndBandWeighting(unittest.TestCase):
    def _build_four_ap_baseline(self) -> dict:
        now = 1_750_000_000.0
        cal_obs = [
            _make_obs(
                now - 20.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0 + (0.2 if i % 2 else -0.2)},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0 + (0.2 if i % 2 else -0.2)},
                    {"bssid": "ap:03", "freq_mhz": 2437, "rssi_dbm": -58.0 + (0.2 if i % 2 else -0.2)},
                    {"bssid": "ap:04", "freq_mhz": 2462, "rssi_dbm": -60.0 + (0.2 if i % 2 else -0.2)},
                ],
            )
            for i in range(6)
        ]
        phy_meta = {
            "ap:01": {"freq_mhz": 5180, "band": "5 GHz", "channel_width": "80 MHz"},
            "ap:02": {"freq_mhz": 5240, "band": "5 GHz", "channel_width": "40 MHz"},
            "ap:03": {"freq_mhz": 2437, "band": "2.4 GHz", "channel_width": "20 MHz"},
            "ap:04": {"freq_mhz": 2462, "band": "2.4 GHz", "channel_width": "20 MHz"},
        }
        return rrm.calibrate_room_baseline(
            cal_obs,
            phy_metadata=phy_meta,
            bssid_sector_map={
                "ap:01": "NORTH_EAST",
                "ap:02": "NORTH_EAST",
                "ap:03": "SOUTH_WEST",
                "ap:04": "SOUTH_WEST",
            },
            now=now,
        )

    def test_band_weighted_scoring_prioritizes_5ghz_and_wider_channels(self) -> None:
        now = 1_750_000_050.0
        # Two APs with identical baseline (-55 dBm) and identical perturbation (-60 dBm, short_var=4.0)
        baseline = rrm.calibrate_room_baseline(
            [
                _make_obs(
                    now - 30.0 + i * 2.0,
                    [
                        {"bssid": "ap:5g", "freq_mhz": 5180, "rssi_dbm": -55.0},
                        {"bssid": "ap:24g", "freq_mhz": 2412, "rssi_dbm": -55.0},
                    ],
                )
                for i in range(4)
            ],
            phy_metadata={
                "ap:5g": {"freq_mhz": 5180, "band": "5 GHz", "channel_width": "80 MHz"},
                "ap:24g": {"freq_mhz": 2412, "band": "2.4 GHz", "channel_width": "20 MHz"},
            },
            now=now - 20.0,
        )
        obs = [
            _make_obs(
                now - 2.0,
                [
                    {"bssid": "ap:5g", "freq_mhz": 5180, "rssi_dbm": -60.0, "short_var": 4.0, "z_score": -3.0},
                    {"bssid": "ap:24g", "freq_mhz": 2412, "rssi_dbm": -60.0, "short_var": 4.0, "z_score": -3.0},
                ],
            )
        ]
        vecs = rrm.compute_perturbation_vectors(obs, baseline=baseline)
        by_bssid = {v["bssid"]: v for v in vecs}
        self.assertEqual(by_bssid["ap:5g"]["norm_perturbation"], by_bssid["ap:24g"]["norm_perturbation"])
        self.assertGreater(by_bssid["ap:5g"]["weight"], by_bssid["ap:24g"]["weight"])
        self.assertGreater(by_bssid["ap:5g"]["weighted_score"], by_bssid["ap:24g"]["weighted_score"])

    def test_correlated_subset_fading_clusters_into_localized_sector(self) -> None:
        baseline = self._build_four_ap_baseline()
        now = 1_750_000_100.0
        # AP1 & AP2 fade simultaneously (high positive correlation), AP3 & AP4 stay calm
        fades = [0.0, -3.0, -6.0, -8.0, -5.0, -7.0]
        obs = [
            _make_obs(
                now - 12.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0 + f},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0 + f * 0.9},
                    {"bssid": "ap:03", "freq_mhz": 2437, "rssi_dbm": -58.0},
                    {"bssid": "ap:04", "freq_mhz": 2462, "rssi_dbm": -60.0},
                ],
            )
            for i, f in enumerate(fades)
        ]
        snap = rrm.infer_room_occupancy(obs, baseline=baseline, now=now)
        self.assertEqual(snap["status"], "LIVE")
        self.assertEqual(snap["occupancy_zone"], rrm.ZONE_LOCALIZED_SECTOR)
        self.assertEqual(snap["active_sectors"], ["NORTH_EAST"])
        self.assertEqual(len(snap["clusters"]), 1)
        self.assertEqual(snap["clusters"][0]["bssids"], ["ap:01", "ap:02"])
        self.assertIsNotNone(snap["position_2d"])
        self.assertIsNotNone(snap["position_3d"])
        # Verify high pairwise correlation between ap:01 and ap:02
        pairs = {
            (p["bssid_a"], p["bssid_b"]): p["corr"]
            for p in snap["correlation_matrix"]["pairs"]
        }
        self.assertGreater(pairs[("ap:01", "ap:02")], 0.95)

    def test_opposite_sign_multipath_clusters_into_localized_sector(self) -> None:
        baseline = self._build_four_ap_baseline()
        now = 1_750_000_150.0
        # One occupant causes constructive gain (+d) on ap:01 and shadowing (-d) on ap:02; ap:03 & ap:04 calm
        deltas = [0.0, 3.0, 6.0, 8.0, 5.0, 7.0]
        obs_opp = [
            _make_obs(
                now - 12.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0 + d},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0 - d},
                    {"bssid": "ap:03", "freq_mhz": 2437, "rssi_dbm": -58.0},
                    {"bssid": "ap:04", "freq_mhz": 2462, "rssi_dbm": -60.0},
                ],
            )
            for i, d in enumerate(deltas)
        ]
        obs_same = [
            _make_obs(
                now - 12.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0 - d},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0 - d},
                    {"bssid": "ap:03", "freq_mhz": 2437, "rssi_dbm": -58.0},
                    {"bssid": "ap:04", "freq_mhz": 2462, "rssi_dbm": -60.0},
                ],
            )
            for i, d in enumerate(deltas)
        ]

        snap_opp = rrm.infer_room_occupancy(obs_opp, baseline=baseline, now=now)
        snap_same = rrm.infer_room_occupancy(obs_same, baseline=baseline, now=now)

        pairs = {
            (p["bssid_a"], p["bssid_b"]): p
            for p in snap_opp["correlation_matrix"]["pairs"]
        }
        pair_12 = pairs[("ap:01", "ap:02")]
        self.assertLess(pair_12["corr"], -0.95)
        self.assertIsNotNone(pair_12["magnitude_corr"])
        self.assertGreater(pair_12["magnitude_corr"], 0.95)

        self.assertEqual(snap_opp["status"], "LIVE")
        self.assertEqual(snap_opp["occupancy_zone"], rrm.ZONE_LOCALIZED_SECTOR)
        self.assertEqual(snap_opp["active_sectors"], ["NORTH_EAST"])
        self.assertEqual(len(snap_opp["clusters"]), 1)
        self.assertEqual(snap_opp["clusters"][0]["bssids"], ["ap:01", "ap:02"])
        self.assertEqual(snap_opp["wifi_confidence"], snap_same["wifi_confidence"])
        self.assertEqual(snap_opp["wifi_confidence"], 0.85)

    def test_uncalibrated_ewma_opposite_sign_multipath_and_legacy_corr_fallback(self) -> None:
        now = 1_750_000_180.0
        # Uncalibrated observations with ewma_dbm: ap:01 gains (+d) while ap:02 fades (-d); ap:03 & ap:04 calm
        deltas = [0.0, 2.5, 5.5, 7.5, 4.5, 6.5]
        obs_ewma = [
            _make_obs(
                now - 12.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0 + d, "ewma_dbm": -50.0},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0 - d, "ewma_dbm": -52.0},
                    {"bssid": "ap:03", "freq_mhz": 2437, "rssi_dbm": -58.0, "ewma_dbm": -58.0},
                    {"bssid": "ap:04", "freq_mhz": 2462, "rssi_dbm": -60.0, "ewma_dbm": -60.0},
                ],
            )
            for i, d in enumerate(deltas)
        ]
        snap = rrm.infer_room_occupancy(obs_ewma, baseline=None, now=now)
        pairs = {
            (p["bssid_a"], p["bssid_b"]): p
            for p in snap["correlation_matrix"]["pairs"]
        }
        self.assertLess(pairs[("ap:01", "ap:02")]["corr"], -0.95)
        self.assertGreater(pairs[("ap:01", "ap:02")]["magnitude_corr"], 0.95)
        self.assertEqual(snap["occupancy_zone"], rrm.ZONE_LOCALIZED_SECTOR)
        self.assertEqual(len(snap["clusters"]), 1)
        self.assertEqual(snap["clusters"][0]["bssids"], ["ap:01", "ap:02"])

        # Uncalibrated observations without ewma_dbm emit magnitude_corr=None and fall back to signed corr
        obs_no_ewma = [
            _make_obs(
                now - 12.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0 - d},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0 - d},
                ],
            )
            for i, d in enumerate(deltas)
        ]
        corr_no_ewma = rrm.compute_link_correlation_matrix(obs_no_ewma, baseline=None)
        pair_no_ewma = corr_no_ewma["pairs"][0]
        self.assertGreater(pair_no_ewma["corr"], 0.95)
        self.assertIsNone(pair_no_ewma["magnitude_corr"])

        # Legacy corr_matrix inputs without magnitude_corr still cluster via signed corr
        vecs = rrm.compute_perturbation_vectors(obs_ewma, baseline=None)
        legacy_corr = {
            "bssids": ["ap:01", "ap:02", "ap:03", "ap:04"],
            "pairs": [
                {"bssid_a": "ap:01", "bssid_b": "ap:02", "corr": 0.92, "overlap": 6},
            ],
        }
        clustered_legacy = rrm.cluster_perturbed_links(vecs, legacy_corr)
        self.assertEqual(clustered_legacy["occupancy_zone"], rrm.ZONE_LOCALIZED_SECTOR)
        self.assertEqual(len(clustered_legacy["clusters"]), 1)
        self.assertEqual(clustered_legacy["clusters"][0]["bssids"], ["ap:01", "ap:02"])

        # Explicit magnitude_corr=0.0 must not fall back to signed corr (falsy 0.0 guard)
        zero_mag_corr = {
            "bssids": ["ap:01", "ap:02", "ap:03", "ap:04"],
            "pairs": [
                {
                    "bssid_a": "ap:01",
                    "bssid_b": "ap:02",
                    "corr": 0.99,
                    "magnitude_corr": 0.0,
                    "overlap": 6,
                },
            ],
        }
        clustered_zero_mag = rrm.cluster_perturbed_links(vecs, zero_mag_corr)
        self.assertEqual(clustered_zero_mag["occupancy_zone"], rrm.ZONE_MULTI_SECTOR_TRANSIT)
        self.assertEqual(len(clustered_zero_mag["clusters"]), 2)

    def test_uncorrelated_multi_subset_fading_maps_to_multi_sector_transit(self) -> None:
        baseline = self._build_four_ap_baseline()
        now = 1_750_000_200.0
        # AP1 fades early while AP3 fades in anti-phase; AP2 & AP4 remain calm
        f_a = [-7.0, -8.0, -6.0, -1.0, -2.0, -6.5]
        f_b = [-1.0, -0.5, -2.0, -7.5, -8.0, -1.0]
        obs = [
            _make_obs(
                now - 12.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0 + f_a[i]},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0},
                    {"bssid": "ap:03", "freq_mhz": 2437, "rssi_dbm": -58.0 + f_b[i]},
                    {"bssid": "ap:04", "freq_mhz": 2462, "rssi_dbm": -60.0},
                ],
            )
            for i in range(len(f_a))
        ]
        snap = rrm.infer_room_occupancy(obs, baseline=baseline, now=now)
        self.assertEqual(snap["occupancy_zone"], rrm.ZONE_MULTI_SECTOR_TRANSIT)
        self.assertEqual(len(snap["clusters"]), 2)
        self.assertEqual(snap["active_sectors"], ["NORTH_EAST", "SOUTH_WEST"])
        self.assertIsNotNone(snap["position_3d"]["z_layer"])

    def test_empty_room_returns_empty_zone(self) -> None:
        baseline = self._build_four_ap_baseline()
        now = 1_750_000_300.0
        obs = [
            _make_obs(
                now - 6.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0},
                    {"bssid": "ap:03", "freq_mhz": 2437, "rssi_dbm": -58.0},
                    {"bssid": "ap:04", "freq_mhz": 2462, "rssi_dbm": -60.0},
                ],
            )
            for i in range(4)
        ]
        snap = rrm.infer_room_occupancy(obs, baseline=baseline, now=now)
        self.assertEqual(snap["status"], "LIVE")
        self.assertEqual(snap["occupancy_zone"], rrm.ZONE_EMPTY)
        self.assertEqual(snap["confidence"], 0.0)
        self.assertEqual(snap["active_sectors"], [])
        self.assertIsNone(snap["position_2d"])

    def test_calibrated_empty_room_5ghz_80_and_160mhz_returns_empty_and_zero_score(self) -> None:
        now = 1_750_000_350.0
        # Calibrate three 5 GHz APs (two 80 MHz, one 160 MHz) with non-zero baseline variance
        cal_obs = [
            _make_obs(
                now - 20.0 + i * 2.0,
                [
                    {"bssid": "ap:5g80a", "freq_mhz": 5180, "rssi_dbm": -50.0 + (0.6 if i % 2 else -0.6)},
                    {"bssid": "ap:5g80b", "freq_mhz": 5240, "rssi_dbm": -54.0 + (0.6 if i % 2 else -0.6)},
                    {"bssid": "ap:5g160", "freq_mhz": 5500, "rssi_dbm": -56.0 + (0.6 if i % 2 else -0.6)},
                ],
            )
            for i in range(6)
        ]
        phy_meta = {
            "ap:5g80a": {"freq_mhz": 5180, "band": "5 GHz", "channel_width": "80 MHz"},
            "ap:5g80b": {"freq_mhz": 5240, "band": "5 GHz", "channel_width": "80 MHz"},
            "ap:5g160": {"freq_mhz": 5500, "band": "5 GHz", "channel_width": "160 MHz"},
        }
        baseline = rrm.calibrate_room_baseline(cal_obs, phy_metadata=phy_meta, now=now - 10.0)
        self.assertEqual(baseline["status"], "CALIBRATED")

        # Live observations at exact baseline mean and variance
        live_obs = [
            _make_obs(
                now - 2.0,
                [
                    {
                        "bssid": bssid,
                        "freq_mhz": link["freq_mhz"],
                        "rssi_dbm": link["mean_rssi_dbm"],
                        "short_var": link["baseline_var"],
                        "z_score": 0.0,
                    }
                    for bssid, link in baseline["links"].items()
                ],
            )
        ]
        snap = rrm.infer_room_occupancy(live_obs, baseline=baseline, phy_metadata=phy_meta, now=now)
        self.assertEqual(snap["status"], "LIVE")
        self.assertEqual(snap["occupancy_zone"], rrm.ZONE_EMPTY)
        self.assertEqual(snap["confidence"], 0.0)
        self.assertEqual(snap["active_sectors"], [])
        self.assertEqual(len(snap["perturbation_vectors"]), 3)
        for vec in snap["perturbation_vectors"]:
            self.assertEqual(vec["norm_perturbation"], 0.0)
            self.assertEqual(vec["weighted_score"], 0.0)
            self.assertFalse(vec["active"])

    def test_dual_band_elevation_ratio_uses_unweighted_perturbation(self) -> None:
        now = 1_750_000_400.0
        for width_5g in ("80 MHz", "160 MHz"):
            with self.subTest(width_5g=width_5g):
                phy_meta = {
                    "ap:5g": {"freq_mhz": 5180, "band": "5 GHz", "channel_width": width_5g},
                    "ap:24g": {"freq_mhz": 2412, "band": "2.4 GHz", "channel_width": "20 MHz"},
                }
                baseline = rrm.calibrate_room_baseline(
                    [
                        _make_obs(
                            now - 30.0 + i * 2.0,
                            [
                                {"bssid": "ap:5g", "freq_mhz": 5180, "rssi_dbm": -55.0},
                                {"bssid": "ap:24g", "freq_mhz": 2412, "rssi_dbm": -55.0},
                            ],
                        )
                        for i in range(4)
                    ],
                    phy_metadata=phy_meta,
                    now=now - 20.0,
                )

                # Equal raw perturbation across 5 GHz (80/160 MHz) and 2.4 GHz (20 MHz) -> MID_DIFFUSE
                equal_obs = [
                    _make_obs(
                        now - 2.0,
                        [
                            {"bssid": "ap:5g", "freq_mhz": 5180, "rssi_dbm": -60.0, "short_var": 4.0, "z_score": -3.0},
                            {"bssid": "ap:24g", "freq_mhz": 2412, "rssi_dbm": -60.0, "short_var": 4.0, "z_score": -3.0},
                        ],
                    )
                ]
                equal_snap = rrm.infer_room_occupancy(equal_obs, baseline=baseline, phy_metadata=phy_meta, now=now)
                equal_by_bssid = {v["bssid"]: v for v in equal_snap["perturbation_vectors"]}
                self.assertEqual(
                    equal_by_bssid["ap:5g"]["norm_perturbation"],
                    equal_by_bssid["ap:24g"]["norm_perturbation"],
                )
                self.assertGreater(
                    equal_by_bssid["ap:5g"]["weighted_score"],
                    equal_by_bssid["ap:24g"]["weighted_score"],
                )
                self.assertEqual(equal_snap["position_3d"]["z_layer"], "MID_DIFFUSE")

                # Obstructed 5 GHz link (raw ratio ~0.615 < 0.9, weighted ratio >= 0.99) -> LOW_OR_OBSTRUCTED
                obstructed_obs = [
                    _make_obs(
                        now - 2.0,
                        [
                            {"bssid": "ap:5g", "freq_mhz": 5180, "rssi_dbm": -57.0, "short_var": 1.25, "z_score": -2.0},
                            {"bssid": "ap:24g", "freq_mhz": 2412, "rssi_dbm": -58.5, "short_var": 2.5, "z_score": -3.0},
                        ],
                    )
                ]
                obstructed_snap = rrm.infer_room_occupancy(
                    obstructed_obs, baseline=baseline, phy_metadata=phy_meta, now=now
                )
                obstructed_by_bssid = {v["bssid"]: v for v in obstructed_snap["perturbation_vectors"]}
                raw_ratio = (
                    obstructed_by_bssid["ap:5g"]["norm_perturbation"]
                    / obstructed_by_bssid["ap:24g"]["norm_perturbation"]
                )
                self.assertLess(raw_ratio, 0.9)
                self.assertEqual(obstructed_snap["position_3d"]["z_layer"], "LOW_OR_OBSTRUCTED")

                # Strong 5 GHz line-of-sight fading (raw ratio 2.25 >= 1.5) -> MID_TORSO_LINE_OF_SIGHT
                los_obs = [
                    _make_obs(
                        now - 2.0,
                        [
                            {"bssid": "ap:5g", "freq_mhz": 5180, "rssi_dbm": -60.0, "short_var": 4.25, "z_score": -4.0},
                            {"bssid": "ap:24g", "freq_mhz": 2412, "rssi_dbm": -57.0, "short_var": 1.25, "z_score": -2.0},
                        ],
                    )
                ]
                los_snap = rrm.infer_room_occupancy(los_obs, baseline=baseline, phy_metadata=phy_meta, now=now)
                self.assertEqual(los_snap["position_3d"]["z_layer"], "MID_TORSO_LINE_OF_SIGHT")

    def test_cluster_perturbed_links_elevation_edge_cases(self) -> None:
        empty_corr = {"bssids": [], "matrix": [], "pairs": []}

        # Single-band active links return z_layer = None
        single_band = rrm.cluster_perturbed_links(
            [
                {"bssid": "ap:5g", "band": "5 GHz", "norm_perturbation": 3.0, "weighted_score": 4.86, "active": True},
                {"bssid": "ap:24g", "band": "2.4 GHz", "norm_perturbation": 0.2, "weighted_score": 0.2, "active": False},
            ],
            empty_corr,
        )
        self.assertIsNone(single_band["position_3d"]["z_layer"])

        # Synthetic vectors omitting norm_perturbation fall back to weighted_score without KeyError
        missing_raw = rrm.cluster_perturbed_links(
            [
                {"bssid": "ap:5g", "band": "5 GHz", "weighted_score": 3.0, "active": True},
                {"bssid": "ap:24g", "band": "2.4 GHz", "weighted_score": 3.0, "active": True},
            ],
            empty_corr,
        )
        self.assertEqual(missing_raw["position_3d"]["z_layer"], "MID_DIFFUSE")

        # Zero-mean 2.4 GHz norm_perturbation keeps the max(1e-6, ...) denominator guard
        zero_denom = rrm.cluster_perturbed_links(
            [
                {"bssid": "ap:5g", "band": "5 GHz", "norm_perturbation": 2.0, "weighted_score": 3.24, "active": True},
                {"bssid": "ap:24g", "band": "2.4 GHz", "norm_perturbation": 0.0, "weighted_score": 2.0, "active": True},
            ],
            empty_corr,
        )
        self.assertEqual(zero_denom["position_3d"]["z_layer"], "MID_TORSO_LINE_OF_SIGHT")

    def test_vanished_perturbed_bssid_expires_after_quiet_scans_returning_empty(self) -> None:
        now = 1_750_000_450.0
        stationary = [
            {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0, "ewma_dbm": -50.0, "short_var": 0.05, "z_score": 0.0},
            {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -54.0, "ewma_dbm": -54.0, "short_var": 0.05, "z_score": 0.0},
            {"bssid": "ap:03", "freq_mhz": 2437, "rssi_dbm": -60.0, "ewma_dbm": -60.0, "short_var": 0.05, "z_score": 0.0},
        ]
        # Transient perturbed BSSID appears once at now - 25.0s, followed by 10 quiet scans every 2s
        obs = [
            _make_obs(
                now - 25.0,
                stationary
                + [
                    {
                        "bssid": "ff:99:99:99:99:01",
                        "freq_mhz": 5180,
                        "rssi_dbm": -62.0,
                        "ewma_dbm": -55.0,
                        "short_var": 4.0,
                        "z_score": 4.5,
                    }
                ],
            )
        ]
        for i in range(10):
            obs.append(_make_obs(now - 20.0 + i * 2.0, stationary))

        snap = rrm.infer_room_occupancy(obs, now=now)
        self.assertEqual(snap["status"], "LIVE")
        self.assertEqual(snap["occupancy_zone"], rrm.ZONE_EMPTY)
        self.assertEqual(snap["confidence"], 0.0)
        self.assertEqual(snap["active_sectors"], [])
        tracked = [v["bssid"] for v in snap["perturbation_vectors"]]
        self.assertEqual(tracked, ["ap:01", "ap:02", "ap:03"])
        self.assertNotIn("ff:99:99:99:99:01", tracked)
        self.assertNotIn("ff:99:99:99:99:01", snap["correlation_matrix"]["bssids"])

    def test_single_missed_beacon_stays_tracked_and_zero_max_age_is_strict(self) -> None:
        now = 1_750_000_460.0
        obs = [
            _make_obs(
                now - 4.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0, "short_var": 0.1, "z_score": 0.0},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -55.0, "short_var": 0.1, "z_score": 0.0},
                ],
            ),
            _make_obs(
                now - 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0, "short_var": 0.1, "z_score": 0.0},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -55.0, "short_var": 0.1, "z_score": 0.0},
                ],
            ),
            # ap:02 misses one beacon (age = 2.0s <= DEFAULT_BSSID_MAX_AGE_S)
            _make_obs(
                now,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0, "short_var": 0.1, "z_score": 0.0},
                ],
            ),
        ]
        vecs_default = rrm.compute_perturbation_vectors(obs)
        self.assertEqual([v["bssid"] for v in vecs_default], ["ap:01", "ap:02"])

        # Strict latest-scan mode (max_bssid_age_s=0.0) drops ap:02 immediately
        vecs_strict = rrm.compute_perturbation_vectors(obs, max_bssid_age_s=0.0)
        self.assertEqual([v["bssid"] for v in vecs_strict], ["ap:01"])

        snap_strict = rrm.infer_room_occupancy(obs, max_bssid_age_s=0.0, now=now)
        self.assertEqual([v["bssid"] for v in snap_strict["perturbation_vectors"]], ["ap:01"])
        self.assertEqual(snap_strict["correlation_matrix"]["bssids"], ["ap:01"])

        # Clock skew against wall `now` does not expire fresh BSSIDs (anchored to latest live scan)
        snap_skewed = rrm.infer_room_occupancy(obs, now=now + 600.0)
        self.assertEqual(snap_skewed["status"], "LIVE")
        self.assertEqual([v["bssid"] for v in snap_skewed["perturbation_vectors"]], ["ap:01", "ap:02"])

    def test_timestampless_observations_use_frame_index_recency_fallback(self) -> None:
        def _obs_no_ts(vectors: list[dict]) -> dict:
            return {
                "state": "MOTION",
                "sensing_mode": "unassociated_scan",
                "bssid_vectors": vectors,
            }

        ap_steady = {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0, "short_var": 0.05, "z_score": 0.0}
        ap_transient = {
            "bssid": "ff:99:99:99:99:02",
            "freq_mhz": 5240,
            "rssi_dbm": -62.0,
            "ewma_dbm": -54.0,
            "short_var": 4.0,
            "z_score": 4.0,
        }

        # Two missed trailing frames -> still tracked
        obs_two_missed = [
            _obs_no_ts([ap_steady, ap_transient]),
            _obs_no_ts([ap_steady]),
            _obs_no_ts([ap_steady]),
        ]
        vecs_two = rrm.compute_perturbation_vectors(obs_two_missed)
        self.assertEqual([v["bssid"] for v in vecs_two], ["ap:01", "ff:99:99:99:99:02"])

        # Strict max_bssid_age_s=0.0 allows zero missed frames even without timestamps
        vecs_strict = rrm.compute_perturbation_vectors(obs_two_missed, max_bssid_age_s=0.0)
        self.assertEqual([v["bssid"] for v in vecs_strict], ["ap:01"])

        # Three missed trailing frames -> transient BSSID expires and room returns EMPTY
        obs_three_missed = obs_two_missed + [_obs_no_ts([ap_steady])]
        vecs_three = rrm.compute_perturbation_vectors(obs_three_missed)
        self.assertEqual([v["bssid"] for v in vecs_three], ["ap:01"])

        snap = rrm.infer_room_occupancy(obs_three_missed)
        self.assertEqual(snap["status"], "LIVE")
        self.assertEqual(snap["occupancy_zone"], rrm.ZONE_EMPTY)
        self.assertEqual(snap["confidence"], 0.0)


class TestOptionalAdaptersAndZeroMockIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="rf_room_map_adapt_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_missing_optional_radios_degrade_cleanly_to_standby(self) -> None:
        now = 1_750_000_500.0
        missing = os.path.join(self.tmpdir, "does_not_exist")
        lte = rrm.read_lte_phy_adapter(lte_dir=missing, state_file=missing, now=now)
        rtl = rrm.read_rtl_sdr_adapter(rtl_dir=missing, now=now)
        imu = rrm.read_sensor_orientation_adapter(state_file=missing, jsonl_file=missing, now=now)

        self.assertEqual(lte["status"], "STANDBY")
        self.assertEqual(lte["confidence_boost"], 0.0)
        self.assertEqual(rtl["status"], "STANDBY")
        self.assertEqual(rtl["confidence_boost"], 0.0)
        self.assertEqual(imu["status"], "STANDBY")
        self.assertIsNone(imu["stationary"])
        self.assertEqual(imu["confidence_boost"], 0.0)

    def test_live_optional_adapters_boost_and_orientation_shift_dampens(self) -> None:
        now = 1_750_000_600.0

        # Write realistic lte_phy_tap 0xB112 JSONL with RSSI perturbation
        lte_dir = os.path.join(self.tmpdir, "phy_tap")
        os.makedirs(lte_dir, exist_ok=True)
        with open(os.path.join(lte_dir, "phy_tap_20260101_0001.jsonl"), "w", encoding="utf-8") as fh:
            for idx, rssi in enumerate([-72, -78, -71, -80, -73]):
                fh.write(
                    json.dumps({"type": "phy_0xb112", "rx_ts": now - 10 + idx, "rssi_ant0_dbm": rssi}) + "\n"
                )

        # Write realistic rtl_sdr capture JSONL with ISM433 RSSI variance
        rtl_dir = os.path.join(self.tmpdir, "rtl_sdr")
        os.makedirs(rtl_dir, exist_ok=True)
        runtime.write_json_atomic(os.path.join(rtl_dir, "status.json"), {"state": "CAPTURING"})
        with open(os.path.join(rtl_dir, "capture_ism433_20260101.jsonl"), "w", encoding="utf-8") as fh:
            for idx, rssi in enumerate([-10.0, -16.0, -9.5, -17.0]):
                fh.write(
                    json.dumps(
                        {
                            "ts": runtime.utc_iso(now - 8 + idx),
                            "mode": "ism433",
                            "model": "Acurite-Tower",
                            "id": 101,
                            "channel": "A",
                            "rssi": rssi,
                        }
                    )
                    + "\n"
                )

        # Write realistic sensor_probe stationary orientation state
        sensor_state = os.path.join(self.tmpdir, "sensor_state.json")
        runtime.write_json_atomic(
            sensor_state,
            {
                "ts": now - 1.0,
                "orientation": {"pitch_deg": 1.2, "roll_deg": -0.5, "heading_deg": 90.0, "gravity_mps2": 9.81},
            },
        )

        lte_ad = rrm.read_lte_phy_adapter(lte_dir=lte_dir, state_file=None, now=now)
        rtl_ad = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
        imu_still = rrm.read_sensor_orientation_adapter(
            state_file=sensor_state,
            jsonl_file=None,
            baseline_orientation={"pitch_deg": 1.0, "roll_deg": -0.4, "heading_deg": 91.0},
            now=now,
        )
        self.assertEqual(lte_ad["status"], "LIVE")
        self.assertTrue(lte_ad["perturbed"])
        self.assertGreater(lte_ad["confidence_boost"], 0.0)

        self.assertEqual(rtl_ad["status"], "LIVE")
        self.assertTrue(rtl_ad["perturbed"])
        self.assertGreater(rtl_ad["confidence_boost"], 0.0)

        self.assertEqual(imu_still["status"], "LIVE")
        self.assertTrue(imu_still["stationary"])
        self.assertGreater(imu_still["confidence_boost"], 0.0)

        obs = [
            _make_obs(
                now - 6.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0 - i * 2.5, "short_var": 5.0, "z_score": -3.0},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0 - i * 2.5, "short_var": 5.0, "z_score": -3.0},
                ],
            )
            for i in range(4)
        ]
        snap_wifi_only = rrm.infer_room_occupancy(obs, now=now)
        snap_fused = rrm.infer_room_occupancy(
            obs,
            lte_adapter=lte_ad,
            rtl_adapter=rtl_ad,
            sensor_adapter=imu_still,
            now=now,
        )
        self.assertGreater(snap_fused["confidence"], snap_wifi_only["confidence"])

        # Tablet tilted/moved relative to baseline orientation -> gates output to STANDBY
        imu_moved = rrm.read_sensor_orientation_adapter(
            state_file=sensor_state,
            jsonl_file=None,
            baseline_orientation={"pitch_deg": 35.0, "roll_deg": 0.0, "heading_deg": 90.0},
            now=now,
        )
        self.assertEqual(imu_moved["status"], "LIVE")
        self.assertFalse(imu_moved["stationary"])
        snap_moved = rrm.infer_room_occupancy(
            obs,
            lte_adapter=lte_ad,
            rtl_adapter=rtl_ad,
            sensor_adapter=imu_moved,
            now=now,
        )
        self.assertEqual(snap_moved["status"], "STANDBY")
        self.assertEqual(snap_moved["occupancy_zone"], rrm.ZONE_STANDBY)
        self.assertEqual(snap_moved["reason"], "DEVICE_ORIENTATION_SHIFTED")
        self.assertIsNone(snap_moved["confidence"])
        self.assertIsNone(snap_moved["wifi_confidence"])
        self.assertEqual(snap_moved["active_sectors"], [])
        self.assertEqual(snap_moved["clusters"], [])
        self.assertIsNone(snap_moved["position_2d"])
        self.assertIsNone(snap_moved["position_3d"])

    def test_rtl_sdr_stationary_multi_transmitter_does_not_inflate_variance_or_boost(self) -> None:
        now = 1_750_000_620.0
        rtl_dir = os.path.join(self.tmpdir, "rtl_stationary_multi")
        os.makedirs(rtl_dir, exist_ok=True)
        runtime.write_json_atomic(os.path.join(rtl_dir, "status.json"), {"state": "CAPTURING"})
        records = [
            {"ts": runtime.utc_iso(now - 12), "mode": "ism433", "model": "Acurite-Tower", "id": 101, "channel": "A", "rssi": -5.0},
            {"ts": runtime.utc_iso(now - 10), "mode": "ism433", "model": "Oregon-THGR122N", "id": 202, "channel": 1, "rssi": -15.0},
            {"ts": runtime.utc_iso(now - 8), "mode": "ism433", "model": "Acurite-Tower", "id": 101, "channel": "A", "rssi": -5.0},
            {"ts": runtime.utc_iso(now - 6), "mode": "ism433", "model": "Oregon-THGR122N", "id": 202, "channel": 1, "rssi": -15.0},
            {"ts": runtime.utc_iso(now - 4), "mode": "ism433", "model": "Acurite-Tower", "id": 101, "channel": "A", "rssi": -5.0},
            {"ts": runtime.utc_iso(now - 2), "mode": "ism433", "model": "Oregon-THGR122N", "id": 202, "channel": 1, "rssi": -15.0},
        ]
        with open(os.path.join(rtl_dir, "capture_ism433_20260101.jsonl"), "w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(rec) + "\n")

        rtl_ad = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
        self.assertEqual(rtl_ad["status"], "LIVE")
        self.assertEqual(rtl_ad["reason"], "OK")
        self.assertEqual(rtl_ad["sample_count"], 6)
        self.assertEqual(rtl_ad["rssi_var"], 0.0)
        self.assertFalse(rtl_ad["perturbed"])
        self.assertEqual(rtl_ad["confidence_boost"], 0.0)
        self.assertEqual(rtl_ad["transmitter_count"], 2)
        self.assertEqual(rtl_ad["eligible_transmitter_count"], 2)

        obs = [
            _make_obs(
                now - 6.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0 - i * 2.5, "short_var": 5.0, "z_score": -3.0},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0 - i * 2.5, "short_var": 5.0, "z_score": -3.0},
                ],
            )
            for i in range(4)
        ]
        snap_wifi_only = rrm.infer_room_occupancy(obs, now=now)
        snap_with_rtl = rrm.infer_room_occupancy(obs, rtl_adapter=rtl_ad, now=now)
        self.assertEqual(snap_with_rtl["confidence"], snap_wifi_only["confidence"])

    def test_rtl_sdr_single_frame_per_transmitter_reports_live_without_variance(self) -> None:
        now = 1_750_000_625.0
        rtl_dir = os.path.join(self.tmpdir, "rtl_single_frame_multi")
        os.makedirs(rtl_dir, exist_ok=True)
        runtime.write_json_atomic(os.path.join(rtl_dir, "status.json"), {"state": "CAPTURING"})
        records = [
            {"ts": runtime.utc_iso(now - 6), "mode": "ism433", "model": "Acurite-Tower", "id": 101, "channel": "A", "rssi": -10.0},
            {"ts": runtime.utc_iso(now - 3), "mode": "ism433", "model": "Acurite-Tower", "id": 102, "channel": "B", "rssi": -12.0},
        ]
        with open(os.path.join(rtl_dir, "capture_ism433_20260101.jsonl"), "w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(rec) + "\n")

        rtl_ad = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
        self.assertEqual(rtl_ad["status"], "LIVE")
        self.assertEqual(rtl_ad["reason"], "OK_NO_RSSI_METRIC")
        self.assertEqual(rtl_ad["sample_count"], 2)
        self.assertIsNone(rtl_ad["rssi_var"])
        self.assertFalse(rtl_ad["perturbed"])
        self.assertEqual(rtl_ad["confidence_boost"], 0.0)
        self.assertEqual(rtl_ad["transmitter_count"], 2)
        self.assertEqual(rtl_ad["eligible_transmitter_count"], 0)

    def test_rtl_sdr_perturbed_transmitter_detected_alongside_stationary_transmitter(self) -> None:
        now = 1_750_000_630.0
        rtl_dir = os.path.join(self.tmpdir, "rtl_perturbed_and_stationary")
        os.makedirs(rtl_dir, exist_ok=True)
        runtime.write_json_atomic(os.path.join(rtl_dir, "status.json"), {"state": "CAPTURING"})
        records = [
            # Stationary sensor
            {"ts": runtime.utc_iso(now - 10), "mode": "ism433", "model": "Oregon-THGR122N", "id": 202, "channel": 1, "rssi": -15.0},
            {"ts": runtime.utc_iso(now - 7), "mode": "ism433", "model": "Oregon-THGR122N", "id": 202, "channel": 1, "rssi": -15.0},
            {"ts": runtime.utc_iso(now - 4), "mode": "ism433", "model": "Oregon-THGR122N", "id": 202, "channel": 1, "rssi": -15.0},
            # Perturbed sensor (including case/whitespace/type normalization on identity)
            {"ts": runtime.utc_iso(now - 9), "mode": "ism433", "model": "Acurite-Tower", "id": 0, "channel": 0, "rssi": -8.0},
            {"ts": runtime.utc_iso(now - 6), "mode": "ism433", "model": " acurite-tower ", "id": "0", "channel": "0", "rssi": -13.0},
            {"ts": runtime.utc_iso(now - 3), "mode": "ism433", "model": "ACURITE-TOWER", "id": 0, "channel": 0, "rssi": -7.5},
        ]
        with open(os.path.join(rtl_dir, "capture_ism433_20260101.jsonl"), "w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(rec) + "\n")

        rtl_ad = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
        self.assertEqual(rtl_ad["status"], "LIVE")
        self.assertEqual(rtl_ad["reason"], "OK")
        self.assertEqual(rtl_ad["sample_count"], 6)
        self.assertIsNotNone(rtl_ad["rssi_var"])
        self.assertGreaterEqual(rtl_ad["rssi_var"], rrm.DEFAULT_RTL_VAR_THRESHOLD)
        self.assertTrue(rtl_ad["perturbed"])
        self.assertGreater(rtl_ad["confidence_boost"], 0.0)
        self.assertLessEqual(rtl_ad["confidence_boost"], 0.12)
        self.assertEqual(rtl_ad["transmitter_count"], 2)
        self.assertEqual(rtl_ad["eligible_transmitter_count"], 2)

    def test_rtl_sdr_frames_without_identity_fields_do_not_pool_into_boost(self) -> None:
        now = 1_750_000_635.0
        rtl_dir = os.path.join(self.tmpdir, "rtl_missing_identity")
        os.makedirs(rtl_dir, exist_ok=True)
        runtime.write_json_atomic(os.path.join(rtl_dir, "status.json"), {"state": "CAPTURING"})
        records = [
            {"ts": runtime.utc_iso(now - 8), "mode": "ism433", "rssi": -5.0},
            {"ts": runtime.utc_iso(now - 6), "mode": "ism433", "model": "", "id": None, "channel": "   ", "rssi": -18.0},
            {"ts": runtime.utc_iso(now - 4), "mode": "ism433", "model": None, "id": False, "channel": None, "rssi": -4.0},
        ]
        with open(os.path.join(rtl_dir, "capture_ism433_20260101.jsonl"), "w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(rec) + "\n")

        rtl_ad = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
        self.assertEqual(rtl_ad["status"], "LIVE")
        self.assertEqual(rtl_ad["reason"], "OK_NO_RSSI_METRIC")
        self.assertEqual(rtl_ad["sample_count"], 3)
        self.assertIsNone(rtl_ad["rssi_var"])
        self.assertFalse(rtl_ad["perturbed"])
        self.assertEqual(rtl_ad["confidence_boost"], 0.0)
        self.assertEqual(rtl_ad["transmitter_count"], 0)
        self.assertEqual(rtl_ad["eligible_transmitter_count"], 0)

    def test_rtl_sdr_adapter_prefers_newer_adsb1090_over_older_ism433_by_mtime(self) -> None:
        now = 1_750_001_000.0
        rtl_dir = os.path.join(self.tmpdir, "rtl_sdr_mixed_mtime")
        os.makedirs(rtl_dir, exist_ok=True)
        runtime.write_json_atomic(os.path.join(rtl_dir, "status.json"), {"state": "CAPTURING"})

        ism1 = os.path.join(rtl_dir, "capture_ism433_20260101T100000Z.jsonl")
        ism2 = os.path.join(rtl_dir, "capture_ism433_20260101T110000Z.jsonl")
        adsb = os.path.join(rtl_dir, "capture_adsb1090_20260101T120000Z.jsonl")

        for path, age_s in ((ism1, 3600.0), (ism2, 3500.0)):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"ts": runtime.utc_iso(now - age_s), "mode": "ism433", "rssi": -12.0}) + "\n")
            os.utime(path, (now - age_s, now - age_s))

        with open(adsb, "w", encoding="utf-8") as fh:
            for idx in range(3):
                fh.write(
                    json.dumps({"ts": runtime.utc_iso(now - 5 + idx), "mode": "adsb1090", "raw_hex": "8D4840D6"}) + "\n"
                )
        os.utime(adsb, (now - 1.0, now - 1.0))

        rtl_ad = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
        self.assertEqual(rtl_ad["status"], "LIVE")
        self.assertEqual(rtl_ad["reason"], "OK_NO_RSSI_METRIC")
        self.assertEqual(rtl_ad["sample_count"], 3)

    def test_rtl_sdr_adapter_equal_mtime_breaks_tie_by_timestamp_slug(self) -> None:
        now = 1_750_001_100.0
        rtl_dir = os.path.join(self.tmpdir, "rtl_sdr_equal_mtime")
        os.makedirs(rtl_dir, exist_ok=True)
        # No status.json -> tests absent mode fallback with equal mtimes

        ism1 = os.path.join(rtl_dir, "capture_ism433_20260101T100000Z.jsonl")
        ism2 = os.path.join(rtl_dir, "capture_ism433_20260101T110000Z.jsonl")
        adsb = os.path.join(rtl_dir, "capture_adsb1090_20260101T120000Z.jsonl")

        for path in (ism1, ism2):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"ts": runtime.utc_iso(now - 3600.0), "mode": "ism433", "rssi": -12.0}) + "\n")

        with open(adsb, "w", encoding="utf-8") as fh:
            for idx in range(2):
                fh.write(json.dumps({"ts": runtime.utc_iso(now - 4 + idx), "mode": "adsb1090"}) + "\n")

        same_ns = int(now * 1_000_000_000)
        for path in (ism1, ism2, adsb):
            os.utime(path, ns=(same_ns, same_ns))

        rtl_ad = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
        self.assertEqual(rtl_ad["status"], "LIVE")
        self.assertEqual(rtl_ad["sample_count"], 2)

    def test_rtl_sdr_adapter_respects_active_mode_and_falls_back_when_unmatched(self) -> None:
        now = 1_750_001_200.0
        rtl_dir = os.path.join(self.tmpdir, "rtl_sdr_active_mode")
        os.makedirs(rtl_dir, exist_ok=True)
        runtime.write_json_atomic(
            os.path.join(rtl_dir, "status.json"),
            {"state": "CAPTURING", "mode": "adsb1090"},
        )

        ism1 = os.path.join(rtl_dir, "capture_ism433_20260102T010000Z.jsonl")
        ism2 = os.path.join(rtl_dir, "capture_ism433_20260102T020000Z.jsonl")
        adsb = os.path.join(rtl_dir, "capture_adsb1090_20260101T120000Z.jsonl")

        for path, offset in ((ism1, 2.0), (ism2, 1.0)):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"ts": runtime.utc_iso(now - 3600.0), "mode": "ism433", "rssi": -15.0}) + "\n")
            os.utime(path, (now - offset, now - offset))

        with open(adsb, "w", encoding="utf-8") as fh:
            for idx in range(2):
                fh.write(json.dumps({"ts": runtime.utc_iso(now - 3 + idx), "mode": "adsb1090"}) + "\n")
        os.utime(adsb, (now - 10.0, now - 10.0))

        # Active mode filters to adsb1090 even though ism433 files have newer mtimes
        rtl_ad = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
        self.assertEqual(rtl_ad["status"], "LIVE")
        self.assertEqual(rtl_ad["sample_count"], 2)

        # When mode matches no files, stay in STANDBY instead of reading another mode
        runtime.write_json_atomic(
            os.path.join(rtl_dir, "status.json"),
            {"state": "CAPTURING", "mode": "unknown_mode"},
        )
        ism_live = os.path.join(rtl_dir, "capture_ism433_20260102T030000Z.jsonl")
        with open(ism_live, "w", encoding="utf-8") as fh:
            for idx, rssi in enumerate([-10.0, -18.0, -11.0]):
                fh.write(
                    json.dumps(
                        {
                            "ts": runtime.utc_iso(now - 3 + idx),
                            "mode": "ism433",
                            "model": "Acurite-Tower",
                            "id": 101,
                            "channel": "A",
                            "rssi": rssi,
                        }
                    )
                    + "\n"
                )
        os.utime(ism_live, (now, now))

        rtl_unmatched = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
        self.assertEqual(rtl_unmatched["status"], "STANDBY")
        self.assertEqual(rtl_unmatched["reason"], "RTL_SDR_NO_CAPTURES")
        self.assertEqual(rtl_unmatched["sample_count"], 0)
        self.assertIsNone(rtl_unmatched["rssi_var"])
        self.assertFalse(rtl_unmatched["perturbed"])
        self.assertEqual(rtl_unmatched["confidence_boost"], 0.0)
        self.assertEqual(rtl_unmatched["transmitter_count"], 0)
        self.assertEqual(rtl_unmatched["eligible_transmitter_count"], 0)

    def test_rtl_sdr_adapter_pending_active_mode_output_does_not_read_prior_mode(self) -> None:
        now = 1_750_001_250.0
        rtl_dir = os.path.join(self.tmpdir, "rtl_sdr_pending_output")
        os.makedirs(rtl_dir, exist_ok=True)

        ism_recent = os.path.join(rtl_dir, "capture_ism433_20260102T030000Z.jsonl")
        with open(ism_recent, "w", encoding="utf-8") as fh:
            for idx, rssi in enumerate([-5.0, -20.0]):
                fh.write(
                    json.dumps(
                        {
                            "ts": runtime.utc_iso(now - 10.0 + idx),
                            "mode": "ism433",
                            "model": "Acurite-Tower",
                            "id": 101,
                            "channel": "A",
                            "rssi": rssi,
                        }
                    )
                    + "\n"
                )
        os.utime(ism_recent, (now - 10.0, now - 10.0))

        # capture.py writes CAPTURING + pending output_file before first frame creates the file
        runtime.write_json_atomic(
            os.path.join(rtl_dir, "status.json"),
            {
                "state": "CAPTURING",
                "mode": "adsb1090",
                "ts": runtime.utc_iso(now - 1.0),
                "output_file": "/data/local/lab/rtl_sdr/capture_adsb1090_20260102T030010Z.jsonl",
            },
        )

        rtl_ad = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
        self.assertEqual(rtl_ad["status"], "STANDBY")
        self.assertEqual(rtl_ad["reason"], "RTL_SDR_NO_CAPTURES")
        self.assertEqual(rtl_ad["sample_count"], 0)
        self.assertIsNone(rtl_ad["rssi_var"])
        self.assertFalse(rtl_ad["perturbed"])
        self.assertEqual(rtl_ad["confidence_boost"], 0.0)
        self.assertEqual(rtl_ad["transmitter_count"], 0)
        self.assertEqual(rtl_ad["eligible_transmitter_count"], 0)

    def test_rtl_sdr_adapter_loads_existing_output_file_without_mode_prefix(self) -> None:
        now = 1_750_001_275.0
        rtl_dir = os.path.join(self.tmpdir, "rtl_sdr_custom_output_name")
        os.makedirs(rtl_dir, exist_ok=True)

        custom_output = os.path.join(rtl_dir, "capture_custom_20260102T030020Z.jsonl")
        with open(custom_output, "w", encoding="utf-8") as fh:
            for idx in range(2):
                fh.write(
                    json.dumps(
                        {
                            "ts": runtime.utc_iso(now - 3.0 + idx),
                            "mode": "adsb1090",
                            "raw_hex": "8D4840D6",
                        }
                    )
                    + "\n"
                )
        os.utime(custom_output, (now - 1.0, now - 1.0))

        runtime.write_json_atomic(
            os.path.join(rtl_dir, "status.json"),
            {
                "state": "CAPTURING",
                "mode": "adsb1090",
                "ts": runtime.utc_iso(now - 1.0),
                "output_file": "/data/local/lab/rtl_sdr/capture_custom_20260102T030020Z.jsonl",
            },
        )

        rtl_ad = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
        self.assertEqual(rtl_ad["status"], "LIVE")
        self.assertEqual(rtl_ad["reason"], "OK_NO_RSSI_METRIC")
        self.assertEqual(rtl_ad["sample_count"], 2)
        self.assertEqual(rtl_ad["confidence_boost"], 0.0)

    def test_rtl_sdr_adapter_prioritizes_valid_output_file_and_ignores_external_paths(self) -> None:
        now = 1_750_001_300.0
        rtl_dir = os.path.join(self.tmpdir, "rtl_sdr_output_file")
        os.makedirs(rtl_dir, exist_ok=True)

        stale1 = os.path.join(rtl_dir, "capture_adsb1090_20260102T010000Z.jsonl")
        stale2 = os.path.join(rtl_dir, "capture_adsb1090_20260102T020000Z.jsonl")
        active = os.path.join(rtl_dir, "capture_adsb1090_20260101T120000Z.jsonl")

        for path, offset in ((stale1, 2.0), (stale2, 1.0)):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"ts": runtime.utc_iso(now - 3600.0), "mode": "adsb1090"}) + "\n")
            os.utime(path, (now - offset, now - offset))

        with open(active, "w", encoding="utf-8") as fh:
            for idx in range(3):
                fh.write(json.dumps({"ts": runtime.utc_iso(now - 4 + idx), "mode": "adsb1090"}) + "\n")
        os.utime(active, (now - 20.0, now - 20.0))

        runtime.write_json_atomic(
            os.path.join(rtl_dir, "status.json"),
            {
                "state": "CAPTURING",
                "mode": "adsb1090",
                "output_file": "/data/local/lab/rtl_sdr/capture_adsb1090_20260101T120000Z.jsonl",
            },
        )
        rtl_ad = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
        self.assertEqual(rtl_ad["status"], "LIVE")
        self.assertEqual(rtl_ad["sample_count"], 3)

        # External output_file outside rtl_dir must be ignored safely
        os.unlink(active)
        outside_dir = os.path.join(self.tmpdir, "rtl_sdr_outside")
        os.makedirs(outside_dir, exist_ok=True)
        outside_capture = os.path.join(outside_dir, "capture_adsb1090_20260103T000000Z.jsonl")
        with open(outside_capture, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": runtime.utc_iso(now - 1.0), "mode": "adsb1090"}) + "\n")

        runtime.write_json_atomic(
            os.path.join(rtl_dir, "status.json"),
            {
                "state": "CAPTURING",
                "mode": "adsb1090",
                "output_file": outside_capture,
            },
        )
        rtl_ext = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
        self.assertEqual(rtl_ext["status"], "STANDBY")
        self.assertEqual(rtl_ext["reason"], "RTL_SDR_STALE")

    def test_rtl_capture_sort_key_handles_missing_file_oserror(self) -> None:
        missing = os.path.join(self.tmpdir, "capture_adsb1090_20260101T120000Z.jsonl")
        self.assertEqual(
            rrm._rtl_capture_sort_key(missing),
            (0, "20260101T120000Z", "capture_adsb1090_20260101T120000Z.jsonl"),
        )

    def test_tilt_gating_standby_bypasses_perturbed_lte_and_rtl_boosts(self) -> None:
        now = 1_750_000_650.0
        obs = [
            _make_obs(
                now - 6.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0 - i * 3.0, "short_var": 6.0, "z_score": -3.5},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0 - i * 3.0, "short_var": 6.0, "z_score": -3.5},
                ],
            )
            for i in range(4)
        ]
        lte_perturbed = {
            "adapter": "lte_phy_tap",
            "status": "LIVE",
            "reason": "OK",
            "perturbed": True,
            "confidence_boost": 0.15,
        }
        rtl_perturbed = {
            "adapter": "rtl_sdr",
            "status": "LIVE",
            "reason": "OK",
            "perturbed": True,
            "confidence_boost": 0.12,
        }
        sensor_tilted = {
            "adapter": "sensor_probe",
            "status": "LIVE",
            "reason": "DEVICE_ORIENTATION_SHIFTED",
            "stationary": False,
            "tilt_delta_deg": 45.0,
            "orientation": {"pitch_deg": 45.0, "roll_deg": 0.0, "heading_deg": 90.0},
            "confidence_boost": -0.25,
        }
        snap = rrm.infer_room_occupancy(
            obs,
            lte_adapter=lte_perturbed,
            rtl_adapter=rtl_perturbed,
            sensor_adapter=sensor_tilted,
            now=now,
        )
        self.assertEqual(snap["status"], "STANDBY")
        self.assertEqual(snap["occupancy_zone"], rrm.ZONE_STANDBY)
        self.assertEqual(snap["reason"], "DEVICE_ORIENTATION_SHIFTED")
        self.assertIsNone(snap["confidence"])
        self.assertIsNone(snap["wifi_confidence"])
        self.assertEqual(snap["active_sectors"], [])
        self.assertEqual(snap["clusters"], [])
        self.assertIsNone(snap["position_2d"])
        self.assertIsNone(snap["position_3d"])

    def test_lte_phy_adapter_enforces_non_live_and_stale_state_guards(self) -> None:
        now = 1_750_000_700.0
        lte_dir = os.path.join(self.tmpdir, "phy_tap")
        os.makedirs(lte_dir, exist_ok=True)
        with open(os.path.join(lte_dir, "phy_tap_20260101_0002.jsonl"), "w", encoding="utf-8") as fh:
            for idx, rssi in enumerate([-70, -79, -69, -81, -72]):
                fh.write(
                    json.dumps({"type": "phy_0xb112", "rx_ts": now - 10 + idx, "rssi_ant0_dbm": rssi}) + "\n"
                )

        state_file = os.path.join(self.tmpdir, "lte_phy_tap_state.json")

        non_live_cases = [
            ({"status": "STANDBY", "reason": "tap_silent_timeout", "ts": now - 1.0}, "tap_silent_timeout"),
            ({"status": "STANDBY", "reason": "STANDBY_NO_SIM", "ts": now - 1.0}, "STANDBY_NO_SIM"),
            ({"status": "STANDBY", "reason": "", "ts": now - 1.0}, "LTE_PHY_TAP_STANDBY"),
            ({"status": "STANDBY_NO_SIM", "ts": now - 1.0}, "STANDBY_NO_SIM"),
            ({"status": "ERROR", "ts": now - 1.0}, "ERROR"),
            ({"status": "ERROR", "reason": "diag_io_error", "ts": now - 1.0}, "diag_io_error"),
            ({"status": "STOPPED", "ts": now - 1.0}, "STOPPED"),
            ({"status": "  ", "ts": now - 1.0}, "LTE_PHY_TAP_STANDBY"),
        ]
        for payload, expected_reason in non_live_cases:
            with self.subTest(payload=payload):
                runtime.write_json_atomic(state_file, payload)
                ad = rrm.read_lte_phy_adapter(lte_dir=lte_dir, state_file=state_file, now=now)
                self.assertEqual(ad["status"], "STANDBY")
                self.assertEqual(ad["reason"], expected_reason)
                self.assertEqual(ad["sample_count"], 0)
                self.assertIsNone(ad["rssi_mean_dbm"])
                self.assertIsNone(ad["rssi_var"])
                self.assertFalse(ad["perturbed"])
                self.assertEqual(ad["confidence_boost"], 0.0)

        # Verify infer_room_occupancy adds zero LTE boost during STANDBY
        obs = [
            _make_obs(
                now - 6.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0 - i * 2.5, "short_var": 5.0, "z_score": -3.0},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0 - i * 2.5, "short_var": 5.0, "z_score": -3.0},
                ],
            )
            for i in range(4)
        ]
        runtime.write_json_atomic(
            state_file,
            {"status": "STANDBY", "reason": "tap_silent_timeout", "ts": now - 1.0},
        )
        lte_standby = rrm.read_lte_phy_adapter(lte_dir=lte_dir, state_file=state_file, now=now)
        snap_wifi_only = rrm.infer_room_occupancy(obs, now=now)
        snap_with_standby_lte = rrm.infer_room_occupancy(obs, lte_adapter=lte_standby, now=now)
        self.assertEqual(snap_with_standby_lte["confidence"], snap_wifi_only["confidence"])

        # Stale LIVE state timestamp -> STANDBY with LTE_PHY_TAP_STATE_STALE
        runtime.write_json_atomic(
            state_file,
            {"status": "LIVE", "reason": "streaming", "ts": now - rrm.DEFAULT_MAX_AGE_S - 5.0},
        )
        lte_stale_state = rrm.read_lte_phy_adapter(lte_dir=lte_dir, state_file=state_file, now=now)
        self.assertEqual(lte_stale_state["status"], "STANDBY")
        self.assertEqual(lte_stale_state["reason"], "LTE_PHY_TAP_STATE_STALE")
        self.assertEqual(lte_stale_state["sample_count"], 0)
        self.assertFalse(lte_stale_state["perturbed"])
        self.assertEqual(lte_stale_state["confidence_boost"], 0.0)

        # Fresh LIVE state timestamp -> LIVE with positive confidence boost
        runtime.write_json_atomic(
            state_file,
            {"status": "LIVE", "reason": "streaming", "ts": now - 2.0},
        )
        lte_live = rrm.read_lte_phy_adapter(lte_dir=lte_dir, state_file=state_file, now=now)
        self.assertEqual(lte_live["status"], "LIVE")
        self.assertEqual(lte_live["reason"], "OK")
        self.assertTrue(lte_live["perturbed"])
        self.assertGreater(lte_live["confidence_boost"], 0.0)
        snap_with_live_lte = rrm.infer_room_occupancy(obs, lte_adapter=lte_live, now=now)
        self.assertGreater(snap_with_live_lte["confidence"], snap_wifi_only["confidence"])

        # LIVE state without timestamp skips state-ts rejection and uses packet freshness
        runtime.write_json_atomic(state_file, {"status": "LIVE"})
        lte_live_no_ts = rrm.read_lte_phy_adapter(lte_dir=lte_dir, state_file=state_file, now=now)
        self.assertEqual(lte_live_no_ts["status"], "LIVE")
        self.assertGreater(lte_live_no_ts["confidence_boost"], 0.0)

        # Corrupt JSON state file falls back cleanly to directory/packet freshness checks
        with open(state_file, "w", encoding="utf-8") as fh:
            fh.write("{not valid json")
        lte_corrupt = rrm.read_lte_phy_adapter(lte_dir=lte_dir, state_file=state_file, now=now)
        self.assertEqual(lte_corrupt["status"], "LIVE")
        self.assertGreater(lte_corrupt["confidence_boost"], 0.0)

    def test_rtl_sdr_adapter_allowlists_capturing_and_validates_status_timestamp(self) -> None:
        now = 1_750_000_680.0
        rtl_dir = os.path.join(self.tmpdir, "rtl_sdr_state_guard")
        os.makedirs(rtl_dir, exist_ok=True)
        capture_path = os.path.join(rtl_dir, "capture_ism433_20260101.jsonl")
        with open(capture_path, "w", encoding="utf-8") as fh:
            for idx, rssi in enumerate([-10.0, -18.0, -9.5, -19.0]):
                fh.write(
                    json.dumps(
                        {
                            "ts": runtime.utc_iso(now - 8 + idx),
                            "mode": "ism433",
                            "model": "Acurite-Tower",
                            "id": 101,
                            "channel": "A",
                            "rssi": rssi,
                        }
                    )
                    + "\n"
                )

        status_file = os.path.join(rtl_dir, "status.json")

        non_capturing_cases = [
            ({"state": "STANDBY", "reason": "no_dongle", "ts": runtime.utc_iso(now - 1.0)}, "no_dongle"),
            ({"state": "STANDBY", "reason": "", "ts": runtime.utc_iso(now - 1.0)}, "RTL_SDR_STANDBY"),
            ({"state": "ERROR", "ts": runtime.utc_iso(now - 1.0)}, "ERROR"),
            ({"state": "ERROR", "reason": "libusb_open_failed", "ts": runtime.utc_iso(now - 1.0)}, "libusb_open_failed"),
            ({"state": "RECOVERING", "ts": runtime.utc_iso(now - 1.0)}, "RECOVERING"),
            ({"state": "PROBING", "ts": runtime.utc_iso(now - 1.0)}, "PROBING"),
            ({"state": "UNKNOWN_STATE", "ts": runtime.utc_iso(now - 1.0)}, "UNKNOWN_STATE"),
            ({"state": "   ", "ts": runtime.utc_iso(now - 1.0)}, "RTL_SDR_STANDBY"),
            ({"ts": runtime.utc_iso(now - 1.0)}, "RTL_SDR_STANDBY"),
        ]
        for payload, expected_reason in non_capturing_cases:
            with self.subTest(payload=payload):
                runtime.write_json_atomic(status_file, payload)
                ad = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
                self.assertEqual(ad["status"], "STANDBY")
                self.assertEqual(ad["reason"], expected_reason)
                self.assertEqual(ad["sample_count"], 0)
                self.assertIsNone(ad["rssi_var"])
                self.assertFalse(ad["perturbed"])
                self.assertEqual(ad["confidence_boost"], 0.0)
                self.assertEqual(ad["transmitter_count"], 0)
                self.assertEqual(ad["eligible_transmitter_count"], 0)

        obs = [
            _make_obs(
                now - 6.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0 - i * 2.5, "short_var": 5.0, "z_score": -3.0},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0 - i * 2.5, "short_var": 5.0, "z_score": -3.0},
                ],
            )
            for i in range(4)
        ]
        snap_wifi_only = rrm.infer_room_occupancy(obs, now=now)

        # Verify infer_room_occupancy adds zero RTL-SDR boost when status is ERROR
        runtime.write_json_atomic(
            status_file,
            {"state": "ERROR", "reason": "usb_disconnect", "ts": runtime.utc_iso(now - 1.0)},
        )
        rtl_error = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
        snap_with_error_rtl = rrm.infer_room_occupancy(obs, rtl_adapter=rtl_error, now=now)
        self.assertEqual(snap_with_error_rtl["confidence"], snap_wifi_only["confidence"])

        # Stale CAPTURING status timestamp (ISO ts and numeric ts_epoch) -> STANDBY with RTL_SDR_STATUS_STALE
        for stale_payload in (
            {"state": "CAPTURING", "ts": runtime.utc_iso(now - rrm.DEFAULT_MAX_AGE_S - 5.0)},
            {"state": "CAPTURING", "ts_epoch": now - rrm.DEFAULT_MAX_AGE_S - 5.0},
        ):
            with self.subTest(stale_payload=stale_payload):
                runtime.write_json_atomic(status_file, stale_payload)
                rtl_stale = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
                self.assertEqual(rtl_stale["status"], "STANDBY")
                self.assertEqual(rtl_stale["reason"], "RTL_SDR_STATUS_STALE")
                self.assertEqual(rtl_stale["sample_count"], 0)
                self.assertIsNone(rtl_stale["rssi_var"])
                self.assertFalse(rtl_stale["perturbed"])
                self.assertEqual(rtl_stale["confidence_boost"], 0.0)
                self.assertEqual(rtl_stale["transmitter_count"], 0)
                self.assertEqual(rtl_stale["eligible_transmitter_count"], 0)
                snap_with_stale_rtl = rrm.infer_room_occupancy(obs, rtl_adapter=rtl_stale, now=now)
                self.assertEqual(snap_with_stale_rtl["confidence"], snap_wifi_only["confidence"])

        # Fresh CAPTURING status timestamp (including case/whitespace normalization) -> LIVE with boost
        for fresh_payload in (
            {"state": "CAPTURING", "ts": runtime.utc_iso(now - 2.0)},
            {"state": " capturing ", "ts_epoch": now - 2.0},
        ):
            with self.subTest(fresh_payload=fresh_payload):
                runtime.write_json_atomic(status_file, fresh_payload)
                rtl_live = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
                self.assertEqual(rtl_live["status"], "LIVE")
                self.assertEqual(rtl_live["reason"], "OK")
                self.assertTrue(rtl_live["perturbed"])
                self.assertGreater(rtl_live["confidence_boost"], 0.0)
                snap_with_live_rtl = rrm.infer_room_occupancy(obs, rtl_adapter=rtl_live, now=now)
                self.assertGreater(snap_with_live_rtl["confidence"], snap_wifi_only["confidence"])

        # CAPTURING without ts/ts_epoch skips status-ts rejection and uses frame freshness
        runtime.write_json_atomic(status_file, {"state": "CAPTURING"})
        rtl_no_ts = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
        self.assertEqual(rtl_no_ts["status"], "LIVE")
        self.assertGreater(rtl_no_ts["confidence_boost"], 0.0)

        # Corrupt status.json falls back cleanly to capture file recency checks
        with open(status_file, "w", encoding="utf-8") as fh:
            fh.write("{not valid json")
        rtl_corrupt = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
        self.assertEqual(rtl_corrupt["status"], "LIVE")
        self.assertGreater(rtl_corrupt["confidence_boost"], 0.0)

        # Absent status.json falls back cleanly to capture file recency checks
        os.unlink(status_file)
        rtl_absent = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now)
        self.assertEqual(rtl_absent["status"], "LIVE")
        self.assertGreater(rtl_absent["confidence_boost"], 0.0)

    def test_sensor_orientation_roll_wraparound_and_uncalibrated_yaw_shift(self) -> None:
        now = 1_750_000_700.0
        sensor_state = os.path.join(self.tmpdir, "wrap_sensor_state.json")
        runtime.write_json_atomic(
            sensor_state,
            {
                "ts": now - 1.0,
                "orientation": {"pitch_deg": 0.0, "roll_deg": 179.0, "heading_deg": 90.0, "gravity_mps2": 9.81},
            },
        )
        imu_wrap = rrm.read_sensor_orientation_adapter(
            state_file=sensor_state,
            jsonl_file=None,
            baseline_orientation={"pitch_deg": 0.0, "roll_deg": -179.0, "heading_deg": 90.0},
            now=now,
        )
        self.assertEqual(imu_wrap["status"], "LIVE")
        self.assertEqual(imu_wrap["tilt_delta_deg"], 2.0)
        self.assertTrue(imu_wrap["stationary"])

        # Uncalibrated JSONL roll wraparound (-179 -> +179) stays stationary
        roll_jsonl = os.path.join(self.tmpdir, "roll_wrap.jsonl")
        with open(roll_jsonl, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": now - 4.0, "pitch_deg": 0.0, "roll_deg": -179.0, "heading_deg": 90.0}) + "\n")
            fh.write(json.dumps({"ts": now - 2.0, "pitch_deg": 0.0, "roll_deg": 179.0, "heading_deg": 90.0}) + "\n")
        imu_jsonl_wrap = rrm.read_sensor_orientation_adapter(
            state_file=None,
            jsonl_file=roll_jsonl,
            baseline_orientation=None,
            now=now,
        )
        self.assertEqual(imu_jsonl_wrap["status"], "LIVE")
        self.assertEqual(imu_jsonl_wrap["tilt_delta_deg"], 2.0)
        self.assertTrue(imu_jsonl_wrap["stationary"])

        # Uncalibrated 90-degree yaw shift (baseline_orientation=None) is detected
        yaw_jsonl = os.path.join(self.tmpdir, "yaw_shift.jsonl")
        with open(yaw_jsonl, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": now - 4.0, "pitch_deg": 0.0, "roll_deg": 0.0, "heading_deg": 10.0}) + "\n")
            fh.write(json.dumps({"ts": now - 2.0, "pitch_deg": 0.0, "roll_deg": 0.0, "heading_deg": 100.0}) + "\n")
        imu_yaw = rrm.read_sensor_orientation_adapter(
            state_file=None,
            jsonl_file=yaw_jsonl,
            baseline_orientation=None,
            now=now,
        )
        self.assertEqual(imu_yaw["status"], "LIVE")
        self.assertEqual(imu_yaw["tilt_delta_deg"], 90.0)
        self.assertFalse(imu_yaw["stationary"])
        self.assertEqual(imu_yaw["reason"], "DEVICE_ORIENTATION_SHIFTED")

    def test_failed_recalibration_preserves_existing_calibrated_baseline(self) -> None:
        now = 1_750_000_800.0
        baseline_file = os.path.join(self.tmpdir, "room_baseline.json")
        cal_obs = [
            _make_obs(
                now - 20.0 + i * 2.0,
                [
                    {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -50.0},
                    {"bssid": "aa:00:00:00:00:02", "freq_mhz": 5240, "rssi_dbm": -54.0},
                    {"bssid": "aa:00:00:00:00:03", "freq_mhz": 2437, "rssi_dbm": -60.0},
                ],
            )
            for i in range(4)
        ]
        valid_baseline = rrm.calibrate_room_baseline(cal_obs, now=now - 10.0)
        self.assertEqual(valid_baseline["status"], "CALIBRATED")
        rrm.save_room_baseline(valid_baseline, baseline_file)

        daemon = rrm.RfRoomMapDaemon(
            motion_events_path=os.path.join(self.tmpdir, "missing_events.jsonl"),
            motion_state_path=os.path.join(self.tmpdir, "missing_state.json"),
            phy_db_path=os.path.join(self.tmpdir, "missing_phy.db"),
            phy_jsonl_path=os.path.join(self.tmpdir, "missing_phy.jsonl"),
            lte_dir=os.path.join(self.tmpdir, "missing_lte"),
            lte_state_path=os.path.join(self.tmpdir, "missing_lte.json"),
            rtl_dir=os.path.join(self.tmpdir, "missing_rtl"),
            sensor_state_path=os.path.join(self.tmpdir, "missing_sensor.json"),
            sensor_jsonl_path=os.path.join(self.tmpdir, "missing_sensor.jsonl"),
            baseline_path=baseline_file,
            state_path=os.path.join(self.tmpdir, "room_map_state.json"),
            events_writer=runtime.RotatingJsonlWriter(
                os.path.join(self.tmpdir, "room_map_events.jsonl"), max_total_bytes=65536
            ),
            wall_time_fn=lambda: now,
            sleep_fn=lambda _s: None,
        )
        failed = daemon.run_calibration(calibration_window_s=30.0, min_samples=3)
        self.assertEqual(failed["status"], "STANDBY")
        self.assertEqual(failed["reason"], "INSUFFICIENT_CALIBRATION_SAMPLES")

        # Existing valid calibrated baseline must remain intact on disk
        loaded = rrm.load_room_baseline(baseline_file)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded["status"], "CALIBRATED")
        self.assertEqual(loaded["bssid_count"], 3)
        self.assertEqual(loaded["calibrated_at_epoch"], valid_baseline["calibrated_at_epoch"])

    def test_calibrate_room_baseline_rejects_moving_sensor_and_allows_wifi_only(self) -> None:
        now = 1_750_000_820.0
        cal_obs = [
            _make_obs(
                now - 10.0 + i * 2.0,
                [
                    {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -50.0 + (i % 2) * 0.2},
                    {"bssid": "aa:00:00:00:00:02", "freq_mhz": 5240, "rssi_dbm": -54.0 - (i % 2) * 0.2},
                ],
            )
            for i in range(4)
        ]
        moving_sensor = {
            "adapter": "sensor_probe",
            "status": "LIVE",
            "reason": "DEVICE_ORIENTATION_SHIFTED",
            "stationary": False,
            "tilt_delta_deg": 50.0,
            "orientation": {"pitch_deg": 50.0, "roll_deg": 0.0, "heading_deg": 90.0},
            "confidence_boost": -0.25,
        }
        rejected = rrm.calibrate_room_baseline(
            cal_obs,
            sensor_adapter=moving_sensor,
            min_samples=3,
            window_s=30.0,
            now=now,
        )
        self.assertEqual(rejected["status"], "STANDBY")
        self.assertEqual(rejected["reason"], "DEVICE_ORIENTATION_SHIFTED")
        self.assertEqual(rejected["bssid_count"], 0)
        self.assertEqual(rejected["links"], {})
        self.assertIsNone(rejected["reference_orientation"])

        # ZERO-MOCK Wi-Fi-only mode: STANDBY sensor_probe still calibrates cleanly
        standby_sensor = {
            "adapter": "sensor_probe",
            "status": "STANDBY",
            "reason": "SENSOR_PROBE_ABSENT",
            "stationary": None,
            "tilt_delta_deg": None,
            "orientation": None,
            "confidence_boost": 0.0,
        }
        wifi_only = rrm.calibrate_room_baseline(
            cal_obs,
            sensor_adapter=standby_sensor,
            min_samples=3,
            window_s=30.0,
            now=now,
        )
        self.assertEqual(wifi_only["status"], "CALIBRATED")
        self.assertEqual(wifi_only["bssid_count"], 2)
        self.assertIsNone(wifi_only["reference_orientation"])

    def test_moving_recalibration_preserves_existing_valid_baseline(self) -> None:
        now = 1_750_000_850.0
        baseline_file = os.path.join(self.tmpdir, "moving_room_baseline.json")
        motion_events = os.path.join(self.tmpdir, "moving_motion_events.jsonl")
        motion_state = os.path.join(self.tmpdir, "moving_motion_state.json")
        sensor_state = os.path.join(self.tmpdir, "moving_sensor_state.json")
        sensor_jsonl = os.path.join(self.tmpdir, "moving_sensor_fusion.jsonl")

        # Seed an existing valid stationary baseline with low baseline_var
        prior_obs = [
            _make_obs(
                now - 200.0 + i * 2.0,
                [
                    {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -50.0 + (0.2 if i % 2 else -0.2)},
                    {"bssid": "aa:00:00:00:00:02", "freq_mhz": 5240, "rssi_dbm": -54.0 + (0.2 if i % 2 else -0.2)},
                ],
            )
            for i in range(4)
        ]
        prior_sensor = {
            "adapter": "sensor_probe",
            "status": "LIVE",
            "reason": "STATIONARY_CONFIRMED",
            "stationary": True,
            "tilt_delta_deg": 0.5,
            "orientation": {"pitch_deg": 1.0, "roll_deg": 0.0, "heading_deg": 90.0, "gravity_mps2": 9.81},
            "confidence_boost": 0.08,
        }
        valid_baseline = rrm.calibrate_room_baseline(prior_obs, sensor_adapter=prior_sensor, now=now - 180.0)
        self.assertEqual(valid_baseline["status"], "CALIBRATED")
        rrm.save_room_baseline(valid_baseline, baseline_file)

        # Write noisy motion observations during a 50.0 deg shift inside calibration_window_s=90.0
        # (including a shift older than daemon max_age_s=30.0 to verify widened sensor lookback)
        with open(motion_events, "w", encoding="utf-8") as fh:
            for i, rssi in enumerate((-50.0, -68.0, -45.0, -65.0)):
                fh.write(
                    json.dumps(
                        {
                            "ts_epoch": now - 80.0 + i * 20.0,
                            "bssid_vectors": [
                                {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": rssi},
                                {"bssid": "aa:00:00:00:00:02", "freq_mhz": 5240, "rssi_dbm": rssi - 4.0},
                            ],
                        }
                    )
                    + "\n"
                )
        with open(sensor_jsonl, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": now - 80.0, "pitch_deg": 1.0, "roll_deg": 0.0, "heading_deg": 90.0}) + "\n")
            fh.write(json.dumps({"ts": now - 50.0, "pitch_deg": 51.0, "roll_deg": 0.0, "heading_deg": 90.0}) + "\n")
            fh.write(json.dumps({"ts": now - 5.0, "pitch_deg": 1.2, "roll_deg": 0.0, "heading_deg": 90.0}) + "\n")
        runtime.write_json_atomic(
            sensor_state,
            {
                "ts": now - 1.0,
                "orientation": {"pitch_deg": 1.1, "roll_deg": 0.0, "heading_deg": 90.0, "gravity_mps2": 9.81},
            },
        )

        daemon = rrm.RfRoomMapDaemon(
            motion_events_path=motion_events,
            motion_state_path=motion_state,
            phy_db_path=os.path.join(self.tmpdir, "missing_phy.db"),
            phy_jsonl_path=os.path.join(self.tmpdir, "missing_phy.jsonl"),
            lte_dir=os.path.join(self.tmpdir, "missing_lte"),
            lte_state_path=os.path.join(self.tmpdir, "missing_lte.json"),
            rtl_dir=os.path.join(self.tmpdir, "missing_rtl"),
            sensor_state_path=sensor_state,
            sensor_jsonl_path=sensor_jsonl,
            baseline_path=baseline_file,
            state_path=os.path.join(self.tmpdir, "moving_room_state.json"),
            events_writer=runtime.RotatingJsonlWriter(
                os.path.join(self.tmpdir, "moving_room_events.jsonl"), max_total_bytes=65536
            ),
            max_age_s=30.0,
            wall_time_fn=lambda: now,
            sleep_fn=lambda _s: None,
        )
        recal = daemon.run_calibration(calibration_window_s=90.0, min_samples=3)
        self.assertEqual(recal["status"], "STANDBY")
        self.assertEqual(recal["reason"], "DEVICE_ORIENTATION_SHIFTED")
        self.assertEqual(recal["bssid_count"], 0)
        self.assertEqual(recal["links"], {})
        self.assertIsNone(recal["reference_orientation"])

        # Existing valid baseline must remain completely unchanged on disk
        loaded = rrm.load_room_baseline(baseline_file)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded, valid_baseline)

    def test_calibrated_mid_window_excursion_and_state_jump_gate_inference_to_standby(self) -> None:
        now = 1_750_000_880.0
        base_orient = {"pitch_deg": 1.0, "roll_deg": 0.0, "heading_deg": 90.0, "gravity_mps2": 9.81}

        sensor_state = os.path.join(self.tmpdir, "excursion_sensor_state.json")
        sensor_jsonl = os.path.join(self.tmpdir, "excursion_sensor_fusion.jsonl")
        # Mid-window 45 deg pitch and 55 deg heading excursion that returns near rest
        with open(sensor_jsonl, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": now - 12.0, "pitch_deg": 1.0, "roll_deg": 0.0, "heading_deg": 90.0}) + "\n")
            fh.write(json.dumps({"ts": now - 6.0, "pitch_deg": 46.0, "roll_deg": 0.0, "heading_deg": 145.0}) + "\n")
            fh.write(json.dumps({"ts": now - 2.0, "pitch_deg": 1.5, "roll_deg": 0.2, "heading_deg": 91.0}) + "\n")
        runtime.write_json_atomic(
            sensor_state,
            {
                "ts": now - 1.0,
                "orientation": {"pitch_deg": 1.2, "roll_deg": 0.1, "heading_deg": 90.5, "gravity_mps2": 9.81},
            },
        )

        imu_excursion = rrm.read_sensor_orientation_adapter(
            state_file=sensor_state,
            jsonl_file=sensor_jsonl,
            baseline_orientation=base_orient,
            now=now,
        )
        self.assertEqual(imu_excursion["status"], "LIVE")
        self.assertFalse(imu_excursion["stationary"])
        self.assertEqual(imu_excursion["reason"], "DEVICE_ORIENTATION_SHIFTED")
        self.assertGreaterEqual(imu_excursion["tilt_delta_deg"], 55.0)
        self.assertEqual(imu_excursion["confidence_boost"], -0.25)

        cal_obs = [
            _make_obs(
                now - 100.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0},
                ],
            )
            for i in range(4)
        ]
        baseline = rrm.calibrate_room_baseline(cal_obs, now=now - 90.0)
        self.assertEqual(baseline["status"], "CALIBRATED")

        perturbed_obs = [
            _make_obs(
                now - 6.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -58.0 - i * 2.0, "short_var": 6.0, "z_score": -3.5},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0, "short_var": 0.1, "z_score": 0.0},
                ],
            )
            for i in range(4)
        ]
        snap = rrm.infer_room_occupancy(
            perturbed_obs,
            baseline=baseline,
            sensor_adapter=imu_excursion,
            now=now,
        )
        self.assertEqual(snap["status"], "STANDBY")
        self.assertEqual(snap["occupancy_zone"], rrm.ZONE_STANDBY)
        self.assertEqual(snap["reason"], "DEVICE_ORIENTATION_SHIFTED")
        self.assertIsNone(snap["confidence"])

        # Fresh sensor_state.json jump relative to a single sensor_fusion.jsonl sample is detected
        jump_state = os.path.join(self.tmpdir, "jump_sensor_state.json")
        jump_jsonl = os.path.join(self.tmpdir, "jump_sensor_fusion.jsonl")
        with open(jump_jsonl, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": now - 5.0, "pitch_deg": 0.0, "roll_deg": 0.0, "heading_deg": 90.0}) + "\n")
        runtime.write_json_atomic(
            jump_state,
            {
                "ts": now - 1.0,
                "orientation": {"pitch_deg": 25.0, "roll_deg": 0.0, "heading_deg": 90.0, "gravity_mps2": 9.81},
            },
        )
        imu_jump = rrm.read_sensor_orientation_adapter(
            state_file=jump_state,
            jsonl_file=jump_jsonl,
            baseline_orientation=None,
            now=now,
        )
        self.assertEqual(imu_jump["status"], "LIVE")
        self.assertFalse(imu_jump["stationary"])
        self.assertEqual(imu_jump["reason"], "DEVICE_ORIENTATION_SHIFTED")
        self.assertGreaterEqual(imu_jump["tilt_delta_deg"], 25.0)

    def test_wifi_phy_metadata_uses_ts_index_and_bounds_query_window(self) -> None:
        now = 1_750_000_900.0
        phy_db = os.path.join(self.tmpdir, "wifi_phy_indexed.db")
        conn = wpp.init_lab_db(phy_db)
        # Insert 300 old rows outside max_age_s window plus recent rows for 3 BSSIDs
        old_rows = [
            (
                now - 3600.0 + idx * 5.0,
                f"aa:00:00:00:00:0{(idx % 3) + 1}",
                "OldSSID",
                5180,
                -70,
                -92,
                22,
                1,
                100,
                "20 MHz",
                None,
                0,
                0,
                "[]",
            )
            for idx in range(300)
        ]
        conn.executemany("INSERT INTO bss_phy VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", old_rows)
        recent_rows = [
            (now - 20.0, "aa:00:00:00:00:01", "Room5G_Old", 5180, -55, -92, 37, 1, 100, "40 MHz", None, 0, 0, "[]"),
            (now - 5.0, "aa:00:00:00:00:01", "Room5G_New", 5180, -51, -92, 41, 1, 100, "80 MHz", None, 1, 0, "[]"),
            (now - 8.0, "aa:00:00:00:00:02", "Room5G_160", 5500, -53, -92, 39, 1, 100, "160 MHz", None, 1, 0, "[]"),
            (now - 3.0, "aa:00:00:00:00:03", "Room24G", 2437, -60, -90, 30, 1, 100, "20 MHz", None, 0, 0, "[]"),
        ]
        conn.executemany("INSERT INTO bss_phy VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", recent_rows)
        conn.commit()

        plan_rows = conn.execute("EXPLAIN QUERY PLAN " + rrm._PHY_DB_RECENT_QUERY, (now - 60.0,)).fetchall()
        plan_text = " ".join(str(row[-1]) for row in plan_rows)
        conn.close()

        self.assertIn("SEARCH bss_phy USING INDEX idx_bss_phy_ts", plan_text)
        self.assertNotIn("SCAN bss_phy", plan_text)

        meta, status = rrm.read_wifi_phy_metadata(
            db_path=phy_db,
            jsonl_path=None,
            now=now,
            max_age_s=60.0,
        )
        self.assertEqual(status, "LIVE")
        self.assertEqual(set(meta.keys()), {"aa:00:00:00:00:01", "aa:00:00:00:00:02", "aa:00:00:00:00:03"})
        self.assertEqual(meta["aa:00:00:00:00:01"]["ssid"], "Room5G_New")
        self.assertEqual(meta["aa:00:00:00:00:01"]["channel_width"], "80 MHz")
        self.assertEqual(meta["aa:00:00:00:00:02"]["channel_width"], "160 MHz")

        # Stale DB outside max_age_s returns STANDBY_PHY_EMPTY
        stale_meta, stale_status = rrm.read_wifi_phy_metadata(
            db_path=phy_db,
            jsonl_path=None,
            now=now + 600.0,
            max_age_s=60.0,
        )
        self.assertEqual(stale_meta, {})
        self.assertEqual(stale_status, "STANDBY_PHY_EMPTY")

    def test_wifi_phy_fail_closed_on_stale_and_timeless_inputs(self) -> None:
        # 1. Stale (7-day-old) SQLite DB with now=None must return STANDBY_PHY_EMPTY
        stale_ts = time.time() - 604_800.0
        stale_db = os.path.join(self.tmpdir, "stale_wifi_phy.db")
        conn = wpp.init_lab_db(stale_db)
        conn.execute(
            "INSERT INTO bss_phy VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (stale_ts, "aa:00:00:00:00:01", "Old5G", 5180, -52, -92, 40, 1, 100, "80 MHz", None, 1, 0, "[]"),
        )
        conn.commit()
        conn.close()

        meta_db, status_db = rrm.read_wifi_phy_metadata(db_path=stale_db, jsonl_path=None)
        self.assertEqual((meta_db, status_db), ({}, "STANDBY_PHY_EMPTY"))

        # 2. Stale (7-day-old) JSONL file with now=None must return STANDBY_PHY_EMPTY
        stale_jsonl = os.path.join(self.tmpdir, "stale_wifi_phy.jsonl")
        with open(stale_jsonl, "w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts": stale_ts,
                        "bss": [
                            {"bssid": "aa:00:00:00:00:01", "ssid": "Old5G", "freq": 5180, "width": "80 MHz"}
                        ],
                    }
                )
                + "\n"
            )

        meta_jsonl, status_jsonl = rrm.read_wifi_phy_metadata(db_path=None, jsonl_path=stale_jsonl)
        self.assertEqual((meta_jsonl, status_jsonl), ({}, "STANDBY_PHY_EMPTY"))

        # 3. Missing or unparseable JSONL timestamps with explicit now must return STANDBY_PHY_EMPTY
        now = 1_750_000_500.0
        bad_ts_jsonl = os.path.join(self.tmpdir, "bad_ts_wifi_phy.jsonl")
        with open(bad_ts_jsonl, "w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "bss": [
                            {"bssid": "aa:00:00:00:00:01", "ssid": "NoTs", "freq": 2437, "width": "20 MHz"}
                        ]
                    }
                )
                + "\n"
            )
            fh.write(
                json.dumps(
                    {
                        "ts": "not-a-timestamp",
                        "bss": [
                            {"bssid": "aa:00:00:00:00:02", "ssid": "BadTs", "freq": 2437, "width": "20 MHz"}
                        ],
                    }
                )
                + "\n"
            )

        meta_bad, status_bad = rrm.read_wifi_phy_metadata(db_path=None, jsonl_path=bad_ts_jsonl, now=now)
        self.assertEqual((meta_bad, status_bad), ({}, "STANDBY_PHY_EMPTY"))

        # 4. Fresh 5s-old SQLite row must not be overwritten by timeless or older JSONL entries
        fresh_db = os.path.join(self.tmpdir, "fresh_wifi_phy.db")
        conn = wpp.init_lab_db(fresh_db)
        conn.execute(
            "INSERT INTO bss_phy VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now - 5.0, "aa:00:00:00:00:01", "Room5G", 5180, -52, -92, 40, 1, 100, "80 MHz", None, 1, 0, "[]"),
        )
        # Non-numeric SQLite ts row should be skipped rather than stored with ts=None
        conn.execute(
            "INSERT INTO bss_phy VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("corrupt-ts", "aa:00:00:00:00:99", "BadRow", 2437, -65, -90, 25, 1, 100, "20 MHz", None, 0, 0, "[]"),
        )
        conn.commit()
        conn.close()

        mixed_jsonl = os.path.join(self.tmpdir, "mixed_wifi_phy.jsonl")
        with open(mixed_jsonl, "w", encoding="utf-8") as fh:
            # Timestamp-less JSONL entry for same BSSID (2.4 GHz 20 MHz)
            fh.write(
                json.dumps(
                    {
                        "bss": [
                            {"bssid": "aa:00:00:00:00:01", "ssid": "Timeless24G", "freq": 2437, "width": "20 MHz"}
                        ]
                    }
                )
                + "\n"
            )
            # Older valid JSONL entry (20s old) for same BSSID
            fh.write(
                json.dumps(
                    {
                        "ts": now - 20.0,
                        "bss": [
                            {"bssid": "aa:00:00:00:00:01", "ssid": "Older24G", "freq": 2437, "width": "20 MHz"}
                        ],
                    }
                )
                + "\n"
            )

        meta_merged, status_merged = rrm.read_wifi_phy_metadata(
            db_path=fresh_db,
            jsonl_path=mixed_jsonl,
            now=now,
            max_age_s=60.0,
        )
        self.assertEqual(status_merged, "LIVE")
        self.assertEqual(set(meta_merged.keys()), {"aa:00:00:00:00:01"})
        entry = meta_merged["aa:00:00:00:00:01"]
        self.assertEqual(entry["ssid"], "Room5G")
        self.assertEqual(entry["band"], "5 GHz")
        self.assertEqual(entry["channel_width"], "80 MHz")
        self.assertEqual(entry["width_mhz"], 80)
        self.assertEqual(entry["source"], "wifi_phy_db")
        self.assertAlmostEqual(entry["ts"], now - 5.0)

    def test_zero_mock_when_all_inputs_absent_and_lock_contention(self) -> None:
        missing_phy_db = os.path.join(self.tmpdir, "missing_wifi_phy.db")
        state_path = os.path.join(self.tmpdir, "room_map_state.json")
        events_path = os.path.join(self.tmpdir, "room_map_events.jsonl")
        baseline_path = os.path.join(self.tmpdir, "room_baseline.json")
        lock_path = os.path.join(self.tmpdir, "rf_room_map.lock")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rrm.main(
                [
                    "--once",
                    "--json",
                    "--motion-events",
                    os.path.join(self.tmpdir, "no_events.jsonl"),
                    "--motion-state",
                    os.path.join(self.tmpdir, "no_state.json"),
                    "--phy-db",
                    missing_phy_db,
                    "--phy-jsonl",
                    os.path.join(self.tmpdir, "no_phy.jsonl"),
                    "--lte-dir",
                    os.path.join(self.tmpdir, "no_lte"),
                    "--rtl-dir",
                    os.path.join(self.tmpdir, "no_rtl"),
                    "--sensor-state",
                    os.path.join(self.tmpdir, "no_sensor.json"),
                    "--sensor-jsonl",
                    os.path.join(self.tmpdir, "no_sensor.jsonl"),
                    "--baseline-file",
                    baseline_path,
                    "--state-file",
                    state_path,
                    "--events-file",
                    events_path,
                    "--lockfile",
                    lock_path,
                ]
            )
        self.assertEqual(rc, 0)
        snap = json.loads(buf.getvalue())
        self.assertEqual(snap["status"], "STANDBY")
        self.assertEqual(snap["occupancy_zone"], rrm.ZONE_STANDBY)
        self.assertIsNone(snap["confidence"])
        self.assertEqual(snap["bssid_count"], 0)
        self.assertEqual(snap["perturbation_vectors"], [])
        self.assertEqual(snap["adapters"]["lte_phy_tap"]["status"], "STANDBY")
        self.assertEqual(snap["adapters"]["rtl_sdr"]["status"], "STANDBY")
        self.assertEqual(snap["adapters"]["sensor_probe"]["status"], "STANDBY")
        # Read-only PHY check must never create a missing SQLite DB
        self.assertFalse(os.path.exists(missing_phy_db))

        # Contended lock exits cleanly with STANDBY_LOCK_CONTENDED
        with runtime.LabInstanceLock(lock_path):
            lock_buf = io.StringIO()
            with contextlib.redirect_stdout(lock_buf):
                rc2 = rrm.main(["--once", "--lockfile", lock_path])
            self.assertEqual(rc2, 0)
            self.assertIn("STANDBY", lock_buf.getvalue())
            self.assertIn(runtime.STANDBY_LOCK_CONTENDED, lock_buf.getvalue())

            # --summary still works read-only while lock is held
            sum_buf = io.StringIO()
            with contextlib.redirect_stdout(sum_buf):
                rc3 = rrm.main(
                    ["--summary", "--json", "--state-file", state_path, "--baseline-file", baseline_path]
                )
            self.assertEqual(rc3, 0)
            summary = json.loads(sum_buf.getvalue())
            self.assertEqual(summary["status"], "STANDBY")

    def test_lab_paths_and_direct_script_execution(self) -> None:
        for p in (
            rrm.DEFAULT_LAB_DIR,
            rrm.DEFAULT_BASELINE_FILE,
            rrm.DEFAULT_STATE_FILE,
            rrm.DEFAULT_EVENTS_FILE,
            rrm.DEFAULT_LOCKFILE,
        ):
            self.assertTrue(p.startswith("/data/local/lab/rf_room_map"), f"Unexpected path: {p}")

        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "deck" / "lab" / "rf_room_map.py"), "--help"],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_end_to_end_motion_daemon_to_rf_room_map_calibration_and_inference(self) -> None:
        motion_state = os.path.join(self.tmpdir, "wifi_motion_state.json")
        motion_events = os.path.join(self.tmpdir, "wifi_motion_events.jsonl")
        phy_db = os.path.join(self.tmpdir, "wifi_phy.db")
        baseline_file = os.path.join(self.tmpdir, "room_baseline.json")
        room_state = os.path.join(self.tmpdir, "room_map_state.json")
        room_events = os.path.join(self.tmpdir, "room_map_events.jsonl")

        now_box = [1_750_001_000.0]

        # Seed wifi_phy_probe SQLite DB
        conn = wpp.init_lab_db(phy_db)
        conn.execute(
            "INSERT INTO bss_phy VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now_box[0], "aa:00:00:00:00:01", "Lab5G", 5180, -52, -92, 40, 1, 100, "80 MHz", None, 1, 0, "[]"),
        )
        conn.execute(
            "INSERT INTO bss_phy VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now_box[0], "aa:00:00:00:00:02", "Lab24G", 2437, -58, -90, 32, 1, 100, "20 MHz", None, 0, 0, "[]"),
        )
        conn.commit()
        conn.close()

        # Feed WifiMotionLabDaemon stationary readings (2 warmup + 3 post-warmup STILL),
        # calibrate, then feed localized fading
        frames = [
            # 5 stationary empty-room frames (first 2 are STANDBY/WARMUP with ambient_warmup_samples=3,
            # next 3 are post-warmup STILL meeting min_samples=3)
            [
                {"bssid": "aa:00:00:00:00:01", "freq": 5180, "rssi_dbm": -52.0},
                {"bssid": "aa:00:00:00:00:02", "freq": 2437, "rssi_dbm": -58.0},
            ],
            [
                {"bssid": "aa:00:00:00:00:01", "freq": 5180, "rssi_dbm": -52.2},
                {"bssid": "aa:00:00:00:00:02", "freq": 2437, "rssi_dbm": -58.0},
            ],
            [
                {"bssid": "aa:00:00:00:00:01", "freq": 5180, "rssi_dbm": -51.8},
                {"bssid": "aa:00:00:00:00:02", "freq": 2437, "rssi_dbm": -58.1},
            ],
            [
                {"bssid": "aa:00:00:00:00:01", "freq": 5180, "rssi_dbm": -52.0},
                {"bssid": "aa:00:00:00:00:02", "freq": 2437, "rssi_dbm": -57.9},
            ],
            [
                {"bssid": "aa:00:00:00:00:01", "freq": 5180, "rssi_dbm": -52.1},
                {"bssid": "aa:00:00:00:00:02", "freq": 2437, "rssi_dbm": -58.0},
            ],
            # 3 frames with strong fading on 5 GHz AP while 2.4 GHz AP stays calm
            [
                {"bssid": "aa:00:00:00:00:01", "freq": 5180, "rssi_dbm": -59.0},
                {"bssid": "aa:00:00:00:00:02", "freq": 2437, "rssi_dbm": -58.0},
            ],
            [
                {"bssid": "aa:00:00:00:00:01", "freq": 5180, "rssi_dbm": -62.0},
                {"bssid": "aa:00:00:00:00:02", "freq": 2437, "rssi_dbm": -58.0},
            ],
            [
                {"bssid": "aa:00:00:00:00:01", "freq": 5180, "rssi_dbm": -60.5},
                {"bssid": "aa:00:00:00:00:02", "freq": 2437, "rssi_dbm": -58.0},
            ],
        ]
        idx_box = [0]

        class _StubSampler:
            def sample(self):
                i = min(idx_box[0], len(frames) - 1)
                idx_box[0] += 1
                return {
                    "source": "scan_results",
                    "sensing_mode": "unassociated_scan",
                    "scan_fresh": True,
                    "ambient_bssids": frames[i],
                }, None

            def close(self):
                pass

        mono_box = [100.0]

        def _mono():
            mono_box[0] += 5.0
            return mono_box[0]

        def _wall():
            now_box[0] += 5.0
            return now_box[0]

        motion_daemon = wml.WifiMotionLabDaemon(
            sampler=_StubSampler(),  # type: ignore[arg-type]
            detector=wml.MotionDetector(wml.DetectorConfig(ambient_warmup_samples=3)),
            state_path=motion_state,
            events_writer=runtime.RotatingJsonlWriter(motion_events, max_total_bytes=65536),
            monotonic_fn=_mono,
            wall_time_fn=_wall,
            sleep_fn=lambda _s: None,
        )
        room_daemon = rrm.RfRoomMapDaemon(
            motion_events_path=motion_events,
            motion_state_path=motion_state,
            phy_db_path=phy_db,
            phy_jsonl_path=os.path.join(self.tmpdir, "no_phy.jsonl"),
            lte_dir=os.path.join(self.tmpdir, "no_lte"),
            lte_state_path=os.path.join(self.tmpdir, "no_lte.json"),
            rtl_dir=os.path.join(self.tmpdir, "no_rtl"),
            sensor_state_path=os.path.join(self.tmpdir, "no_sensor.json"),
            sensor_jsonl_path=os.path.join(self.tmpdir, "no_sensor.jsonl"),
            baseline_path=baseline_file,
            state_path=room_state,
            events_writer=runtime.RotatingJsonlWriter(room_events, max_total_bytes=65536),
            wall_time_fn=lambda: now_box[0],
            sleep_fn=lambda _s: None,
        )

        # First 2 frames are STANDBY/WARMUP -> calibration and inference must stay STANDBY
        for _ in range(2):
            motion_daemon.step()
        warmup_cal = room_daemon.run_calibration(calibration_window_s=60.0, min_samples=3)
        self.assertEqual(warmup_cal["status"], "STANDBY")
        warmup_snap = room_daemon.step()
        self.assertEqual(warmup_snap["status"], "STANDBY")
        self.assertEqual(warmup_snap["reason"], "WIFI_MOTION_WARMUP")
        self.assertEqual(warmup_snap["occupancy_zone"], rrm.ZONE_STANDBY)
        self.assertIsNone(warmup_snap["confidence"])

        # Next 2 frames yield only 2 post-warmup STILL samples -> still insufficient for min_samples=3
        for _ in range(2):
            motion_daemon.step()
        partial_cal = room_daemon.run_calibration(calibration_window_s=60.0, min_samples=3)
        self.assertEqual(partial_cal["status"], "STANDBY")
        self.assertEqual(partial_cal["reason"], "INSUFFICIENT_CALIBRATION_SAMPLES")

        # 5th frame provides the 3rd post-warmup STILL sample -> calibrates cleanly
        motion_daemon.step()
        cal = room_daemon.run_calibration(calibration_window_s=60.0, min_samples=3)
        self.assertEqual(cal["status"], "CALIBRATED")
        self.assertEqual(cal["bssid_count"], 2)
        self.assertEqual(cal["links"]["aa:00:00:00:00:01"]["sample_count"], 3)
        self.assertEqual(cal["links"]["aa:00:00:00:00:01"]["channel_width"], "80 MHz")

        # Step 3 perturbed frames -> infer localized sector occupancy
        for _ in range(3):
            motion_daemon.step()

        snap = room_daemon.step()
        self.assertEqual(snap["status"], "LIVE")
        self.assertTrue(snap["calibrated"])
        self.assertEqual(snap["occupancy_zone"], rrm.ZONE_LOCALIZED_SECTOR)
        self.assertEqual(snap["active_sectors"], ["SECTOR_A"])
        self.assertGreater(snap["confidence"], 0.3)
        self.assertTrue(os.path.isfile(room_state))
        self.assertTrue(os.path.isfile(room_events))

    def test_transitions_only_steady_room_90s_calibration_correlation_and_once_cli(self) -> None:
        motion_state = os.path.join(self.tmpdir, "wifi_motion_state.json")
        motion_events = os.path.join(self.tmpdir, "wifi_motion_events.jsonl")
        baseline_file = os.path.join(self.tmpdir, "room_baseline.json")
        room_state = os.path.join(self.tmpdir, "room_map_state.json")
        room_events = os.path.join(self.tmpdir, "room_map_events.jsonl")
        lock_file = os.path.join(self.tmpdir, "rf_room_map.lock")

        base_wall = 1_750_002_000.0
        clock = {"mono": 100.0, "wall": base_wall}
        scan_count = {"n": 0}
        # Small steady correlated fluctuations (< motion thresholds) across 2 BSSIDs
        deltas = [-0.2, 0.1, 0.3, -0.1, 0.2, -0.3]

        class _SteadyTwoBssidSampler:
            def __init__(self) -> None:
                self._last_scan_mono = None
                self._cached = None

            def sample(self):
                now_m = clock["mono"]
                fresh = self._last_scan_mono is None or (now_m - self._last_scan_mono) >= 5.0
                if fresh:
                    self._last_scan_mono = now_m
                    d = deltas[scan_count["n"] % len(deltas)]
                    scan_count["n"] += 1
                    self._cached = [
                        {"bssid": "aa:00:00:00:00:01", "freq": 5180, "rssi_dbm": -52.0 + d},
                        {"bssid": "aa:00:00:00:00:02", "freq": 2437, "rssi_dbm": -58.0 + d * 0.9},
                    ]
                return {
                    "source": "scan_results",
                    "sensing_mode": "unassociated_scan",
                    "scan_fresh": fresh,
                    "ambient_bssids": list(self._cached),
                }, None

            def close(self):
                pass

        motion_daemon = wml.WifiMotionLabDaemon(
            sampler=_SteadyTwoBssidSampler(),  # type: ignore[arg-type]
            detector=wml.MotionDetector(wml.DetectorConfig(window_s=30.0, ambient_warmup_samples=3)),
            state_path=motion_state,
            events_writer=runtime.RotatingJsonlWriter(motion_events, max_total_bytes=65536),
            poll_hz=2.0,
            log_samples=False,
            state_heartbeat_s=3.0,
            monotonic_fn=lambda: clock["mono"],
            wall_time_fn=lambda: clock["wall"],
            sleep_fn=lambda _s: None,
        )

        # Drive steady room at 2 Hz for 90s under --transitions-only (log_samples=False)
        for step_i in range(181):
            clock["mono"] = 100.0 + step_i * 0.5
            clock["wall"] = base_wall + step_i * 0.5
            motion_daemon.step()

        # Verify wifi_motion_events.jsonl has zero per-sample writes
        events = wml.read_motion_events(motion_events, limit=200)
        self.assertTrue(all(ev.get("event") == "state_transition" for ev in events))

        # Verify recent_observations in wifi_motion_state.json has >= 3 distinct timestamps in trailing 30s
        persisted_state = wml.read_motion_state(motion_state)
        recent = persisted_state.get("recent_observations", [])
        self.assertGreaterEqual(len(recent), 3)
        distinct_ts = {item["ts_epoch"] for item in recent}
        self.assertEqual(len(distinct_ts), len(recent))
        for ts_val in distinct_ts:
            self.assertGreaterEqual(ts_val, clock["wall"] - 30.0 - 1e-6)

        # Verify read_wifi_motion_observations + calibrate_room_baseline + compute_link_correlation_matrix
        obs, reason = rrm.read_wifi_motion_observations(
            events_path=motion_events,
            state_path=motion_state,
            window_s=30.0,
            now=clock["wall"],
        )
        self.assertEqual(reason, "OK")
        self.assertGreaterEqual(len(obs), 3)

        direct_cal = rrm.calibrate_room_baseline(obs, min_samples=3, window_s=30.0, now=clock["wall"])
        self.assertEqual(direct_cal["status"], "CALIBRATED")
        self.assertEqual(direct_cal["reason"], "OK")
        self.assertEqual(direct_cal["bssid_count"], 2)

        room_daemon = rrm.RfRoomMapDaemon(
            motion_events_path=motion_events,
            motion_state_path=motion_state,
            phy_db_path=os.path.join(self.tmpdir, "no_phy.db"),
            phy_jsonl_path=os.path.join(self.tmpdir, "no_phy.jsonl"),
            lte_dir=os.path.join(self.tmpdir, "no_lte"),
            lte_state_path=os.path.join(self.tmpdir, "no_lte.json"),
            rtl_dir=os.path.join(self.tmpdir, "no_rtl"),
            sensor_state_path=os.path.join(self.tmpdir, "no_sensor.json"),
            sensor_jsonl_path=os.path.join(self.tmpdir, "no_sensor.jsonl"),
            baseline_path=baseline_file,
            state_path=room_state,
            events_writer=runtime.RotatingJsonlWriter(room_events, max_total_bytes=65536),
            wall_time_fn=lambda: clock["wall"],
            sleep_fn=lambda _s: None,
        )
        cal = room_daemon.run_calibration(calibration_window_s=30.0, min_samples=3)
        self.assertEqual(cal["status"], "CALIBRATED")
        self.assertEqual(cal["reason"], "OK")
        self.assertEqual(cal["bssid_count"], 2)

        corr = rrm.compute_link_correlation_matrix(obs, baseline=cal)
        self.assertEqual(len(corr["pairs"]), 1)
        pair = corr["pairs"][0]
        self.assertGreaterEqual(pair["overlap"], 3)
        self.assertGreater(pair["corr"], 0.9)

        # Verify rf_room_map.py --once succeeds on first read against steady-room state file
        # Use wall-clock aligned timestamps for CLI (which uses time.time())
        live_now = wml.time.time()
        shift = live_now - clock["wall"]
        cli_state = dict(persisted_state)
        cli_state["ts_epoch"] = round(persisted_state["ts_epoch"] + shift, 3)
        cli_state["recent_observations"] = [
            dict(item, ts_epoch=round(item["ts_epoch"] + shift, 3))
            for item in persisted_state["recent_observations"]
        ]
        cli_state_path = os.path.join(self.tmpdir, "cli_motion_state.json")
        runtime.write_json_atomic(cli_state_path, cli_state)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rrm.main(
                [
                    "--once",
                    "--json",
                    "--motion-events",
                    os.path.join(self.tmpdir, "missing_events.jsonl"),
                    "--motion-state",
                    cli_state_path,
                    "--phy-db",
                    os.path.join(self.tmpdir, "no_phy.db"),
                    "--phy-jsonl",
                    os.path.join(self.tmpdir, "no_phy.jsonl"),
                    "--lte-dir",
                    os.path.join(self.tmpdir, "no_lte"),
                    "--rtl-dir",
                    os.path.join(self.tmpdir, "no_rtl"),
                    "--sensor-state",
                    os.path.join(self.tmpdir, "no_sensor.json"),
                    "--sensor-jsonl",
                    os.path.join(self.tmpdir, "no_sensor.jsonl"),
                    "--baseline-file",
                    baseline_file,
                    "--state-file",
                    room_state,
                    "--events-file",
                    room_events,
                    "--lockfile",
                    lock_file,
                ]
            )
        self.assertEqual(rc, 0)
        cli_snap = json.loads(buf.getvalue())
        self.assertEqual(cli_snap["status"], "LIVE")
        self.assertEqual(cli_snap["bssid_count"], 2)
        self.assertGreaterEqual(cli_snap["correlation_matrix"]["pairs"][0]["overlap"], 3)
        self.assertGreater(cli_snap["correlation_matrix"]["pairs"][0]["corr"], 0.9)

    def test_rate_limited_sample_log_interval_populates_jsonl_for_calibration_and_correlation(self) -> None:
        motion_state = os.path.join(self.tmpdir, "motion_state_sli.json")
        motion_events = os.path.join(self.tmpdir, "motion_events_sli.jsonl")
        baseline_file = os.path.join(self.tmpdir, "baseline_sli.json")
        room_state = os.path.join(self.tmpdir, "room_state_sli.json")
        room_events = os.path.join(self.tmpdir, "room_events_sli.jsonl")

        base_wall = 1_750_010_000.0
        clock = {"mono": 100.0, "wall": base_wall}

        class _SteadyTwoBssidSampler:
            def __init__(self) -> None:
                self._n = 0

            def sample(self):
                self._n += 1
                delta = 0.25 if (self._n % 2 == 0) else -0.25
                return {
                    "sensing_mode": "unassociated_scan",
                    "source": "wpa_scan_results",
                    "scan_fresh": True,
                    "ambient_bssids": [
                        {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -52.0 + delta},
                        {"bssid": "aa:00:00:00:00:02", "freq_mhz": 5200, "rssi_dbm": -61.0 + delta},
                    ],
                }, None

            def close(self) -> None:
                pass

        motion_daemon = wml.WifiMotionLabDaemon(
            sampler=_SteadyTwoBssidSampler(),  # type: ignore[arg-type]
            detector=wml.MotionDetector(wml.DetectorConfig(window_s=30.0, ambient_warmup_samples=3)),
            state_path=motion_state,
            events_writer=runtime.RotatingJsonlWriter(motion_events, max_total_bytes=wml.DEFAULT_MAX_EVENTS_BYTES),
            poll_hz=2.0,
            log_samples=True,
            sample_log_interval_s=5.0,
            state_heartbeat_s=3.0,
            monotonic_fn=lambda: clock["mono"],
            wall_time_fn=lambda: clock["wall"],
            sleep_fn=lambda _s: None,
        )

        # Drive steady 2-BSSID room at 2 Hz for 90s with sample_log_interval_s=5.0
        for step_i in range(181):
            clock["mono"] = 100.0 + step_i * 0.5
            clock["wall"] = base_wall + step_i * 0.5
            motion_daemon.step()

        events = wml.read_motion_events(motion_events, limit=500)
        sample_events = [ev for ev in events if ev.get("event") == "sample"]
        self.assertGreaterEqual(len(sample_events), 15)
        self.assertLessEqual(len(sample_events), 18)
        for prev_ev, cur_ev in zip(sample_events, sample_events[1:]):
            self.assertAlmostEqual(cur_ev["ts_epoch"] - prev_ev["ts_epoch"], 5.0, places=3)

        # Reading wifi_motion_events.jsonl alone yields 6 observations in trailing 30.0s window
        jsonl_obs, jsonl_reason = rrm.read_wifi_motion_observations(
            events_path=motion_events,
            state_path=None,
            window_s=30.0,
            now=clock["wall"],
        )
        self.assertEqual(jsonl_reason, "OK")
        self.assertEqual(len(jsonl_obs), 6)

        # Unmodified RfRoomMapDaemon.run_calibration succeeds using wifi_motion_events.jsonl alone
        room_daemon = rrm.RfRoomMapDaemon(
            motion_events_path=motion_events,
            motion_state_path=os.path.join(self.tmpdir, "no_motion_state.json"),
            phy_db_path=os.path.join(self.tmpdir, "no_phy.db"),
            phy_jsonl_path=os.path.join(self.tmpdir, "no_phy.jsonl"),
            lte_dir=os.path.join(self.tmpdir, "no_lte"),
            lte_state_path=os.path.join(self.tmpdir, "no_lte.json"),
            rtl_dir=os.path.join(self.tmpdir, "no_rtl"),
            sensor_state_path=os.path.join(self.tmpdir, "no_sensor.json"),
            sensor_jsonl_path=os.path.join(self.tmpdir, "no_sensor.jsonl"),
            baseline_path=baseline_file,
            state_path=room_state,
            events_writer=runtime.RotatingJsonlWriter(room_events, max_total_bytes=65536),
            wall_time_fn=lambda: clock["wall"],
            sleep_fn=lambda _s: None,
        )
        cal = room_daemon.run_calibration(calibration_window_s=30.0, min_samples=3)
        self.assertEqual(cal["status"], "CALIBRATED")
        self.assertEqual(cal["reason"], "OK")
        self.assertEqual(cal["bssid_count"], 2)

        corr = rrm.compute_link_correlation_matrix(jsonl_obs, baseline=cal)
        self.assertEqual(len(corr["pairs"]), 1)
        pair = corr["pairs"][0]
        self.assertGreaterEqual(pair["overlap"], 3)
        self.assertEqual(pair["overlap"], 6)

    def test_read_wifi_motion_observations_backward_compat_dedup_and_stale(self) -> None:
        now = 1_750_003_000.0
        legacy_state = os.path.join(self.tmpdir, "legacy_state.json")
        events_path = os.path.join(self.tmpdir, "events.jsonl")

        # 1. Legacy state file omitting recent_observations still works
        runtime.write_json_atomic(
            legacy_state,
            {
                "ts_epoch": now - 2.0,
                "state": "STILL",
                "sensing_mode": "associated",
                "bssid": "aa:00:00:00:00:01",
                "rssi_dbm": -55.0,
                "frequency_mhz": 5180,
            },
        )
        obs, reason = rrm.read_wifi_motion_observations(
            events_path=None,
            state_path=legacy_state,
            window_s=30.0,
            now=now,
        )
        self.assertEqual(reason, "OK")
        self.assertEqual(len(obs), 1)
        self.assertEqual(obs[0]["bssid_vectors"][0]["bssid"], "aa:00:00:00:00:01")

        # 2. Stale state file returns WIFI_MOTION_STALE
        obs_stale, reason_stale = rrm.read_wifi_motion_observations(
            events_path=None,
            state_path=legacy_state,
            window_s=30.0,
            now=now + 120.0,
        )
        self.assertEqual(obs_stale, [])
        self.assertEqual(reason_stale, "WIFI_MOTION_STALE")

        # 3. Deduplicates overlapping timestamps across events.jsonl, recent_observations, and top-level state
        with open(events_path, "w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts_epoch": now - 10.0,
                        "state": "STILL",
                        "sensing_mode": "unassociated_scan",
                        "bssid_vectors": [
                            {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -52.0},
                        ],
                    }
                )
                + "\n"
            )
        merged_state = os.path.join(self.tmpdir, "merged_state.json")
        runtime.write_json_atomic(
            merged_state,
            {
                "ts_epoch": now - 2.0,
                "state": "STILL",
                "sensing_mode": "unassociated_scan",
                "bssid_vectors": [
                    {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -52.5},
                    {"bssid": "aa:00:00:00:00:02", "freq_mhz": 2437, "rssi_dbm": -58.5},
                ],
                "recent_observations": [
                    {
                        "ts_epoch": now - 10.0,
                        "state": "STILL",
                        "sensing_mode": "unassociated_scan",
                        "bssid_vectors": [
                            {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -52.0},
                            {"bssid": "aa:00:00:00:00:02", "freq_mhz": 2437, "rssi_dbm": -58.0},
                        ],
                    },
                    {
                        "ts_epoch": now - 6.0,
                        "state": "STILL",
                        "sensing_mode": "unassociated_scan",
                        "bssid_vectors": [
                            {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -52.2},
                            {"bssid": "aa:00:00:00:00:02", "freq_mhz": 2437, "rssi_dbm": -58.2},
                        ],
                    },
                    {
                        "ts_epoch": now - 2.0,
                        "state": "STILL",
                        "sensing_mode": "unassociated_scan",
                        "bssid_vectors": [
                            {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -52.5},
                            {"bssid": "aa:00:00:00:00:02", "freq_mhz": 2437, "rssi_dbm": -58.5},
                        ],
                    },
                ],
            },
        )
        merged_obs, merged_reason = rrm.read_wifi_motion_observations(
            events_path=events_path,
            state_path=merged_state,
            window_s=30.0,
            now=now,
        )
        self.assertEqual(merged_reason, "OK")
        self.assertEqual(len(merged_obs), 3)
        self.assertEqual([o["ts"] for o in merged_obs], [now - 10.0, now - 6.0, now - 2.0])
        # Richer 2-BSSID record won at duplicate timestamp now - 10.0
        self.assertEqual(len(merged_obs[0]["bssid_vectors"]), 2)

    def test_sensor_orientation_time_window_5hz_30s_and_60s_detects_mid_window_tilt(self) -> None:
        now = 1_750_002_000.0
        base_orient = {"pitch_deg": 0.0, "roll_deg": 0.0, "heading_deg": 90.0, "gravity_mps2": 9.81}

        cal_obs = [
            _make_obs(
                now - 25.0 + i * 5.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0},
                ],
            )
            for i in range(5)
        ]
        valid_baseline = rrm.calibrate_room_baseline(cal_obs, now=now - 100.0)
        self.assertEqual(valid_baseline["status"], "CALIBRATED")

        perturbed_obs = [
            _make_obs(
                now - 6.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -58.0 - i * 2.0, "short_var": 6.0, "z_score": -3.5},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0, "short_var": 0.1, "z_score": 0.0},
                ],
            )
            for i in range(4)
        ]

        # Test both 30s calibration window and 60s inference window at 5 Hz (0.2s interval)
        for window_s, tilt_start, tilt_end in ((30.0, 5.0, 15.0), (60.0, 10.0, 20.0)):
            tag = f"{int(window_s)}s"
            sensor_state = os.path.join(self.tmpdir, f"sensor_state_{tag}.json")
            sensor_jsonl = os.path.join(self.tmpdir, f"sensor_fusion_{tag}.jsonl")
            t0 = now - window_s
            total_samples = int(window_s * 5) + 1
            with open(sensor_jsonl, "w", encoding="utf-8") as fh:
                for idx in range(total_samples):
                    offset = idx * 0.2
                    ts = t0 + offset
                    pitch = 45.0 if tilt_start <= offset <= tilt_end else 0.0
                    fh.write(
                        json.dumps(
                            {
                                "ts": round(ts, 3),
                                "pitch_deg": pitch,
                                "roll_deg": 0.0,
                                "heading_deg": 90.0,
                                "gravity_mps2": 9.81,
                            }
                        )
                        + "\n"
                    )
            runtime.write_json_atomic(
                sensor_state,
                {
                    "ts": now,
                    "orientation": {"pitch_deg": 0.0, "roll_deg": 0.0, "heading_deg": 90.0, "gravity_mps2": 9.81},
                },
            )

            imu = rrm.read_sensor_orientation_adapter(
                state_file=sensor_state,
                jsonl_file=sensor_jsonl,
                baseline_orientation=base_orient,
                now=now,
                max_age_s=window_s,
            )
            self.assertEqual(imu["status"], "LIVE", tag)
            self.assertFalse(imu["stationary"], tag)
            self.assertEqual(imu["reason"], "DEVICE_ORIENTATION_SHIFTED", tag)
            self.assertGreaterEqual(imu["tilt_delta_deg"], 45.0, tag)
            self.assertEqual(imu["confidence_boost"], -0.25, tag)

            cal = rrm.calibrate_room_baseline(
                cal_obs,
                sensor_adapter=imu,
                min_samples=3,
                window_s=window_s,
                now=now,
            )
            self.assertEqual(cal["status"], "STANDBY", tag)
            self.assertEqual(cal["reason"], "DEVICE_ORIENTATION_SHIFTED", tag)

            snap = rrm.infer_room_occupancy(
                perturbed_obs,
                baseline=valid_baseline,
                sensor_adapter=imu,
                now=now,
            )
            self.assertEqual(snap["status"], "STANDBY", tag)
            self.assertEqual(snap["occupancy_zone"], rrm.ZONE_STANDBY, tag)
            self.assertEqual(snap["reason"], "DEVICE_ORIENTATION_SHIFTED", tag)
            self.assertIsNone(snap["confidence"], tag)

    def test_max_angular_drift_wraparound_and_50hz_speed(self) -> None:
        # Exact wraparound cases
        self.assertAlmostEqual(rrm._max_angular_drift_deg([-179.0, 179.0]), 2.0, places=9)
        self.assertAlmostEqual(rrm._max_angular_drift_deg([179.0, -179.0, 180.0, -180.0]), 2.0, places=9)
        self.assertAlmostEqual(rrm._max_angular_drift_deg([0.0, 180.0]), 180.0, places=9)
        self.assertAlmostEqual(rrm._max_angular_drift_deg([0.0, 120.0, 240.0]), 120.0, places=9)
        self.assertAlmostEqual(rrm._max_angular_drift_deg([10.0, 195.0, 350.0]), 175.0, places=9)
        self.assertAlmostEqual(rrm._max_angular_drift_deg([42.0, 42.0, 42.0]), 0.0, places=9)
        self.assertAlmostEqual(rrm._max_angular_drift_deg([42.0]), 0.0, places=9)
        self.assertAlmostEqual(rrm._max_angular_drift_deg([]), 0.0, places=9)

        # Randomized equivalence against O(n^2) pairwise reference
        rng = random.Random(1337)
        for size in (2, 3, 5, 25, 80):
            for _ in range(10):
                samples = [rng.uniform(-540.0, 540.0) for _ in range(size)]
                expected = max(
                    rrm._angular_diff_deg(samples[i], samples[j])
                    for i in range(size)
                    for j in range(i + 1, size)
                )
                actual = rrm._max_angular_drift_deg(samples)
                self.assertAlmostEqual(actual, expected, places=9)

        # 50 Hz 60-second window (3,000 samples) drift speed & adapter end-to-end
        samples_50hz = [179.5 if i % 2 == 0 else -179.5 for i in range(3000)]
        samples_50hz[250] = -140.0  # 40.5 deg excursion across wraparound
        t_start = time.perf_counter()
        drift = rrm._max_angular_drift_deg(samples_50hz)
        elapsed_s = time.perf_counter() - t_start
        self.assertAlmostEqual(drift, 40.5, places=6)
        self.assertLess(elapsed_s, 0.5)

        now = 1_750_003_000.0
        sensor_jsonl = os.path.join(self.tmpdir, "sensor_fusion_50hz.jsonl")
        with open(sensor_jsonl, "w", encoding="utf-8") as fh:
            for idx in range(3000):
                ts = now - 60.0 + idx * 0.02
                roll = -140.0 if 200 <= idx <= 250 else (179.0 if idx % 2 == 0 else -179.0)
                fh.write(
                    json.dumps(
                        {"ts": round(ts, 4), "pitch_deg": 0.0, "roll_deg": roll, "heading_deg": 90.0}
                    )
                    + "\n"
                )
        t_adapter_start = time.perf_counter()
        imu_50hz = rrm.read_sensor_orientation_adapter(
            state_file=None,
            jsonl_file=sensor_jsonl,
            now=now,
            max_age_s=60.0,
        )
        adapter_elapsed_s = time.perf_counter() - t_adapter_start
        self.assertEqual(imu_50hz["status"], "LIVE")
        self.assertFalse(imu_50hz["stationary"])
        self.assertEqual(imu_50hz["reason"], "DEVICE_ORIENTATION_SHIFTED")
        self.assertAlmostEqual(imu_50hz["tilt_delta_deg"], 41.0, places=2)
        self.assertLess(adapter_elapsed_s, 1.0)

    def test_sensor_orientation_malformed_lines_safety_cap_and_rotation(self) -> None:
        now = 1_750_004_000.0

        # 1. Malformed/truncated JSON lines are skipped without aborting backward chunk scan
        corrupt_jsonl = os.path.join(self.tmpdir, "corrupt_sensor_fusion.jsonl")
        with open(corrupt_jsonl, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": now - 90.0, "pitch_deg": 80.0, "roll_deg": 0.0}) + "\n")
            fh.write("{truncated_before_tilt\n")
            fh.write(json.dumps({"ts": now - 25.0, "pitch_deg": 45.0, "roll_deg": 0.0}) + "\n")
            fh.write("not valid json at all\n")
            fh.write('["json_list_not_dict"]\n')
            fh.write(json.dumps({"pitch_deg": 99.0, "roll_deg": 0.0}) + "\n")  # missing ts
            for idx in range(60):
                ts = now - 12.0 + idx * 0.2
                fh.write(json.dumps({"ts": round(ts, 3), "pitch_deg": 0.0, "roll_deg": 0.0}) + "\n")
            fh.write('{"ts": ' + str(now) + ', "pitch_deg": ')  # truncated EOF line

        imu_corrupt = rrm.read_sensor_orientation_adapter(
            state_file=None,
            jsonl_file=corrupt_jsonl,
            now=now,
            max_age_s=30.0,
        )
        self.assertEqual(imu_corrupt["status"], "LIVE")
        self.assertFalse(imu_corrupt["stationary"])
        self.assertEqual(imu_corrupt["reason"], "DEVICE_ORIENTATION_SHIFTED")
        self.assertAlmostEqual(imu_corrupt["tilt_delta_deg"], 45.0, places=2)

        # 2. Safety cap bounds reading on oversized/corrupt files
        recs_capped = rrm._read_jsonl_window(
            corrupt_jsonl,
            cutoff=now - 30.0,
            chunk_size=256,
            max_records=5,
        )
        self.assertEqual(len(recs_capped), 5)

        recs_byte_capped = rrm._read_jsonl_window(
            corrupt_jsonl,
            cutoff=now - 30.0,
            chunk_size=256,
            max_bytes=512,
        )
        self.assertLess(len(recs_byte_capped), 60)

        # 3. Mid-window RotatingJsonlWriter rotation preserves tilt in sensor_fusion.jsonl.1
        rot_jsonl = os.path.join(self.tmpdir, "rot_sensor_fusion.jsonl")
        writer = runtime.RotatingJsonlWriter(rot_jsonl, max_file_bytes=4096, backup_count=2)
        # Write 20s of samples (5 Hz -> 100 samples), tilting at idx=20..30, then flat to now
        for idx in range(100):
            ts = now - 20.0 + idx * 0.2
            pitch = 45.0 if 20 <= idx <= 30 else 0.0
            writer.append({"ts": round(ts, 3), "pitch_deg": pitch, "roll_deg": 0.0, "heading_deg": 90.0})
        # Ensure rotation actually occurred and active file only has recent flat samples
        self.assertTrue(os.path.isfile(rot_jsonl))
        self.assertTrue(os.path.isfile(f"{rot_jsonl}.1"))

        # Verify active file alone does not contain the tilt (it's in .1)
        active_only = rrm._read_jsonl_window(
            rot_jsonl,
            cutoff=now - 30.0,
            include_rotated_backup=False,
        )
        self.assertTrue(active_only)
        self.assertEqual(max(r["pitch_deg"] for r in active_only), 0.0)

        # Full adapter must inspect .1 and detect the 45-degree tilt
        imu_rot = rrm.read_sensor_orientation_adapter(
            state_file=None,
            jsonl_file=rot_jsonl,
            now=now,
            max_age_s=30.0,
        )
        self.assertEqual(imu_rot["status"], "LIVE")
        self.assertFalse(imu_rot["stationary"])
        self.assertEqual(imu_rot["reason"], "DEVICE_ORIENTATION_SHIFTED")
        self.assertGreaterEqual(imu_rot["tilt_delta_deg"], 45.0)

    def test_startup_warmup_frames_rejected_across_ingestion_calibration_and_inference(self) -> None:
        now = 1_750_005_000.0
        # Predicate checks: rejects STANDBY, WARMUP, AP_ROAM_WARMUP, warmup_complete=False;
        # allows minimal records omitting those fields and live STILL/MOTION frames.
        self.assertTrue(rrm.is_live_wifi_motion_observation({"ts": now, "bssid_vectors": []}))
        self.assertTrue(
            rrm.is_live_wifi_motion_observation(
                {"ts": now, "state": "STILL", "reason": "BELOW_THRESHOLD", "warmup_complete": True}
            )
        )
        self.assertFalse(rrm.is_live_wifi_motion_observation({"state": "STANDBY"}))
        self.assertFalse(rrm.is_live_wifi_motion_observation({"reason": "WARMUP"}))
        self.assertFalse(rrm.is_live_wifi_motion_observation({"reason": "AP_ROAM_WARMUP"}))
        self.assertFalse(rrm.is_live_wifi_motion_observation({"state": "STILL", "warmup_complete": False}))

        # Generate 3 real unassociated startup WARMUP frames from MotionDetector
        det = wml.MotionDetector(wml.DetectorConfig(ambient_warmup_samples=4))
        warmup_obs: list[dict] = []
        for i in range(3):
            res = det.update(
                100.0 + i * 2.0,
                {
                    "source": "scan_results",
                    "sensing_mode": "unassociated_scan",
                    "scan_fresh": True,
                    "ambient_bssids": [
                        {"bssid": "aa:00:00:00:00:01", "freq": 5180, "rssi_dbm": -52.0 - i * 3.0},
                        {"bssid": "aa:00:00:00:00:02", "freq": 2437, "rssi_dbm": -58.0},
                    ],
                },
            )
            self.assertEqual(res["state"], "STANDBY")
            self.assertEqual(res["reason"], "WARMUP")
            self.assertIs(res["warmup_complete"], False)
            self.assertTrue(res["bssid_vectors"])
            res["ts"] = now - 6.0 + i * 2.0
            res["ts_epoch"] = res["ts"]
            warmup_obs.append(res)

        # Direct downstream helpers must refuse to calibrate or go LIVE on WARMUP frames
        cal = rrm.calibrate_room_baseline(warmup_obs, min_samples=3, now=now)
        self.assertEqual(cal["status"], "STANDBY")
        self.assertEqual(cal["reason"], "WIFI_MOTION_WARMUP")
        self.assertEqual(cal["bssid_count"], 0)
        self.assertEqual(cal["links"], {})

        self.assertEqual(rrm.compute_perturbation_vectors(warmup_obs), [])
        corr = rrm.compute_link_correlation_matrix(warmup_obs)
        self.assertEqual(corr["bssids"], [])

        snap = rrm.infer_room_occupancy(warmup_obs, now=now)
        self.assertEqual(snap["status"], "STANDBY")
        self.assertEqual(snap["reason"], "WIFI_MOTION_WARMUP")
        self.assertEqual(snap["occupancy_zone"], rrm.ZONE_STANDBY)
        self.assertIsNone(snap["confidence"])
        self.assertEqual(snap["bssid_count"], 0)
        self.assertEqual(snap["perturbation_vectors"], [])

        # JSONL events omitting warmup_complete (as written by WifiMotionLabDaemon) must still be rejected
        events_file = os.path.join(self.tmpdir, "warmup_events.jsonl")
        state_file = os.path.join(self.tmpdir, "warmup_state.json")
        with open(events_file, "w", encoding="utf-8") as fh:
            for rec in warmup_obs:
                ev = {k: v for k, v in rec.items() if k != "warmup_complete"}
                fh.write(json.dumps(ev) + "\n")
        runtime.write_json_atomic(state_file, warmup_obs[-1])

        obs_both, reason_both = rrm.read_wifi_motion_observations(
            events_path=events_file,
            state_path=state_file,
            window_s=30.0,
            now=now,
        )
        self.assertEqual(obs_both, [])
        self.assertEqual(reason_both, "WIFI_MOTION_WARMUP")

        obs_events_only, reason_events_only = rrm.read_wifi_motion_observations(
            events_path=events_file,
            state_path=None,
            window_s=30.0,
            now=now,
        )
        self.assertEqual(obs_events_only, [])
        self.assertEqual(reason_events_only, "WIFI_MOTION_WARMUP")

    def test_post_roam_ap_roam_warmup_gates_ingestion_and_inference_to_standby(self) -> None:
        motion_state = os.path.join(self.tmpdir, "roam_motion_state.json")
        motion_events = os.path.join(self.tmpdir, "roam_motion_events.jsonl")
        baseline_file = os.path.join(self.tmpdir, "roam_room_baseline.json")
        room_state = os.path.join(self.tmpdir, "roam_room_state.json")
        room_events = os.path.join(self.tmpdir, "roam_room_events.jsonl")

        now_box = [1_750_006_000.0]
        mono_box = [200.0]

        # Sequence: 5 frames on AP1 (2 startup WARMUP + 3 STILL), then roam to AP2 (2 AP_ROAM_WARMUP + 1 STILL)
        readings = [
            {"source": "signal_poll", "sensing_mode": "associated", "bssid": "11:22:33:44:55:01", "frequency_mhz": 5180, "rssi_dbm": -52.0, "roam_guard_active": True},
            {"source": "signal_poll", "sensing_mode": "associated", "bssid": "11:22:33:44:55:01", "frequency_mhz": 5180, "rssi_dbm": -52.1, "roam_guard_active": True},
            {"source": "signal_poll", "sensing_mode": "associated", "bssid": "11:22:33:44:55:01", "frequency_mhz": 5180, "rssi_dbm": -51.9, "roam_guard_active": True},
            {"source": "signal_poll", "sensing_mode": "associated", "bssid": "11:22:33:44:55:01", "frequency_mhz": 5180, "rssi_dbm": -52.0, "roam_guard_active": True},
            {"source": "signal_poll", "sensing_mode": "associated", "bssid": "11:22:33:44:55:01", "frequency_mhz": 5180, "rssi_dbm": -52.0, "roam_guard_active": True},
            # Roam to AP2: triggers AP_ROAM_WARMUP for 2 frames before returning to STILL on frame 3
            {"source": "signal_poll", "sensing_mode": "associated", "bssid": "11:22:33:44:55:02", "frequency_mhz": 5240, "rssi_dbm": -64.0, "roam_guard_active": True},
            {"source": "signal_poll", "sensing_mode": "associated", "bssid": "11:22:33:44:55:02", "frequency_mhz": 5240, "rssi_dbm": -63.5, "roam_guard_active": True},
            {"source": "signal_poll", "sensing_mode": "associated", "bssid": "11:22:33:44:55:02", "frequency_mhz": 5240, "rssi_dbm": -64.0, "roam_guard_active": True},
        ]
        idx_box = [0]

        class _RoamSampler:
            def sample(self):
                i = min(idx_box[0], len(readings) - 1)
                idx_box[0] += 1
                return dict(readings[i]), None

            def close(self):
                pass

        def _mono():
            mono_box[0] += 2.0
            return mono_box[0]

        def _wall():
            now_box[0] += 2.0
            return now_box[0]

        motion_daemon = wml.WifiMotionLabDaemon(
            sampler=_RoamSampler(),  # type: ignore[arg-type]
            detector=wml.MotionDetector(wml.DetectorConfig(warmup_samples=3)),
            state_path=motion_state,
            events_writer=runtime.RotatingJsonlWriter(motion_events, max_total_bytes=65536),
            log_samples=True,
            monotonic_fn=_mono,
            wall_time_fn=_wall,
            sleep_fn=lambda _s: None,
        )
        room_daemon = rrm.RfRoomMapDaemon(
            motion_events_path=motion_events,
            motion_state_path=motion_state,
            phy_db_path=os.path.join(self.tmpdir, "no_phy.db"),
            phy_jsonl_path=os.path.join(self.tmpdir, "no_phy.jsonl"),
            lte_dir=os.path.join(self.tmpdir, "no_lte"),
            lte_state_path=os.path.join(self.tmpdir, "no_lte.json"),
            rtl_dir=os.path.join(self.tmpdir, "no_rtl"),
            sensor_state_path=os.path.join(self.tmpdir, "no_sensor.json"),
            sensor_jsonl_path=os.path.join(self.tmpdir, "no_sensor.jsonl"),
            baseline_path=baseline_file,
            state_path=room_state,
            events_writer=runtime.RotatingJsonlWriter(room_events, max_total_bytes=65536),
            window_s=60.0,
            wall_time_fn=lambda: now_box[0],
            sleep_fn=lambda _s: None,
        )

        # Complete AP1 startup warmup + 3 STILL frames -> calibrated and LIVE
        for _ in range(5):
            motion_daemon.step()
        cal = room_daemon.run_calibration(calibration_window_s=60.0, min_samples=3)
        self.assertEqual(cal["status"], "CALIBRATED")
        self.assertEqual(cal["links"]["11:22:33:44:55:01"]["sample_count"], 3)
        live_snap = room_daemon.step()
        self.assertEqual(live_snap["status"], "LIVE")

        # Roam to AP2: state enters STANDBY/AP_ROAM_WARMUP while pre-roam STILL frames remain in window_s
        roam_doc_1 = motion_daemon.step()
        self.assertEqual(roam_doc_1["state"], "STANDBY")
        self.assertEqual(roam_doc_1["reason"], "AP_ROAM_WARMUP")
        self.assertIs(roam_doc_1["warmup_complete"], False)

        roam_obs, roam_reason = rrm.read_wifi_motion_observations(
            events_path=motion_events,
            state_path=motion_state,
            window_s=60.0,
            now=now_box[0],
        )
        self.assertEqual(roam_obs, [])
        self.assertEqual(roam_reason, "WIFI_MOTION_AP_ROAM_WARMUP")

        roam_snap = room_daemon.step()
        self.assertEqual(roam_snap["status"], "STANDBY")
        self.assertEqual(roam_snap["reason"], "WIFI_MOTION_AP_ROAM_WARMUP")
        self.assertEqual(roam_snap["occupancy_zone"], rrm.ZONE_STANDBY)
        self.assertIsNone(roam_snap["confidence"])

        # Direct calibration and inference calls on AP_ROAM_WARMUP records also stay STANDBY
        roam_doc_2 = motion_daemon.step()
        self.assertEqual(roam_doc_2["reason"], "AP_ROAM_WARMUP")
        direct_roam_cal = rrm.calibrate_room_baseline([roam_doc_1, roam_doc_2, roam_doc_2], min_samples=3, now=now_box[0])
        self.assertEqual(direct_roam_cal["status"], "STANDBY")
        self.assertEqual(direct_roam_cal["reason"], "WIFI_MOTION_AP_ROAM_WARMUP")

        direct_roam_snap = rrm.infer_room_occupancy(
            [_make_obs(now_box[0] - 4.0, [{"bssid": "11:22:33:44:55:01", "freq_mhz": 5180, "rssi_dbm": -52.0}]), roam_doc_2],
            baseline=cal,
            now=now_box[0],
        )
        self.assertEqual(direct_roam_snap["status"], "STANDBY")
        self.assertEqual(direct_roam_snap["reason"], "WIFI_MOTION_AP_ROAM_WARMUP")

        # 3rd post-roam frame completes warmup -> ingestion and daemon recover to LIVE
        post_roam_doc = motion_daemon.step()
        self.assertEqual(post_roam_doc["state"], "STILL")
        self.assertIs(post_roam_doc["warmup_complete"], True)
        recovered_obs, recovered_reason = rrm.read_wifi_motion_observations(
            events_path=motion_events,
            state_path=motion_state,
            window_s=60.0,
            now=now_box[0],
        )
        self.assertEqual(recovered_reason, "OK")
        self.assertTrue(all(o["reason"] not in ("WARMUP", "AP_ROAM_WARMUP") for o in recovered_obs))
        self.assertTrue(all(o["state"] != "STANDBY" for o in recovered_obs))
        recovered_snap = room_daemon.step()
        self.assertEqual(recovered_snap["status"], "LIVE")

    def test_read_wifi_motion_observations_isolates_post_roam_bssid_in_state_only_and_events_plus_state(
        self,
    ) -> None:
        motion_state = os.path.join(self.tmpdir, "roam_iso_state.json")
        motion_events = os.path.join(self.tmpdir, "roam_iso_events.jsonl")

        clock = {"mono": 300.0, "wall": 1_750_006_500.0}
        readings = [
            {
                "source": "signal_poll",
                "sensing_mode": "associated",
                "bssid": "aa:aa:aa:aa:aa:01",
                "frequency_mhz": 5180,
                "rssi_dbm": -52.0 + (0.1 if i % 2 else -0.1),
                "roam_guard_active": True,
            }
            for i in range(10)
        ] + [
            {
                "source": "signal_poll",
                "sensing_mode": "associated",
                "bssid": "bb:bb:bb:bb:bb:02",
                "frequency_mhz": 5240,
                "rssi_dbm": -64.0 + (0.1 if i % 2 else -0.1),
                "roam_guard_active": True,
            }
            for i in range(8)
        ]
        idx_box = [0]

        class _TwoApSampler:
            def sample(self):
                i = min(idx_box[0], len(readings) - 1)
                idx_box[0] += 1
                return dict(readings[i]), None

            def close(self):
                pass

        motion_daemon = wml.WifiMotionLabDaemon(
            sampler=_TwoApSampler(),  # type: ignore[arg-type]
            detector=wml.MotionDetector(wml.DetectorConfig(window_s=30.0, warmup_samples=3)),
            state_path=motion_state,
            events_writer=runtime.RotatingJsonlWriter(motion_events, max_total_bytes=65536),
            poll_hz=1.0,
            log_samples=False,
            state_heartbeat_s=1.0,
            monotonic_fn=lambda: clock["mono"],
            wall_time_fn=lambda: clock["wall"],
            sleep_fn=lambda _s: None,
        )

        for step_i in range(len(readings)):
            clock["mono"] = 300.0 + step_i
            clock["wall"] = 1_750_006_500.0 + step_i
            motion_daemon.step()

        persisted = wml.read_motion_state(motion_state)
        self.assertIsNotNone(persisted)
        recent = persisted["recent_observations"]
        self.assertEqual(len(recent), 6)
        self.assertTrue(all(item["state"] != "STANDBY" for item in recent))
        self.assertEqual(
            {v["bssid"] for item in recent for v in item["bssid_vectors"]},
            {"bb:bb:bb:bb:bb:02"},
        )

        # state_only mode: no events file, only post-roam BSSID returned
        obs_state_only, reason_state_only = rrm.read_wifi_motion_observations(
            events_path=None,
            state_path=motion_state,
            window_s=60.0,
            now=clock["wall"],
        )
        self.assertEqual(reason_state_only, "OK")
        self.assertEqual(len(obs_state_only), 6)
        self.assertTrue(all(o["state"] != "STANDBY" for o in obs_state_only))
        self.assertEqual(
            {v["bssid"] for o in obs_state_only for v in o["bssid_vectors"]},
            {"bb:bb:bb:bb:bb:02"},
        )

        # events+state mode: pre-roam state_transition records in JSONL are truncated at AP_ROAM_WARMUP
        obs_events_state, reason_events_state = rrm.read_wifi_motion_observations(
            events_path=motion_events,
            state_path=motion_state,
            window_s=60.0,
            now=clock["wall"],
        )
        self.assertEqual(reason_events_state, "OK")
        self.assertEqual(len(obs_events_state), 6)
        self.assertTrue(all(o["state"] != "STANDBY" for o in obs_events_state))
        self.assertEqual(
            {v["bssid"] for o in obs_events_state for v in o["bssid_vectors"]},
            {"bb:bb:bb:bb:bb:02"},
        )

    def test_live_roam_guard_active_frames_are_accepted(self) -> None:
        now = 1_750_007_000.0
        live_frames = [
            {
                "ts": now - 6.0 + i * 2.0,
                "ts_epoch": now - 6.0 + i * 2.0,
                "state": "STILL",
                "reason": "BELOW_THRESHOLD",
                "sensing_mode": "associated",
                "roam_guard_active": True,
                "warmup_complete": True,
                "bssid_vectors": [
                    {
                        "bssid": "aa:bb:cc:dd:ee:01",
                        "freq_mhz": 5180,
                        "rssi_dbm": -51.0 + (0.1 if i % 2 else -0.1),
                        "ewma_dbm": -51.0,
                        "short_var": 0.02,
                        "z_score": 0.1,
                    }
                ],
            }
            for i in range(4)
        ]

        for frame in live_frames:
            self.assertTrue(rrm.is_live_wifi_motion_observation(frame))

        events_file = os.path.join(self.tmpdir, "roam_guard_events.jsonl")
        state_file = os.path.join(self.tmpdir, "roam_guard_state.json")
        with open(events_file, "w", encoding="utf-8") as fh:
            for frame in live_frames:
                fh.write(json.dumps(frame) + "\n")
        runtime.write_json_atomic(state_file, live_frames[-1])

        obs, reason = rrm.read_wifi_motion_observations(
            events_path=events_file,
            state_path=state_file,
            window_s=30.0,
            now=now,
        )
        self.assertEqual(reason, "OK")
        self.assertEqual(len(obs), 4)
        self.assertEqual(obs[-1]["reason"], "BELOW_THRESHOLD")
        self.assertIs(obs[-1]["warmup_complete"], True)

        cal = rrm.calibrate_room_baseline(obs, min_samples=3, now=now)
        self.assertEqual(cal["status"], "CALIBRATED")
        self.assertEqual(cal["bssid_count"], 1)

        snap = rrm.infer_room_occupancy(obs, baseline=cal, now=now)
        self.assertEqual(snap["status"], "LIVE")
        self.assertEqual(snap["occupancy_zone"], rrm.ZONE_EMPTY)

    def test_mid_window_vectorless_standby_disconnect_isolates_post_reconnect_frames(self) -> None:
        now = 1_750_007_500.0
        events_file = os.path.join(self.tmpdir, "disconnect_events.jsonl")
        state_file = os.path.join(self.tmpdir, "disconnect_state.json")

        pre_disconnect = [
            {
                "ts_epoch": now - 20.0 + i * 2.0,
                "state": "MOTION",
                "reason": "THRESHOLD_EXCEEDED",
                "sensing_mode": "associated",
                "warmup_complete": True,
                "bssid_vectors": [
                    {"bssid": "aa:bb:cc:00:00:01", "freq_mhz": 5180, "rssi_dbm": -42.0 - i * 1.5, "short_var": 9.0, "z_score": 5.5},
                    {"bssid": "aa:bb:cc:00:00:02", "freq_mhz": 5240, "rssi_dbm": -46.0 - i * 1.0, "short_var": 6.0, "z_score": 4.2},
                ],
            }
            for i in range(4)
        ]
        disconnect_event = {
            "ts_epoch": now - 12.0,
            "event": "state_transition",
            "state": "STANDBY",
            "reason": "WIFI_DISCONNECTED",
            "rssi_dbm": None,
            "bssid_vectors": [],
        }
        post_reconnect = [
            {
                "ts_epoch": now - 6.0 + i * 2.0,
                "state": "STILL",
                "reason": "BELOW_THRESHOLD",
                "sensing_mode": "associated",
                "warmup_complete": True,
                "bssid_vectors": [
                    {"bssid": "aa:bb:cc:00:00:01", "freq_mhz": 5180, "rssi_dbm": -56.0, "ewma_dbm": -56.0, "short_var": 0.02, "z_score": 0.05},
                    {"bssid": "aa:bb:cc:00:00:02", "freq_mhz": 5240, "rssi_dbm": -60.0, "ewma_dbm": -60.0, "short_var": 0.02, "z_score": 0.05},
                ],
            }
            for i in range(3)
        ]

        with open(events_file, "w", encoding="utf-8") as fh:
            for rec in pre_disconnect + [disconnect_event] + post_reconnect:
                fh.write(json.dumps(rec) + "\n")

        state_doc = dict(post_reconnect[-1])
        state_doc["recent_observations"] = list(post_reconnect)
        runtime.write_json_atomic(state_file, state_doc)

        for label, sp in (("events_plus_state", state_file), ("events_only", None)):
            obs, reason = rrm.read_wifi_motion_observations(
                events_path=events_file,
                state_path=sp,
                window_s=30.0,
                now=now,
            )
            self.assertEqual(reason, "OK", label)
            self.assertEqual(len(obs), 3, label)
            self.assertTrue(all(o["ts"] > disconnect_event["ts_epoch"] for o in obs), label)

            cal = rrm.calibrate_room_baseline(obs, min_samples=3, now=now)
            self.assertEqual(cal["status"], "CALIBRATED", label)
            self.assertEqual(cal["links"]["aa:bb:cc:00:00:01"]["sample_count"], 3, label)
            self.assertEqual(cal["links"]["aa:bb:cc:00:00:01"]["mean_rssi_dbm"], -56.0, label)
            self.assertEqual(cal["links"]["aa:bb:cc:00:00:01"]["baseline_var"], 0.0, label)

            snap = rrm.infer_room_occupancy(obs, baseline=cal, now=now)
            self.assertEqual(snap["status"], "LIVE", label)
            self.assertEqual(snap["occupancy_zone"], rrm.ZONE_EMPTY, label)

    def test_same_timestamp_non_live_record_tie_breaks_fail_closed(self) -> None:
        now = 1_750_007_600.0
        tie_ts = now - 4.0

        # Case 1: trailing same-timestamp live + vector-less STANDBY -> fail closed to STANDBY
        trailing_events = os.path.join(self.tmpdir, "tie_trailing_events.jsonl")
        with open(trailing_events, "w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts_epoch": now - 8.0,
                        "state": "STILL",
                        "reason": "BELOW_THRESHOLD",
                        "bssid_vectors": [{"bssid": "aa:bb:cc:11:11:01", "freq_mhz": 5180, "rssi_dbm": -52.0}],
                    }
                )
                + "\n"
            )
            fh.write(
                json.dumps(
                    {
                        "ts_epoch": tie_ts,
                        "state": "STILL",
                        "reason": "BELOW_THRESHOLD",
                        "bssid_vectors": [{"bssid": "aa:bb:cc:11:11:01", "freq_mhz": 5180, "rssi_dbm": -52.0}],
                    }
                )
                + "\n"
            )
            fh.write(
                json.dumps(
                    {
                        "ts_epoch": tie_ts,
                        "event": "state_transition",
                        "state": "STANDBY",
                        "reason": "WIFI_DISCONNECTED",
                        "bssid_vectors": [],
                    }
                )
                + "\n"
            )

        obs_trail, reason_trail = rrm.read_wifi_motion_observations(
            events_path=trailing_events,
            state_path=None,
            window_s=30.0,
            now=now,
        )
        self.assertEqual(obs_trail, [])
        self.assertEqual(reason_trail, "WIFI_MOTION_STANDBY")

        # Case 2: mid-window same-timestamp live + vector-less STANDBY followed by strictly newer live frame
        mid_events = os.path.join(self.tmpdir, "tie_mid_events.jsonl")
        with open(mid_events, "w", encoding="utf-8") as fh:
            with open(trailing_events, "r", encoding="utf-8") as src:
                fh.write(src.read())
            fh.write(
                json.dumps(
                    {
                        "ts_epoch": now - 2.0,
                        "state": "STILL",
                        "reason": "BELOW_THRESHOLD",
                        "bssid_vectors": [{"bssid": "aa:bb:cc:11:11:01", "freq_mhz": 5180, "rssi_dbm": -55.0}],
                    }
                )
                + "\n"
            )

        obs_mid, reason_mid = rrm.read_wifi_motion_observations(
            events_path=mid_events,
            state_path=None,
            window_s=30.0,
            now=now,
        )
        self.assertEqual(reason_mid, "OK")
        self.assertEqual(len(obs_mid), 1)
        self.assertEqual(obs_mid[0]["ts"], now - 2.0)

    def test_direct_calibration_and_inference_enforce_post_reset_boundaries(self) -> None:
        now = 1_750_007_700.0
        ap_roam_warmup = {
            "ts": now - 8.0,
            "ts_epoch": now - 8.0,
            "state": "STANDBY",
            "reason": "AP_ROAM_WARMUP",
            "warmup_complete": False,
            "bssid_vectors": [
                {"bssid": "aa:bb:cc:22:22:01", "freq_mhz": 5180, "rssi_dbm": -58.0},
            ],
        }
        pre_reset = [
            {
                "ts": now - 18.0 + i * 2.0,
                "ts_epoch": now - 18.0 + i * 2.0,
                "state": "MOTION",
                "reason": "THRESHOLD_EXCEEDED",
                "warmup_complete": True,
                "bssid_vectors": [
                    {"bssid": "aa:bb:cc:22:22:01", "freq_mhz": 5180, "rssi_dbm": -40.0 - i * 2.0, "short_var": 8.0, "z_score": 5.0},
                    {"bssid": "aa:bb:cc:22:22:02", "freq_mhz": 5240, "rssi_dbm": -44.0 - i * 2.0, "short_var": 7.0, "z_score": 4.5},
                    {"bssid": "aa:bb:cc:22:22:99", "freq_mhz": 2437, "rssi_dbm": -48.0 - i * 1.5, "short_var": 5.0, "z_score": 3.5},
                ],
            }
            for i in range(3)
        ]
        post_reset = [
            {
                "ts": now - 6.0 + i * 2.0,
                "ts_epoch": now - 6.0 + i * 2.0,
                "state": "STILL",
                "reason": "BELOW_THRESHOLD",
                "warmup_complete": True,
                "bssid_vectors": [
                    {"bssid": "aa:bb:cc:22:22:01", "freq_mhz": 5180, "rssi_dbm": -60.0, "ewma_dbm": -60.0, "short_var": 0.02, "z_score": 0.05},
                    {"bssid": "aa:bb:cc:22:22:02", "freq_mhz": 5240, "rssi_dbm": -62.0, "ewma_dbm": -62.0, "short_var": 0.02, "z_score": 0.05},
                ],
            }
            for i in range(3)
        ]

        # 1. Trailing AP_ROAM_WARMUP in calibrate_room_baseline() must fail closed to STANDBY
        trailing_cal = rrm.calibrate_room_baseline(pre_reset + [ap_roam_warmup], min_samples=3, now=now)
        self.assertEqual(trailing_cal["status"], "STANDBY")
        self.assertEqual(trailing_cal["reason"], "WIFI_MOTION_AP_ROAM_WARMUP")
        self.assertEqual(trailing_cal["bssid_count"], 0)
        self.assertEqual(trailing_cal["links"], {})

        # Trailing AP_ROAM_WARMUP in perturbation/correlation helpers yields empty output
        self.assertEqual(rrm.compute_perturbation_vectors(pre_reset + [ap_roam_warmup]), [])
        trailing_corr = rrm.compute_link_correlation_matrix(pre_reset + [ap_roam_warmup])
        self.assertEqual(trailing_corr["bssids"], [])

        # 2. Mid-window AP_ROAM_WARMUP in calibrate_room_baseline() uses only post-reset frames
        mixed_obs = pre_reset + [ap_roam_warmup] + post_reset
        mid_cal = rrm.calibrate_room_baseline(mixed_obs, min_samples=3, now=now)
        self.assertEqual(mid_cal["status"], "CALIBRATED")
        self.assertEqual(sorted(mid_cal["links"].keys()), ["aa:bb:cc:22:22:01", "aa:bb:cc:22:22:02"])
        self.assertEqual(mid_cal["links"]["aa:bb:cc:22:22:01"]["sample_count"], 3)
        self.assertEqual(mid_cal["links"]["aa:bb:cc:22:22:01"]["mean_rssi_dbm"], -60.0)
        self.assertEqual(mid_cal["links"]["aa:bb:cc:22:22:01"]["baseline_var"], 0.0)

        # 3. Direct perturbation/correlation/inference calls ignore pre-reset frames
        vecs = rrm.compute_perturbation_vectors(mixed_obs, baseline=mid_cal)
        self.assertEqual([v["bssid"] for v in vecs], ["aa:bb:cc:22:22:01", "aa:bb:cc:22:22:02"])
        self.assertTrue(all(v["sample_count"] == 3 for v in vecs))
        self.assertTrue(all(not v["active"] for v in vecs))

        corr = rrm.compute_link_correlation_matrix(mixed_obs, baseline=mid_cal)
        self.assertEqual(corr["bssids"], ["aa:bb:cc:22:22:01", "aa:bb:cc:22:22:02"])

        snap = rrm.infer_room_occupancy(mixed_obs, baseline=mid_cal, now=now)
        self.assertEqual(snap["status"], "LIVE")
        self.assertEqual(snap["occupancy_zone"], rrm.ZONE_EMPTY)
        self.assertEqual(snap["bssid_count"], 2)


class TestBackwardWindowJsonlReaders(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="rf_room_map_win_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_read_jsonl_tail_removed(self) -> None:
        self.assertFalse(hasattr(rrm, "_read_jsonl_tail"))

    def test_wifi_motion_mid_window_rotation_stitches_backup_preserves_correlation_and_calibration(self) -> None:
        now = 1_750_010_000.0
        events_path = os.path.join(self.tmpdir, "wifi_motion_events.jsonl")
        writer = runtime.RotatingJsonlWriter(events_path, max_file_bytes=2048, backup_count=2)

        # Write pre-cutoff filler records so rotation happens mid-window
        for idx in range(15):
            writer.append(
                {
                    "ts_epoch": now - 600.0 + idx * 2.0,
                    "state": "STILL",
                    "sensing_mode": "unassociated_scan",
                    "bssid_vectors": [
                        {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -50.0},
                        {"bssid": "aa:00:00:00:00:02", "freq_mhz": 5240, "rssi_dbm": -52.0},
                    ],
                }
            )

        # Write 9 correlated in-window records across rotation boundary
        fades = [0.0, -2.0, -4.0, -6.0, -8.0, -7.0, -5.0, -3.0, -1.0]
        for idx, fade in enumerate(fades):
            writer.append(
                {
                    "ts_epoch": now - 18.0 + idx * 2.0,
                    "state": "MOTION",
                    "sensing_mode": "unassociated_scan",
                    "bssid_vectors": [
                        {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -50.0 + fade},
                        {"bssid": "aa:00:00:00:00:02", "freq_mhz": 5240, "rssi_dbm": -52.0 + fade * 0.9},
                    ],
                }
            )

        self.assertTrue(os.path.isfile(events_path))
        self.assertTrue(os.path.isfile(f"{events_path}.1"))

        # Confirm active file alone does not hold all 9 in-window samples
        active_only = rrm._read_jsonl_window(
            events_path,
            cutoff=now - 30.0,
            ts_keys=("ts_epoch", "ts"),
            include_rotated_backup=False,
        )
        self.assertLess(len(active_only), len(fades))

        obs, reason = rrm.read_wifi_motion_observations(
            events_path=events_path,
            state_path=None,
            window_s=30.0,
            now=now,
        )
        self.assertEqual(reason, "OK")
        self.assertEqual(len(obs), len(fades))

        # Pairwise correlation remains intact across the rotation boundary
        corr = rrm.compute_link_correlation_matrix(obs)
        pairs = {(p["bssid_a"], p["bssid_b"]): p for p in corr["pairs"]}
        pair = pairs[("aa:00:00:00:00:01", "aa:00:00:00:00:02")]
        self.assertEqual(pair["overlap"], len(fades))
        self.assertGreater(pair["corr"], 0.99)

        # Baseline calibration succeeds even when min_samples exceeds active-file sample count
        baseline = rrm.calibrate_room_baseline(
            obs,
            min_samples=len(fades),
            window_s=30.0,
            now=now,
        )
        self.assertEqual(baseline["status"], "CALIBRATED")
        self.assertEqual(baseline["bssid_count"], 2)

        # Momentarily empty active file (0 bytes right after rotation) still stitches .1
        empty_active = os.path.join(self.tmpdir, "empty_active_motion.jsonl")
        open(empty_active, "w", encoding="utf-8").close()
        with open(f"{empty_active}.1", "w", encoding="utf-8") as fh:
            for idx in range(4):
                fh.write(
                    json.dumps(
                        {
                            "ts_epoch": now - 8.0 + idx * 2.0,
                            "bssid_vectors": [
                                {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -50.0},
                            ],
                        }
                    )
                    + "\n"
                )
        stitched_obs, stitched_reason = rrm.read_wifi_motion_observations(
            events_path=empty_active,
            state_path=None,
            window_s=30.0,
            now=now,
        )
        self.assertEqual(stitched_reason, "OK")
        self.assertEqual(len(stitched_obs), 4)

    def test_wifi_motion_5hz_60s_no_truncation_and_explicit_max_records(self) -> None:
        now = 1_750_011_000.0
        events_path = os.path.join(self.tmpdir, "wifi_motion_5hz.jsonl")
        with open(events_path, "w", encoding="utf-8") as fh:
            # Older pre-cutoff records
            for idx in range(50):
                fh.write(
                    json.dumps(
                        {
                            "ts_epoch": round(now - 200.0 + idx * 0.2, 3),
                            "bssid_vectors": [
                                {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -50.0},
                            ],
                        }
                    )
                    + "\n"
                )
            # 300 in-window records at 5 Hz over 60 seconds
            for idx in range(300):
                ts = now - 59.8 + idx * 0.2
                fh.write(
                    json.dumps(
                        {
                            "ts_epoch": round(ts, 3),
                            "bssid_vectors": [
                                {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -50.0 - (idx % 5)},
                            ],
                        }
                    )
                    + "\n"
                )

        obs, reason = rrm.read_wifi_motion_observations(
            events_path=events_path,
            state_path=None,
            window_s=60.0,
            now=now,
        )
        self.assertEqual(reason, "OK")
        self.assertEqual(len(obs), 300)

        # Explicit positive max_records argument is honored
        capped_obs, capped_reason = rrm.read_wifi_motion_observations(
            events_path=events_path,
            state_path=None,
            window_s=60.0,
            now=now,
            max_records=50,
        )
        self.assertEqual(capped_reason, "OK")
        self.assertEqual(len(capped_obs), 50)
        self.assertAlmostEqual(capped_obs[-1]["ts"], now, places=2)

    def test_wifi_motion_stale_empty_and_no_live_vectors_status_codes(self) -> None:
        now = 1_750_012_000.0

        # 1. Missing inputs -> WIFI_MOTION_INPUT_ABSENT
        obs, reason = rrm.read_wifi_motion_observations(
            events_path=os.path.join(self.tmpdir, "missing.jsonl"),
            state_path=os.path.join(self.tmpdir, "missing.json"),
            window_s=30.0,
            now=now,
        )
        self.assertEqual((obs, reason), ([], "WIFI_MOTION_INPUT_ABSENT"))

        # 2. Empty events file -> WIFI_MOTION_EMPTY
        empty_path = os.path.join(self.tmpdir, "empty.jsonl")
        open(empty_path, "w", encoding="utf-8").close()
        obs, reason = rrm.read_wifi_motion_observations(
            events_path=empty_path,
            state_path=None,
            window_s=30.0,
            now=now,
        )
        self.assertEqual((obs, reason), ([], "WIFI_MOTION_EMPTY"))

        # 3. Non-empty events file with only pre-cutoff records -> WIFI_MOTION_STALE
        stale_path = os.path.join(self.tmpdir, "stale.jsonl")
        with open(stale_path, "w", encoding="utf-8") as fh:
            for idx in range(5):
                fh.write(
                    json.dumps(
                        {
                            "ts_epoch": now - 300.0 + idx * 2.0,
                            "bssid_vectors": [
                                {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -52.0},
                            ],
                        }
                    )
                    + "\n"
                )
        obs, reason = rrm.read_wifi_motion_observations(
            events_path=stale_path,
            state_path=None,
            window_s=30.0,
            now=now,
        )
        self.assertEqual((obs, reason), ([], "WIFI_MOTION_STALE"))

        # 4. Empty active file + stale .1 backup -> WIFI_MOTION_STALE
        rot_stale = os.path.join(self.tmpdir, "rot_stale.jsonl")
        open(rot_stale, "w", encoding="utf-8").close()
        shutil.copyfile(stale_path, f"{rot_stale}.1")
        obs, reason = rrm.read_wifi_motion_observations(
            events_path=rot_stale,
            state_path=None,
            window_s=30.0,
            now=now,
        )
        self.assertEqual((obs, reason), ([], "WIFI_MOTION_STALE"))

        # 5. Fresh standby records without live vectors -> WIFI_MOTION_STANDBY
        standby_path = os.path.join(self.tmpdir, "standby.jsonl")
        with open(standby_path, "w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts_epoch": now - 2.0,
                        "state": "STANDBY",
                        "bssid_vectors": [],
                    }
                )
                + "\n"
            )
        obs, reason = rrm.read_wifi_motion_observations(
            events_path=standby_path,
            state_path=None,
            window_s=30.0,
            now=now,
        )
        self.assertEqual((obs, reason), ([], "WIFI_MOTION_STANDBY"))

        # 6. Stale events + fresh standby state_path (no vectors) -> WIFI_MOTION_STANDBY
        standby_state = os.path.join(self.tmpdir, "standby_state.json")
        runtime.write_json_atomic(
            standby_state,
            {"ts_epoch": now - 1.0, "state": "STANDBY", "bssid_vectors": []},
        )
        obs, reason = rrm.read_wifi_motion_observations(
            events_path=stale_path,
            state_path=standby_state,
            window_s=30.0,
            now=now,
        )
        self.assertEqual((obs, reason), ([], "WIFI_MOTION_STANDBY"))

        # 7. Stale events + fresh non-standby state_path (no vectors) -> NO_LIVE_WIFI_VECTORS
        live_empty_state = os.path.join(self.tmpdir, "live_empty_state.json")
        runtime.write_json_atomic(
            live_empty_state,
            {"ts_epoch": now - 1.0, "state": "STILL", "bssid_vectors": []},
        )
        obs, reason = rrm.read_wifi_motion_observations(
            events_path=stale_path,
            state_path=live_empty_state,
            window_s=30.0,
            now=now,
        )
        self.assertEqual((obs, reason), ([], "NO_LIVE_WIFI_VECTORS"))

        # 8. Fresh non-standby events without live vectors -> NO_LIVE_WIFI_VECTORS
        live_empty_events = os.path.join(self.tmpdir, "live_empty_events.jsonl")
        with open(live_empty_events, "w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts_epoch": now - 2.0,
                        "state": "STILL",
                        "bssid_vectors": [],
                    }
                )
                + "\n"
            )
        obs, reason = rrm.read_wifi_motion_observations(
            events_path=live_empty_events,
            state_path=None,
            window_s=30.0,
            now=now,
        )
        self.assertEqual((obs, reason), ([], "NO_LIVE_WIFI_VECTORS"))

    def test_wifi_motion_empty_vector_standby_event_fails_closed_and_recovers(self) -> None:
        now = 1_750_010_500.0
        live_vec = [{"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -52.0}]

        # 1. Live MOTION event followed by newer empty-vector STANDBY event (state_path absent)
        ev_standby = os.path.join(self.tmpdir, "motion_then_standby.jsonl")
        with open(ev_standby, "w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts_epoch": now - 10.0,
                        "state": "MOTION",
                        "reason": "RSSI_EXCURSION",
                        "bssid_vectors": live_vec,
                    }
                )
                + "\n"
            )
            fh.write(
                json.dumps(
                    {
                        "ts_epoch": now - 2.0,
                        "state": "STANDBY",
                        "reason": "WPA_SCAN_FAIL",
                        "bssid_vectors": [],
                    }
                )
                + "\n"
            )
        obs, reason = rrm.read_wifi_motion_observations(
            events_path=ev_standby,
            state_path=None,
            window_s=30.0,
            now=now,
        )
        self.assertEqual((obs, reason), ([], "WIFI_MOTION_STANDBY"))

        # 2. Same sequence with a lagging live state_path at now-10s -> still fails closed
        lagging_state = os.path.join(self.tmpdir, "lagging_live_state.json")
        runtime.write_json_atomic(
            lagging_state,
            {
                "ts_epoch": now - 10.0,
                "state": "MOTION",
                "reason": "RSSI_EXCURSION",
                "bssid_vectors": live_vec,
            },
        )
        obs, reason = rrm.read_wifi_motion_observations(
            events_path=ev_standby,
            state_path=lagging_state,
            window_s=30.0,
            now=now,
        )
        self.assertEqual((obs, reason), ([], "WIFI_MOTION_STANDBY"))

        # 3. Equal-timestamp tie: live state_path vs empty-vector STANDBY event -> fail closed
        tie_ts = now - 5.0
        tie_state = os.path.join(self.tmpdir, "tie_live_state.json")
        tie_events = os.path.join(self.tmpdir, "tie_standby_events.jsonl")
        runtime.write_json_atomic(
            tie_state,
            {
                "ts_epoch": tie_ts,
                "state": "MOTION",
                "bssid_vectors": live_vec,
            },
        )
        with open(tie_events, "w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts_epoch": tie_ts,
                        "state": "STANDBY",
                        "reason": "WPA_SCAN_FAIL",
                        "bssid_vectors": [],
                    }
                )
                + "\n"
            )
        obs, reason = rrm.read_wifi_motion_observations(
            events_path=tie_events,
            state_path=tie_state,
            window_s=30.0,
            now=now,
        )
        self.assertEqual((obs, reason), ([], "WIFI_MOTION_STANDBY"))

        # 4. Equal-timestamp tie: non-live state_path (AP_ROAM_WARMUP) vs generic STANDBY event -> keeps state_obj reason
        roam_tie_state = os.path.join(self.tmpdir, "tie_roam_state.json")
        runtime.write_json_atomic(
            roam_tie_state,
            {
                "ts_epoch": tie_ts,
                "state": "STANDBY",
                "reason": "AP_ROAM_WARMUP",
                "warmup_complete": False,
                "bssid_vectors": [],
            },
        )
        obs, reason = rrm.read_wifi_motion_observations(
            events_path=tie_events,
            state_path=roam_tie_state,
            window_s=30.0,
            now=now,
        )
        self.assertEqual((obs, reason), ([], "WIFI_MOTION_AP_ROAM_WARMUP"))

        # 5. Recovery to live: older STANDBY state/event followed by newer live MOTION event -> OK
        older_standby_state = os.path.join(self.tmpdir, "older_standby_state.json")
        recovery_events = os.path.join(self.tmpdir, "recovery_events.jsonl")
        runtime.write_json_atomic(
            older_standby_state,
            {
                "ts_epoch": now - 10.0,
                "state": "STANDBY",
                "reason": "WPA_SCAN_FAIL",
                "bssid_vectors": [],
            },
        )
        with open(recovery_events, "w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts_epoch": now - 10.0,
                        "state": "STANDBY",
                        "reason": "WPA_SCAN_FAIL",
                        "bssid_vectors": [],
                    }
                )
                + "\n"
            )
            fh.write(
                json.dumps(
                    {
                        "ts_epoch": now - 2.0,
                        "state": "MOTION",
                        "bssid_vectors": live_vec,
                    }
                )
                + "\n"
            )
        obs, reason = rrm.read_wifi_motion_observations(
            events_path=recovery_events,
            state_path=older_standby_state,
            window_s=30.0,
            now=now,
        )
        self.assertEqual(reason, "OK")
        self.assertEqual(len(obs), 1)
        self.assertEqual(obs[0]["state"], "MOTION")

        # 6. Stale STANDBY state/event older than cutoff does not override fresh live event
        stale_standby_state = os.path.join(self.tmpdir, "stale_standby_state.json")
        stale_standby_events = os.path.join(self.tmpdir, "stale_standby_events.jsonl")
        runtime.write_json_atomic(
            stale_standby_state,
            {
                "ts_epoch": now - 120.0,
                "state": "STANDBY",
                "reason": "WPA_SCAN_FAIL",
                "bssid_vectors": [],
            },
        )
        with open(stale_standby_events, "w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts_epoch": now - 120.0,
                        "state": "STANDBY",
                        "reason": "WPA_SCAN_FAIL",
                        "bssid_vectors": [],
                    }
                )
                + "\n"
            )
            fh.write(
                json.dumps(
                    {
                        "ts_epoch": now - 3.0,
                        "state": "STILL",
                        "bssid_vectors": live_vec,
                    }
                )
                + "\n"
            )
        obs, reason = rrm.read_wifi_motion_observations(
            events_path=stale_standby_events,
            state_path=stale_standby_state,
            window_s=30.0,
            now=now,
        )
        self.assertEqual(reason, "OK")
        self.assertEqual(len(obs), 1)
        self.assertEqual(obs[0]["state"], "STILL")

    def test_wifi_phy_metadata_jsonl_now_none_cutoff_rotation_and_stale(self) -> None:
        now = time.time()
        phy_jsonl = os.path.join(self.tmpdir, "wifi_phy.jsonl")
        writer = runtime.RotatingJsonlWriter(phy_jsonl, max_file_bytes=1024, backup_count=2)

        # Pre-window BSS (outside max_age_s=60s relative to latest record)
        for idx in range(6):
            writer.append(
                {
                    "ts": now - 600.0 + idx * 5.0,
                    "bss": [
                        {
                            "bssid": "aa:00:00:00:00:01",
                            "ssid": "OldAP",
                            "freq": 2412,
                            "rssi": -70,
                            "width": "20 MHz",
                        }
                    ],
                }
            )
        # In-window BSS written before rotation (lands in .1)
        writer.append(
            {
                "ts": now - 20.0,
                "bss": [
                    {
                        "bssid": "aa:00:00:00:00:02",
                        "ssid": "MidWindow5G",
                        "freq": 5180,
                        "rssi": -54,
                        "width": "80 MHz",
                        "ftm_responder": True,
                    }
                ],
            }
        )
        # Pad enough recent cycles to trigger rotation into .1 while keeping latest in active
        for idx in range(5):
            writer.append(
                {
                    "ts": now - 10.0 + idx * 2.0,
                    "bss": [
                        {
                            "bssid": "aa:00:00:00:00:03",
                            "ssid": "Active5G",
                            "freq": 5240,
                            "rssi": -51,
                            "width": "160 MHz",
                        }
                    ],
                }
            )

        self.assertTrue(os.path.isfile(phy_jsonl))
        self.assertTrue(os.path.isfile(f"{phy_jsonl}.1"))

        # now=None derives cutoff from wall-clock time.time() minus max_age_s
        meta_auto, status_auto = rrm.read_wifi_phy_metadata(
            db_path=None,
            jsonl_path=phy_jsonl,
            now=None,
            max_age_s=60.0,
        )
        self.assertEqual(status_auto, "LIVE")
        self.assertNotIn("aa:00:00:00:00:01", meta_auto)
        self.assertIn("aa:00:00:00:00:02", meta_auto)
        self.assertIn("aa:00:00:00:00:03", meta_auto)
        self.assertEqual(meta_auto["aa:00:00:00:00:02"]["channel_width"], "80 MHz")
        self.assertEqual(meta_auto["aa:00:00:00:00:03"]["channel_width"], "160 MHz")

        # Explicit now=now returns the same stitched metadata
        meta_exp, status_exp = rrm.read_wifi_phy_metadata(
            db_path=None,
            jsonl_path=phy_jsonl,
            now=now,
            max_age_s=60.0,
        )
        self.assertEqual(status_exp, "LIVE")
        self.assertEqual(set(meta_exp.keys()), {"aa:00:00:00:00:02", "aa:00:00:00:00:03"})

        # Stale explicit now returns STANDBY_PHY_EMPTY (not STANDBY_PHY_ABSENT)
        meta_stale, status_stale = rrm.read_wifi_phy_metadata(
            db_path=None,
            jsonl_path=phy_jsonl,
            now=now + 600.0,
            max_age_s=60.0,
        )
        self.assertEqual(meta_stale, {})
        self.assertEqual(status_stale, "STANDBY_PHY_EMPTY")

    def test_lte_phy_and_rtl_sdr_adapters_backward_window_rotation_and_caps(self) -> None:
        now = 1_750_014_000.0

        # 1. LTE PHY adapter across active + .1 rotated backup with rx_ts and unrelated lines
        lte_dir = os.path.join(self.tmpdir, "lte_rot")
        os.makedirs(lte_dir, exist_ok=True)
        lte_log = os.path.join(lte_dir, "phy_tap_20260101_0001.jsonl")
        with open(f"{lte_log}.1", "w", encoding="utf-8") as fh:
            # Pre-cutoff record
            fh.write(
                json.dumps({"type": "phy_0xb112", "rx_ts": now - 300.0, "rssi_ant0_dbm": -95.0}) + "\n"
            )
            # In-window records in .1
            for idx, rssi in enumerate([-70.0, -82.0, -71.0]):
                fh.write(
                    json.dumps({"type": "phy_0xb112", "rx_ts": now - 20.0 + idx * 2.0, "rssi_ant0_dbm": rssi}) + "\n"
                )
        with open(lte_log, "w", encoding="utf-8") as fh:
            # Unrelated record type + 1 in-window 0xB112 record (insufficient alone without .1!)
            fh.write(json.dumps({"type": "other_msg", "rx_ts": now - 5.0, "rssi_ant0_dbm": -50.0}) + "\n")
            fh.write(json.dumps({"type": "phy_0xb112", "rx_ts": now - 2.0, "rssi_ant0_dbm": -84.0}) + "\n")

        lte_ad = rrm.read_lte_phy_adapter(lte_dir=lte_dir, state_file=None, now=now, max_age_s=60.0)
        self.assertEqual(lte_ad["status"], "LIVE")
        self.assertEqual(lte_ad["sample_count"], 4)
        self.assertTrue(lte_ad["perturbed"])
        self.assertGreater(lte_ad["confidence_boost"], 0.0)

        lte_stale = rrm.read_lte_phy_adapter(lte_dir=lte_dir, state_file=None, now=now + 600.0, max_age_s=60.0)
        self.assertEqual(lte_stale["status"], "STANDBY")
        self.assertEqual(lte_stale["reason"], "LTE_PHY_TAP_STALE_OR_INSUFFICIENT")

        # 2. RTL-SDR adapter across RotatingJsonlWriter .1 backup with ts_epoch
        rtl_dir = os.path.join(self.tmpdir, "rtl_rot")
        os.makedirs(rtl_dir, exist_ok=True)
        runtime.write_json_atomic(os.path.join(rtl_dir, "status.json"), {"state": "CAPTURING"})
        rtl_log = os.path.join(rtl_dir, "capture_ism433_20260101.jsonl")
        rtl_writer = runtime.RotatingJsonlWriter(rtl_log, max_file_bytes=768, backup_count=2)
        for idx in range(10):
            rtl_writer.append(
                {
                    "ts_epoch": now - 400.0 + idx,
                    "mode": "ism433",
                    "model": "Acurite-Tower",
                    "id": 101,
                    "channel": "A",
                    "rssi": -20.0,
                }
            )
        for idx, rssi in enumerate([-10.0, -18.0, -9.5, -19.0, -11.0, -17.5]):
            rtl_writer.append(
                {
                    "ts_epoch": now - 15.0 + idx * 2.0,
                    "mode": "ism433",
                    "model": "Acurite-Tower",
                    "id": 101,
                    "channel": "A",
                    "rssi": rssi,
                }
            )

        self.assertTrue(os.path.isfile(rtl_log))
        self.assertTrue(os.path.isfile(f"{rtl_log}.1"))

        rtl_ad = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now, max_age_s=60.0)
        self.assertEqual(rtl_ad["status"], "LIVE")
        self.assertEqual(rtl_ad["sample_count"], 6)
        self.assertTrue(rtl_ad["perturbed"])
        self.assertGreater(rtl_ad["confidence_boost"], 0.0)

        rtl_stale = rrm.read_rtl_sdr_adapter(rtl_dir=rtl_dir, now=now + 600.0, max_age_s=60.0)
        self.assertEqual(rtl_stale["status"], "STANDBY")
        self.assertEqual(rtl_stale["reason"], "RTL_SDR_STALE")

        # 3. Byte and record caps bound backward reads across active + .1
        cap_stats: dict = {}
        capped = rrm._read_jsonl_window(
            rtl_log,
            cutoff=now - 60.0,
            ts_keys=("ts_epoch", "ts"),
            max_records=3,
            stats=cap_stats,
        )
        self.assertEqual(len(capped), 3)
        self.assertLessEqual(cap_stats["bytes_read"], rrm.DEFAULT_JSONL_WINDOW_MAX_BYTES)

    def test_multimegabyte_rotated_log_backward_window_benchmark(self) -> None:
        now = 1_750_015_000.0
        big_log = os.path.join(self.tmpdir, "big_wifi_motion_events.jsonl")

        # Write ~3.4 MiB of pre-cutoff records + 15 in-window records at EOF
        old_rec = json.dumps(
            {
                "ts_epoch": now - 600.0,
                "state": "STILL",
                "sensing_mode": "unassociated_scan",
                "bssid_vectors": [
                    {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -52.0, "short_var": 0.1, "z_score": 0.0},
                    {"bssid": "aa:00:00:00:00:02", "freq_mhz": 5240, "rssi_dbm": -55.0, "short_var": 0.1, "z_score": 0.0},
                ],
            }
        ) + "\n"
        repeat_count = (3_500_000 // len(old_rec)) + 1
        with open(big_log, "w", encoding="utf-8") as fh:
            fh.write(old_rec * repeat_count)
            for idx in range(15):
                fh.write(
                    json.dumps(
                        {
                            "ts_epoch": now - 28.0 + idx * 2.0,
                            "state": "MOTION",
                            "sensing_mode": "unassociated_scan",
                            "bssid_vectors": [
                                {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -52.0 - idx * 0.5},
                                {"bssid": "aa:00:00:00:00:02", "freq_mhz": 5240, "rssi_dbm": -55.0 - idx * 0.4},
                            ],
                        }
                    )
                    + "\n"
                )

        file_size = os.path.getsize(big_log)
        self.assertGreater(file_size, 3_400_000)

        stats: dict = {}
        t0 = time.perf_counter()
        recs = rrm._read_jsonl_window(
            big_log,
            cutoff=now - 30.0,
            ts_keys=("ts_epoch", "ts"),
            stats=stats,
        )
        win_elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(len(recs), 15)
        self.assertTrue(stats["hit_older"])
        # Only reads tail chunks, far less than the 3.4 MiB file size
        self.assertLess(stats["bytes_read"], 65536)
        self.assertLess(win_elapsed_ms, 50.0)

        t1 = time.perf_counter()
        obs, reason = rrm.read_wifi_motion_observations(
            events_path=big_log,
            state_path=None,
            window_s=30.0,
            now=now,
        )
        reader_elapsed_ms = (time.perf_counter() - t1) * 1000.0
        self.assertEqual(reason, "OK")
        self.assertEqual(len(obs), 15)
        self.assertLess(reader_elapsed_ms, 50.0)

    def test_sensor_lookback_matches_wifi_window_for_calibration_and_step(self) -> None:
        now = 1_750_016_000.0
        motion_events = os.path.join(self.tmpdir, "lookback_motion_events.jsonl")
        motion_state = os.path.join(self.tmpdir, "lookback_motion_state.json")
        sensor_state = os.path.join(self.tmpdir, "lookback_sensor_state.json")
        sensor_jsonl = os.path.join(self.tmpdir, "lookback_sensor_fusion.jsonl")
        baseline_file = os.path.join(self.tmpdir, "lookback_room_baseline.json")

        # Write 30s of stationary Wi-Fi motion observations (within default 30s window)
        with open(motion_events, "w", encoding="utf-8") as fh:
            for idx in range(6):
                fh.write(
                    json.dumps(
                        {
                            "ts_epoch": now - 28.0 + idx * 5.0,
                            "state": "STILL",
                            "sensing_mode": "unassociated_scan",
                            "bssid_vectors": [
                                {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -50.0 + (idx % 2) * 0.2},
                                {"bssid": "aa:00:00:00:00:02", "freq_mhz": 5240, "rssi_dbm": -54.0 - (idx % 2) * 0.2},
                            ],
                        }
                    )
                    + "\n"
                )

        # Tilt of 35 deg occurred at now-40s (outside 30s window, inside 60s max_age_s),
        # followed by 28+ seconds of stillness
        with open(sensor_jsonl, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": now - 40.0, "pitch_deg": 35.0, "roll_deg": 0.0, "heading_deg": 90.0}) + "\n")
            for idx in range(6):
                fh.write(
                    json.dumps(
                        {
                            "ts": now - 28.0 + idx * 5.0,
                            "pitch_deg": 1.0,
                            "roll_deg": 0.0,
                            "heading_deg": 90.0,
                            "gravity_mps2": 9.81,
                        }
                    )
                    + "\n"
                )
        runtime.write_json_atomic(
            sensor_state,
            {
                "ts": now - 1.0,
                "orientation": {"pitch_deg": 1.0, "roll_deg": 0.0, "heading_deg": 90.0, "gravity_mps2": 9.81},
            },
        )

        daemon = rrm.RfRoomMapDaemon(
            motion_events_path=motion_events,
            motion_state_path=motion_state,
            phy_db_path=os.path.join(self.tmpdir, "missing_phy.db"),
            phy_jsonl_path=os.path.join(self.tmpdir, "missing_phy.jsonl"),
            lte_dir=os.path.join(self.tmpdir, "missing_lte"),
            lte_state_path=os.path.join(self.tmpdir, "missing_lte.json"),
            rtl_dir=os.path.join(self.tmpdir, "missing_rtl"),
            sensor_state_path=sensor_state,
            sensor_jsonl_path=sensor_jsonl,
            baseline_path=baseline_file,
            state_path=os.path.join(self.tmpdir, "lookback_room_state.json"),
            events_writer=runtime.RotatingJsonlWriter(
                os.path.join(self.tmpdir, "lookback_room_events.jsonl"), max_total_bytes=65536
            ),
            window_s=30.0,
            max_age_s=60.0,
            wall_time_fn=lambda: now,
            sleep_fn=lambda _s: None,
        )

        # Default 30s calibration succeeds despite tilt at now-40s
        baseline = daemon.run_calibration(calibration_window_s=30.0, min_samples=3)
        self.assertEqual(baseline["status"], "CALIBRATED")
        self.assertEqual(baseline["bssid_count"], 2)
        self.assertIsNotNone(baseline["reference_orientation"])

        # Default 30s inference step succeeds and confirms stationary sensor
        snap = daemon.step()
        self.assertEqual(snap["status"], "LIVE")
        self.assertEqual(snap["adapters"]["sensor_probe"]["status"], "LIVE")
        self.assertEqual(snap["adapters"]["sensor_probe"]["reason"], "STATIONARY_CONFIRMED")
        self.assertTrue(snap["adapters"]["sensor_probe"]["stationary"])

        # Permanent displacement relative to baseline_orientation is still rejected
        with open(sensor_jsonl, "w", encoding="utf-8") as fh:
            for idx in range(6):
                fh.write(
                    json.dumps(
                        {
                            "ts": now - 28.0 + idx * 5.0,
                            "pitch_deg": 35.0,
                            "roll_deg": 0.0,
                            "heading_deg": 90.0,
                            "gravity_mps2": 9.81,
                        }
                    )
                    + "\n"
                )
        runtime.write_json_atomic(
            sensor_state,
            {
                "ts": now - 1.0,
                "orientation": {"pitch_deg": 35.0, "roll_deg": 0.0, "heading_deg": 90.0, "gravity_mps2": 9.81},
            },
        )
        moved_snap = daemon.step()
        self.assertEqual(moved_snap["status"], "STANDBY")
        self.assertEqual(moved_snap["reason"], "DEVICE_ORIENTATION_SHIFTED")

    def test_sensor_orientation_adapter_reads_rotated_only_backup(self) -> None:
        now = 1_750_016_500.0
        base_jsonl = os.path.join(self.tmpdir, "rot_only_sensor_fusion.jsonl")
        backup_jsonl = f"{base_jsonl}.1"
        self.assertFalse(os.path.exists(base_jsonl))

        # 1. Fresh stationary samples only in .1 backup -> LIVE / STATIONARY_CONFIRMED
        with open(backup_jsonl, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": now - 12.0, "pitch_deg": 1.0, "roll_deg": 0.0, "heading_deg": 90.0}) + "\n")
            fh.write(json.dumps({"ts": now - 4.0, "pitch_deg": 1.2, "roll_deg": 0.1, "heading_deg": 90.5}) + "\n")

        imu_still = rrm.read_sensor_orientation_adapter(
            state_file=None,
            jsonl_file=base_jsonl,
            now=now,
            max_age_s=30.0,
        )
        self.assertEqual(imu_still["status"], "LIVE")
        self.assertEqual(imu_still["reason"], "STATIONARY_CONFIRMED")
        self.assertTrue(imu_still["stationary"])

        # 2. Fresh tilted samples only in .1 backup -> LIVE / DEVICE_ORIENTATION_SHIFTED
        with open(backup_jsonl, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": now - 12.0, "pitch_deg": 1.0, "roll_deg": 0.0, "heading_deg": 90.0}) + "\n")
            fh.write(json.dumps({"ts": now - 4.0, "pitch_deg": 40.0, "roll_deg": 0.0, "heading_deg": 90.0}) + "\n")

        imu_tilted = rrm.read_sensor_orientation_adapter(
            state_file=None,
            jsonl_file=base_jsonl,
            now=now,
            max_age_s=30.0,
        )
        self.assertEqual(imu_tilted["status"], "LIVE")
        self.assertEqual(imu_tilted["reason"], "DEVICE_ORIENTATION_SHIFTED")
        self.assertFalse(imu_tilted["stationary"])
        self.assertGreaterEqual(imu_tilted["tilt_delta_deg"], 39.0)

        # 3. Stale-only .1 backup -> STANDBY / SENSOR_PROBE_STANDBY_OR_STALE (not SENSOR_PROBE_ABSENT)
        with open(backup_jsonl, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": now - 120.0, "pitch_deg": 1.0, "roll_deg": 0.0, "heading_deg": 90.0}) + "\n")

        imu_stale = rrm.read_sensor_orientation_adapter(
            state_file=None,
            jsonl_file=base_jsonl,
            now=now,
            max_age_s=30.0,
        )
        self.assertEqual(imu_stale["status"], "STANDBY")
        self.assertEqual(imu_stale["reason"], "SENSOR_PROBE_STANDBY_OR_STALE")


class TestOrderingBaselineValidationAndStrictJson(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="rf_room_map_reg_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_out_of_order_frames_keep_newest_observation_per_bssid(self) -> None:
        base_ts = 1_750_020_000.0
        baseline = {
            "status": "CALIBRATED",
            "links": {
                "aa:00:00:00:00:01": {
                    "mean_rssi_dbm": -55.0,
                    "baseline_var": 0.25,
                    "freq_mhz": 5180,
                    "band": "5 GHz",
                    "channel_width": "80 MHz",
                }
            },
        }
        # Newer frame (T+10s) followed by stale out-of-order frame (T+5s)
        obs_out_of_order = [
            _make_obs(
                base_ts + 10.0,
                [
                    {
                        "bssid": "aa:00:00:00:00:01",
                        "freq_mhz": 5180,
                        "rssi_dbm": -63.0,
                        "short_var": 4.0,
                        "z_score": 5.0,
                    }
                ],
            ),
            _make_obs(
                base_ts + 5.0,
                [
                    {
                        "bssid": "aa:00:00:00:00:01",
                        "freq_mhz": 5180,
                        "rssi_dbm": -55.0,
                        "short_var": 0.1,
                        "z_score": 0.2,
                    }
                ],
            ),
        ]
        vecs = rrm.compute_perturbation_vectors(obs_out_of_order, baseline=baseline)
        self.assertEqual(len(vecs), 1)
        vec = vecs[0]
        self.assertEqual(vec["rssi_dbm"], -63.0)
        self.assertEqual(vec["short_var"], 4.0)
        self.assertGreaterEqual(vec["z_score"], 5.0)
        self.assertTrue(vec["active"])

        # Untimestamped frame arriving after a timestamped frame must not overwrite it
        obs_with_untimestamped = list(obs_out_of_order) + [
            {
                "state": "MOTION",
                "sensing_mode": "unassociated_scan",
                "bssid_vectors": [
                    {
                        "bssid": "aa:00:00:00:00:01",
                        "freq_mhz": 5180,
                        "rssi_dbm": -54.0,
                        "short_var": 0.05,
                        "z_score": 0.1,
                    }
                ],
            }
        ]
        vecs_untimestamped = rrm.compute_perturbation_vectors(
            obs_with_untimestamped,
            baseline=baseline,
        )
        self.assertEqual(len(vecs_untimestamped), 1)
        self.assertEqual(vecs_untimestamped[0]["rssi_dbm"], -63.0)
        self.assertEqual(vecs_untimestamped[0]["short_var"], 4.0)

        # Purely untimestamped stream continues to keep the last observed frame
        untimestamped_only = [
            {
                "state": "MOTION",
                "sensing_mode": "unassociated_scan",
                "bssid_vectors": [
                    {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -55.0, "short_var": 0.1, "z_score": 0.2}
                ],
            },
            {
                "state": "MOTION",
                "sensing_mode": "unassociated_scan",
                "bssid_vectors": [
                    {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -62.0, "short_var": 3.5, "z_score": 4.2}
                ],
            },
        ]
        vecs_no_ts = rrm.compute_perturbation_vectors(untimestamped_only, baseline=baseline)
        self.assertEqual(len(vecs_no_ts), 1)
        self.assertEqual(vecs_no_ts[0]["rssi_dbm"], -62.0)
        self.assertEqual(vecs_no_ts[0]["short_var"], 3.5)

    def test_invalid_baseline_var_falls_back_to_min_var_floor_without_nan(self) -> None:
        now = 1_750_020_100.0
        obs = [
            _make_obs(
                now - 1.0,
                [
                    {
                        "bssid": "aa:00:00:00:00:01",
                        "freq_mhz": 5180,
                        "rssi_dbm": -62.0,
                        "short_var": 2.0,
                        "z_score": 3.0,
                    }
                ],
            )
        ]
        min_var_floor = 0.1
        expected_baseline = {
            "status": "CALIBRATED",
            "links": {
                "aa:00:00:00:00:01": {
                    "mean_rssi_dbm": -55.0,
                    "baseline_var": min_var_floor,
                    "freq_mhz": 5180,
                    "band": "5 GHz",
                    "channel_width": "80 MHz",
                }
            },
        }
        expected_vec = rrm.compute_perturbation_vectors(
            obs,
            baseline=expected_baseline,
            min_var_floor=min_var_floor,
        )[0]

        invalid_values = [
            None,
            True,
            False,
            "not-a-number",
            -1.0,
            float("inf"),
            float("-inf"),
            float("nan"),
        ]
        for bad_var in invalid_values:
            with self.subTest(baseline_var=bad_var):
                bad_baseline = {
                    "status": "CALIBRATED",
                    "links": {
                        "aa:00:00:00:00:01": {
                            "mean_rssi_dbm": -55.0,
                            "baseline_var": bad_var,
                            "freq_mhz": 5180,
                            "band": "5 GHz",
                            "channel_width": "80 MHz",
                        }
                    },
                }
                vecs = rrm.compute_perturbation_vectors(
                    obs,
                    baseline=bad_baseline,
                    min_var_floor=min_var_floor,
                )
                self.assertEqual(len(vecs), 1)
                vec = vecs[0]
                self.assertTrue(vec["calibrated"])
                self.assertEqual(vec["weighted_score"], expected_vec["weighted_score"])
                self.assertEqual(vec["norm_perturbation"], expected_vec["norm_perturbation"])
                self.assertTrue(math.isfinite(vec["weighted_score"]))
                self.assertTrue(math.isfinite(vec["norm_perturbation"]))

                # Also verify end-to-end infer_room_occupancy + strict JSON persistence
                snap = rrm.infer_room_occupancy(
                    obs,
                    baseline=bad_baseline,
                    now=now,
                    min_var_floor=min_var_floor,
                )
                state_path = os.path.join(self.tmpdir, "room_map_state.json")
                runtime.write_json_atomic(state_path, snap)
                parsed = json.loads(Path(state_path).read_text(encoding="utf-8"))
                self.assertEqual(parsed["status"], "LIVE")

        # Baseline omitting baseline_var entirely remains backward compatible
        missing_var_baseline = {
            "status": "CALIBRATED",
            "links": {
                "aa:00:00:00:00:01": {
                    "mean_rssi_dbm": -55.0,
                    "freq_mhz": 5180,
                    "band": "5 GHz",
                    "channel_width": "80 MHz",
                }
            },
        }
        vecs_missing = rrm.compute_perturbation_vectors(
            obs,
            baseline=missing_var_baseline,
            min_var_floor=min_var_floor,
        )
        self.assertEqual(vecs_missing[0]["weighted_score"], expected_vec["weighted_score"])

    def test_strict_json_writers_reject_non_finite_floats(self) -> None:
        state_path = os.path.join(self.tmpdir, "strict_state.json")
        jsonl_path = os.path.join(self.tmpdir, "strict_events.jsonl")
        writer = runtime.RotatingJsonlWriter(jsonl_path)

        for bad_float in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=bad_float):
                with self.assertRaises(ValueError):
                    runtime.write_json_atomic(state_path, {"weighted_score": bad_float})
                self.assertFalse(os.path.exists(state_path))

                with self.assertRaises(ValueError):
                    writer.append({"weighted_score": bad_float})
                self.assertFalse(os.path.exists(jsonl_path))

    def test_daemon_step_and_run_survive_event_log_symlink_and_enospc_and_recover(
        self,
    ) -> None:
        clock = [1_750_000_900.0]

        def _now() -> float:
            clock[0] += 1.0
            return clock[0]

        victim = Path(self.tmpdir) / "room_map_victim.txt"
        victim.write_text("UNTOUCHED\n", encoding="utf-8")
        events_path = Path(self.tmpdir) / "room_map_events.jsonl"
        os.symlink(victim, events_path)

        state_path = os.path.join(self.tmpdir, "room_map_state.json")
        missing = os.path.join(self.tmpdir, "missing")
        daemon = rrm.RfRoomMapDaemon(
            motion_events_path=missing,
            motion_state_path=missing,
            phy_db_path=missing,
            phy_jsonl_path=missing,
            lte_dir=missing,
            lte_state_path=missing,
            rtl_dir=missing,
            sensor_state_path=missing,
            sensor_jsonl_path=missing,
            baseline_path=os.path.join(self.tmpdir, "room_baseline.json"),
            state_path=state_path,
            events_writer=runtime.RotatingJsonlWriter(events_path, max_total_bytes=65536),
            wall_time_fn=_now,
            sleep_fn=lambda _s: None,
        )

        with mock.patch.object(
            rrm, "write_json_atomic", wraps=runtime.write_json_atomic
        ) as mock_write:
            # 1. Symlinked event log: run() completes all 3 scheduled cycles and updates state once per cycle
            cycles = daemon.run(interval_s=0.1, max_cycles=3)
            self.assertEqual(cycles, 3)
            self.assertEqual(mock_write.call_count, 3)
            self.assertEqual(victim.read_text(encoding="utf-8"), "UNTOUCHED\n")

            persisted = runtime.load_json_opt(state_path)
            assert persisted is not None
            self.assertEqual(persisted["event_log"]["status"], runtime.EVENT_LOG_DEGRADED)
            self.assertEqual(
                persisted["event_log"]["reason"], runtime.EVENT_LOG_UNSAFE_SYMLINK
            )
            self.assertEqual(persisted["event_log"]["errno"], errno.ELOOP)
            self.assertEqual(persisted["event_log"]["dropped_count"], 3)

            # 2. Clear symlink fault -> next step() recovers to OK and retains dropped_count=3
            events_path.unlink()
            snap_rec = daemon.step()
            self.assertEqual(mock_write.call_count, 4)
            self.assertEqual(snap_rec["event_log"]["status"], runtime.EVENT_LOG_OK)
            self.assertEqual(snap_rec["event_log"]["reason"], runtime.EVENT_LOG_OK)
            self.assertIsNone(snap_rec["event_log"]["errno"])
            self.assertEqual(snap_rec["event_log"]["dropped_count"], 3)
            persisted_rec = runtime.load_json_opt(state_path)
            assert persisted_rec is not None
            self.assertEqual(persisted_rec["event_log"], snap_rec["event_log"])
            self.assertEqual(len(events_path.read_text(encoding="utf-8").splitlines()), 1)

            # 3. Simulated ENOSPC: run() completes all 2 scheduled cycles non-fatally
            with mock.patch.object(
                daemon.events_writer,
                "append",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ):
                cycles_enospc = daemon.run(interval_s=0.1, max_cycles=2)
            self.assertEqual(cycles_enospc, 2)
            self.assertEqual(mock_write.call_count, 6)
            persisted_enospc = runtime.load_json_opt(state_path)
            assert persisted_enospc is not None
            self.assertEqual(
                persisted_enospc["event_log"]["status"], runtime.EVENT_LOG_DEGRADED
            )
            self.assertEqual(
                persisted_enospc["event_log"]["reason"],
                f"{runtime.EVENT_LOG_IO_ERROR_PREFIX}{errno.ENOSPC}",
            )
            self.assertEqual(persisted_enospc["event_log"]["errno"], errno.ENOSPC)
            self.assertEqual(persisted_enospc["event_log"]["dropped_count"], 5)

            # 4. ENOSPC clears -> step() recovers to OK while retaining cumulative dropped_count=5
            snap_final = daemon.step()
            self.assertEqual(mock_write.call_count, 7)
            self.assertEqual(snap_final["event_log"]["status"], runtime.EVENT_LOG_OK)
            self.assertEqual(snap_final["event_log"]["reason"], runtime.EVENT_LOG_OK)
            self.assertIsNone(snap_final["event_log"]["errno"])
            self.assertEqual(snap_final["event_log"]["dropped_count"], 5)
            self.assertEqual(len(events_path.read_text(encoding="utf-8").splitlines()), 2)


class TestSensorOrientationUpstreamStatusGating(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="rf_room_map_sensor_gate_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_sensor_state_top_level_status_state_and_daemon_status_gating(self) -> None:
        now = 1_750_030_000.0
        state_file = os.path.join(self.tmpdir, "sensor_state.json")
        valid_orient = {
            "pitch_deg": 1.2,
            "roll_deg": -0.5,
            "heading_deg": 90.0,
            "gravity_mps2": 9.81,
        }

        cases = [
            (
                {"ts": now - 1.0, "status": "STANDBY", "orientation": valid_orient},
                "SENSOR_PROBE_STANDBY",
            ),
            (
                {
                    "ts": now - 1.0,
                    "status": "STANDBY",
                    "reason": "IMU_BRIDGE_OFFLINE",
                    "orientation": valid_orient,
                },
                "IMU_BRIDGE_OFFLINE",
            ),
            (
                {"ts": now - 1.0, "state": "STOPPED", "orientation": valid_orient},
                "STOPPED",
            ),
            (
                {
                    "ts": now - 1.0,
                    "daemon_status": "STOPPED",
                    "orientation": valid_orient,
                    "sensors": {"accel": {"status": "LIVE"}, "mag": {"status": "LIVE"}},
                },
                "STOPPED",
            ),
        ]
        for payload, expected_reason in cases:
            runtime.write_json_atomic(state_file, payload)
            imu = rrm.read_sensor_orientation_adapter(
                state_file=state_file,
                jsonl_file=None,
                baseline_orientation={"pitch_deg": 1.0, "roll_deg": -0.4, "heading_deg": 90.0},
                now=now,
            )
            self.assertEqual(imu["status"], "STANDBY", payload)
            self.assertEqual(imu["reason"], expected_reason, payload)
            self.assertIsNone(imu["stationary"], payload)
            self.assertIsNone(imu["tilt_delta_deg"], payload)
            self.assertIsNone(imu["orientation"], payload)
            self.assertEqual(imu["confidence_boost"], 0.0, payload)

        # Live/running health fields are accepted
        runtime.write_json_atomic(
            state_file,
            {
                "ts": now - 1.0,
                "status": "LIVE",
                "state": "RUNNING",
                "daemon_status": "RUNNING",
                "orientation": valid_orient,
                "sensors": {"accel": {"status": "LIVE"}, "mag": {"status": "LIVE"}},
            },
        )
        imu_live = rrm.read_sensor_orientation_adapter(
            state_file=state_file,
            jsonl_file=None,
            baseline_orientation={"pitch_deg": 1.0, "roll_deg": -0.4, "heading_deg": 90.5},
            now=now,
        )
        self.assertEqual(imu_live["status"], "LIVE")
        self.assertTrue(imu_live["stationary"])
        self.assertEqual(imu_live["confidence_boost"], 0.08)

    def test_sensor_state_accel_standby_and_mag_standby_gating(self) -> None:
        now = 1_750_030_100.0
        state_file = os.path.join(self.tmpdir, "sensor_state.json")
        valid_orient = {
            "pitch_deg": 2.0,
            "roll_deg": -1.0,
            "heading_deg": 270.0,
            "gravity_mps2": 9.81,
        }

        for accel_status in ("STANDBY_BRIDGE_STALE", "STANDBY_READ_ERROR", "STANDBY_NO_DATA"):
            runtime.write_json_atomic(
                state_file,
                {
                    "ts": now - 1.0,
                    "daemon_status": "RUNNING",
                    "orientation": valid_orient,
                    "sensors": {
                        "accel": {"status": accel_status},
                        "mag": {"status": "LIVE"},
                    },
                },
            )
            imu = rrm.read_sensor_orientation_adapter(
                state_file=state_file,
                jsonl_file=None,
                baseline_orientation={"pitch_deg": 2.0, "roll_deg": -1.0, "heading_deg": 90.0},
                now=now,
            )
            self.assertEqual(imu["status"], "STANDBY", accel_status)
            self.assertEqual(imu["reason"], accel_status, accel_status)
            self.assertIsNone(imu["stationary"], accel_status)
            self.assertIsNone(imu["tilt_delta_deg"], accel_status)
            self.assertIsNone(imu["orientation"], accel_status)
            self.assertEqual(imu["confidence_boost"], 0.0, accel_status)

        # Accel LIVE + Mag STANDBY -> heading_deg is ignored so stale 270 vs 90 deg does not trigger yaw drift
        runtime.write_json_atomic(
            state_file,
            {
                "ts": now - 1.0,
                "daemon_status": "RUNNING",
                "orientation": valid_orient,
                "sensors": {
                    "accel": {"status": "LIVE"},
                    "mag": {"status": "STANDBY_NO_HARDWARE"},
                },
            },
        )
        imu_no_mag = rrm.read_sensor_orientation_adapter(
            state_file=state_file,
            jsonl_file=None,
            baseline_orientation={"pitch_deg": 2.0, "roll_deg": -1.0, "heading_deg": 90.0},
            now=now,
        )
        self.assertEqual(imu_no_mag["status"], "LIVE")
        self.assertTrue(imu_no_mag["stationary"])
        self.assertEqual(imu_no_mag["reason"], "STATIONARY_CONFIRMED")
        self.assertEqual(imu_no_mag["tilt_delta_deg"], 0.0)
        self.assertIsNone(imu_no_mag["orientation"]["heading_deg"])
        self.assertEqual(imu_no_mag["confidence_boost"], 0.08)

    def test_sensor_state_non_live_suppresses_jsonl_fallback(self) -> None:
        now = 1_750_030_200.0
        state_file = os.path.join(self.tmpdir, "sensor_state.json")
        jsonl_file = os.path.join(self.tmpdir, "sensor_fusion.jsonl")

        # Older LIVE ticks inside max_age_s exist in sensor_fusion.jsonl
        with open(jsonl_file, "w", encoding="utf-8") as fh:
            for dt in (10.0, 6.0, 3.0):
                fh.write(
                    json.dumps(
                        {
                            "ts": now - dt,
                            "type": "fusion_tick",
                            "pitch_deg": 1.0,
                            "roll_deg": 0.0,
                            "heading_deg": 90.0,
                            "gravity_mps2": 9.81,
                            "status": {"accel": "LIVE", "gyro": "LIVE", "mag": "LIVE"},
                        }
                    )
                    + "\n"
                )

        for payload, expected_reason in (
            (
                {
                    "ts": now - 1.0,
                    "daemon_status": "STOPPED",
                    "orientation": {"pitch_deg": 45.0, "roll_deg": 0.0, "heading_deg": 90.0},
                    "sensors": {"accel": {"status": "LIVE"}},
                },
                "STOPPED",
            ),
            (
                {
                    "ts": now - 1.0,
                    "daemon_status": "RUNNING",
                    "orientation": {"pitch_deg": 1.0, "roll_deg": 0.0, "heading_deg": 90.0},
                    "sensors": {"accel": {"status": "STANDBY_BRIDGE_STALE"}},
                },
                "STANDBY_BRIDGE_STALE",
            ),
        ):
            runtime.write_json_atomic(state_file, payload)
            imu = rrm.read_sensor_orientation_adapter(
                state_file=state_file,
                jsonl_file=jsonl_file,
                baseline_orientation={"pitch_deg": 1.0, "roll_deg": 0.0, "heading_deg": 90.0},
                now=now,
                max_age_s=30.0,
            )
            self.assertEqual(imu["status"], "STANDBY", expected_reason)
            self.assertEqual(imu["reason"], expected_reason, expected_reason)
            self.assertIsNone(imu["stationary"], expected_reason)
            self.assertIsNone(imu["tilt_delta_deg"], expected_reason)
            self.assertIsNone(imu["orientation"], expected_reason)
            self.assertEqual(imu["confidence_boost"], 0.0, expected_reason)

    def test_sensor_fusion_jsonl_filtering_and_mag_heading_gating(self) -> None:
        now = 1_750_030_300.0
        jsonl_file = os.path.join(self.tmpdir, "degraded_sensor_fusion.jsonl")

        # Only degraded/non-live or non-fusion_tick records -> STANDBY
        with open(jsonl_file, "w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts": now - 8.0,
                        "type": "daemon_shutdown",
                        "pitch_deg": 1.0,
                        "roll_deg": 0.0,
                        "heading_deg": 90.0,
                        "status": {"accel": "LIVE", "mag": "LIVE"},
                    }
                )
                + "\n"
            )
            fh.write(
                json.dumps(
                    {
                        "ts": now - 6.0,
                        "type": "fusion_tick",
                        "status": "STANDBY",
                        "pitch_deg": 1.0,
                        "roll_deg": 0.0,
                    }
                )
                + "\n"
            )
            fh.write(
                json.dumps(
                    {
                        "ts": now - 4.0,
                        "type": "fusion_tick",
                        "state": "STOPPED",
                        "pitch_deg": 1.0,
                        "roll_deg": 0.0,
                    }
                )
                + "\n"
            )
            fh.write(
                json.dumps(
                    {
                        "ts": now - 2.0,
                        "type": "fusion_tick",
                        "pitch_deg": 1.0,
                        "roll_deg": 0.0,
                        "heading_deg": 90.0,
                        "status": {"accel": "STANDBY_BRIDGE_STALE", "mag": "LIVE"},
                    }
                )
                + "\n"
            )

        imu_degraded = rrm.read_sensor_orientation_adapter(
            state_file=None,
            jsonl_file=jsonl_file,
            now=now,
            max_age_s=30.0,
        )
        self.assertEqual(imu_degraded["status"], "STANDBY")
        self.assertEqual(imu_degraded["confidence_boost"], 0.0)
        self.assertIsNone(imu_degraded["orientation"])

        # Add LIVE accel ticks with degraded mag -> LIVE stationary, heading_deg ignored
        with open(jsonl_file, "a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts": now - 3.0,
                        "type": "fusion_tick",
                        "pitch_deg": 1.0,
                        "roll_deg": 0.0,
                        "heading_deg": 10.0,
                        "gravity_mps2": 9.81,
                        "status": {"accel": "LIVE", "mag": "STANDBY_NO_DATA"},
                    }
                )
                + "\n"
            )
            fh.write(
                json.dumps(
                    {
                        "ts": now - 1.0,
                        "type": "fusion_tick",
                        "pitch_deg": 1.1,
                        "roll_deg": 0.0,
                        "heading_deg": 190.0,
                        "gravity_mps2": 9.81,
                        "status": {"accel": "LIVE", "mag": "STANDBY_BRIDGE_STALE"},
                    }
                )
                + "\n"
            )

        imu_live_no_mag = rrm.read_sensor_orientation_adapter(
            state_file=None,
            jsonl_file=jsonl_file,
            baseline_orientation={"pitch_deg": 1.0, "roll_deg": 0.0, "heading_deg": 90.0},
            now=now,
            max_age_s=30.0,
        )
        self.assertEqual(imu_live_no_mag["status"], "LIVE")
        self.assertTrue(imu_live_no_mag["stationary"])
        self.assertEqual(imu_live_no_mag["reason"], "STATIONARY_CONFIRMED")
        self.assertIsNone(imu_live_no_mag["orientation"]["heading_deg"])
        self.assertLessEqual(imu_live_no_mag["tilt_delta_deg"], 0.2)

    def test_sensor_mag_standby_gates_stale_jsonl_headings_and_allows_recovery(self) -> None:
        now = 1_750_030_350.0
        state_file = os.path.join(self.tmpdir, "mag_standby_state.json")
        jsonl_file = os.path.join(self.tmpdir, "mag_standby_fusion.jsonl")
        baseline = {"pitch_deg": 1.0, "roll_deg": 0.0, "heading_deg": 90.0}

        # 1. Fresh sensor_state.json mag=STANDBY with earlier mag=LIVE JSONL ticks
        with open(jsonl_file, "w", encoding="utf-8") as fh:
            for dt, h_deg in ((10.0, 10.0), (5.0, 270.0)):
                fh.write(
                    json.dumps(
                        {
                            "ts": now - dt,
                            "type": "fusion_tick",
                            "pitch_deg": 1.0,
                            "roll_deg": 0.0,
                            "heading_deg": h_deg,
                            "gravity_mps2": 9.81,
                            "status": {"accel": "LIVE", "gyro": "LIVE", "mag": "LIVE"},
                        }
                    )
                    + "\n"
                )
        runtime.write_json_atomic(
            state_file,
            {
                "ts": now - 1.0,
                "daemon_status": "RUNNING",
                "orientation": {
                    "pitch_deg": 1.1,
                    "roll_deg": 0.0,
                    "heading_deg": 270.0,
                    "gravity_mps2": 9.81,
                },
                "sensors": {
                    "accel": {"status": "LIVE"},
                    "mag": {"status": "STANDBY_NO_DATA"},
                },
            },
        )
        imu_state_standby = rrm.read_sensor_orientation_adapter(
            state_file=state_file,
            jsonl_file=jsonl_file,
            baseline_orientation=baseline,
            now=now,
            max_age_s=30.0,
        )
        self.assertEqual(imu_state_standby["status"], "LIVE")
        self.assertTrue(imu_state_standby["stationary"])
        self.assertEqual(imu_state_standby["reason"], "STATIONARY_CONFIRMED")
        self.assertIsNone(imu_state_standby["orientation"]["heading_deg"])
        self.assertLessEqual(imu_state_standby["tilt_delta_deg"], 0.2)
        self.assertEqual(imu_state_standby["confidence_boost"], 0.08)

        # Downstream calibrate_room_baseline and infer_room_occupancy stay LIVE/CALIBRATED
        obs = [
            _make_obs(
                now - 6.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0 - i * 2.5, "short_var": 5.0, "z_score": -3.0},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0 - i * 2.5, "short_var": 5.0, "z_score": -3.0},
                ],
            )
            for i in range(4)
        ]
        cal = rrm.calibrate_room_baseline(obs, sensor_adapter=imu_state_standby, min_samples=3, now=now)
        self.assertEqual(cal["status"], "CALIBRATED")
        snap = rrm.infer_room_occupancy(obs, sensor_adapter=imu_state_standby, now=now)
        self.assertEqual(snap["status"], "LIVE")
        self.assertNotEqual(snap["reason"], "DEVICE_ORIENTATION_SHIFTED")

        # Pitch shift during mag=STANDBY still triggers DEVICE_ORIENTATION_SHIFTED
        runtime.write_json_atomic(
            state_file,
            {
                "ts": now - 1.0,
                "daemon_status": "RUNNING",
                "orientation": {
                    "pitch_deg": 25.0,
                    "roll_deg": 0.0,
                    "heading_deg": 270.0,
                    "gravity_mps2": 9.81,
                },
                "sensors": {
                    "accel": {"status": "LIVE"},
                    "mag": {"status": "STANDBY_NO_DATA"},
                },
            },
        )
        imu_tilted_no_mag = rrm.read_sensor_orientation_adapter(
            state_file=state_file,
            jsonl_file=jsonl_file,
            baseline_orientation=baseline,
            now=now,
            max_age_s=30.0,
        )
        self.assertEqual(imu_tilted_no_mag["status"], "LIVE")
        self.assertFalse(imu_tilted_no_mag["stationary"])
        self.assertEqual(imu_tilted_no_mag["reason"], "DEVICE_ORIENTATION_SHIFTED")
        self.assertIsNone(imu_tilted_no_mag["orientation"]["heading_deg"])

        # 2. Untimestamped sensor_state.json mag=STANDBY suppresses JSONL headings
        runtime.write_json_atomic(
            state_file,
            {
                "daemon_status": "RUNNING",
                "sensors": {
                    "accel": {"status": "LIVE"},
                    "mag": {"status": "STANDBY_NO_HARDWARE"},
                },
            },
        )
        imu_untimestamped = rrm.read_sensor_orientation_adapter(
            state_file=state_file,
            jsonl_file=jsonl_file,
            baseline_orientation=baseline,
            now=now,
            max_age_s=30.0,
        )
        self.assertEqual(imu_untimestamped["status"], "LIVE")
        self.assertTrue(imu_untimestamped["stationary"])
        self.assertEqual(imu_untimestamped["reason"], "STATIONARY_CONFIRMED")
        self.assertIsNone(imu_untimestamped["orientation"]["heading_deg"])
        self.assertLessEqual(imu_untimestamped["tilt_delta_deg"], 0.2)

        # 3. JSONL-only mag=LIVE -> mag=STANDBY transition suppresses stale headings
        jsonl_transition = os.path.join(self.tmpdir, "mag_transition_fusion.jsonl")
        with open(jsonl_transition, "w", encoding="utf-8") as fh:
            for dt, h_deg, mag_st in (
                (10.0, 10.0, "LIVE"),
                (5.0, 270.0, "LIVE"),
                (1.0, 270.0, "STANDBY_BRIDGE_STALE"),
            ):
                fh.write(
                    json.dumps(
                        {
                            "ts": now - dt,
                            "type": "fusion_tick",
                            "pitch_deg": 1.0,
                            "roll_deg": 0.0,
                            "heading_deg": h_deg,
                            "gravity_mps2": 9.81,
                            "status": {"accel": "LIVE", "mag": mag_st},
                        }
                    )
                    + "\n"
                )
        imu_jsonl_transition = rrm.read_sensor_orientation_adapter(
            state_file=None,
            jsonl_file=jsonl_transition,
            baseline_orientation=baseline,
            now=now,
            max_age_s=30.0,
        )
        self.assertEqual(imu_jsonl_transition["status"], "LIVE")
        self.assertTrue(imu_jsonl_transition["stationary"])
        self.assertEqual(imu_jsonl_transition["reason"], "STATIONARY_CONFIRMED")
        self.assertIsNone(imu_jsonl_transition["orientation"]["heading_deg"])
        self.assertLessEqual(imu_jsonl_transition["tilt_delta_deg"], 0.2)

        # 4. mag=STANDBY -> mag=LIVE recovery: newer JSONL LIVE tick after older state STANDBY
        jsonl_recovery = os.path.join(self.tmpdir, "mag_recovery_fusion.jsonl")
        runtime.write_json_atomic(
            state_file,
            {
                "ts": now - 5.0,
                "daemon_status": "RUNNING",
                "orientation": {
                    "pitch_deg": 1.0,
                    "roll_deg": 0.0,
                    "heading_deg": 270.0,
                    "gravity_mps2": 9.81,
                },
                "sensors": {
                    "accel": {"status": "LIVE"},
                    "mag": {"status": "STANDBY_NO_DATA"},
                },
            },
        )
        with open(jsonl_recovery, "w", encoding="utf-8") as fh:
            # Older pre-standby tick (suppressed because ts <= state_ts)
            fh.write(
                json.dumps(
                    {
                        "ts": now - 8.0,
                        "type": "fusion_tick",
                        "pitch_deg": 1.0,
                        "roll_deg": 0.0,
                        "heading_deg": 270.0,
                        "gravity_mps2": 9.81,
                        "status": {"accel": "LIVE", "mag": "LIVE"},
                    }
                )
                + "\n"
            )
            # Newer post-standby recovery tick (ts > state_ts)
            fh.write(
                json.dumps(
                    {
                        "ts": now - 1.0,
                        "type": "fusion_tick",
                        "pitch_deg": 1.0,
                        "roll_deg": 0.0,
                        "heading_deg": 90.5,
                        "gravity_mps2": 9.81,
                        "status": {"accel": "LIVE", "mag": "LIVE"},
                    }
                )
                + "\n"
            )
        imu_recovered = rrm.read_sensor_orientation_adapter(
            state_file=state_file,
            jsonl_file=jsonl_recovery,
            baseline_orientation=baseline,
            now=now,
            max_age_s=30.0,
        )
        self.assertEqual(imu_recovered["status"], "LIVE")
        self.assertTrue(imu_recovered["stationary"])
        self.assertEqual(imu_recovered["reason"], "STATIONARY_CONFIRMED")
        self.assertEqual(imu_recovered["orientation"]["heading_deg"], 90.5)
        self.assertLessEqual(imu_recovered["tilt_delta_deg"], 0.6)

        # After recovery, a genuine LIVE yaw shift is detected again
        with open(jsonl_recovery, "a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts": now - 0.5,
                        "type": "fusion_tick",
                        "pitch_deg": 1.0,
                        "roll_deg": 0.0,
                        "heading_deg": 270.0,
                        "gravity_mps2": 9.81,
                        "status": {"accel": "LIVE", "mag": "LIVE"},
                    }
                )
                + "\n"
            )
        imu_recovered_yaw = rrm.read_sensor_orientation_adapter(
            state_file=state_file,
            jsonl_file=jsonl_recovery,
            baseline_orientation=baseline,
            now=now,
            max_age_s=30.0,
        )
        self.assertEqual(imu_recovered_yaw["status"], "LIVE")
        self.assertFalse(imu_recovered_yaw["stationary"])
        self.assertEqual(imu_recovered_yaw["reason"], "DEVICE_ORIENTATION_SHIFTED")
        self.assertEqual(imu_recovered_yaw["orientation"]["heading_deg"], 270.0)
        self.assertGreaterEqual(imu_recovered_yaw["tilt_delta_deg"], 179.0)

    def test_occupancy_inference_and_calibration_under_stopped_or_standby_sensor_probe(self) -> None:
        now = 1_750_030_400.0
        state_file = os.path.join(self.tmpdir, "sensor_state.json")
        obs = [
            _make_obs(
                now - 6.0 + i * 2.0,
                [
                    {"bssid": "ap:01", "freq_mhz": 5180, "rssi_dbm": -50.0 - i * 2.5, "short_var": 5.0, "z_score": -3.0},
                    {"bssid": "ap:02", "freq_mhz": 5240, "rssi_dbm": -52.0 - i * 2.5, "short_var": 5.0, "z_score": -3.0},
                ],
            )
            for i in range(4)
        ]
        snap_wifi_only = rrm.infer_room_occupancy(obs, now=now)
        self.assertEqual(snap_wifi_only["status"], "LIVE")

        # 1. Standby IMU with stationary cached angles must NOT add +0.08 boost
        runtime.write_json_atomic(
            state_file,
            {
                "ts": now - 1.0,
                "daemon_status": "RUNNING",
                "orientation": {"pitch_deg": 1.0, "roll_deg": 0.0, "heading_deg": 90.0, "gravity_mps2": 9.81},
                "sensors": {"accel": {"status": "STANDBY_BRIDGE_STALE"}},
            },
        )
        imu_standby = rrm.read_sensor_orientation_adapter(
            state_file=state_file,
            jsonl_file=None,
            baseline_orientation={"pitch_deg": 1.0, "roll_deg": 0.0, "heading_deg": 90.0},
            now=now,
        )
        self.assertEqual(imu_standby["status"], "STANDBY")
        self.assertEqual(imu_standby["confidence_boost"], 0.0)
        snap_standby = rrm.infer_room_occupancy(obs, sensor_adapter=imu_standby, now=now)
        self.assertEqual(snap_standby["status"], "LIVE")
        self.assertEqual(snap_standby["confidence"], snap_wifi_only["confidence"])

        # 2. Stopped IMU with shifted cached angles must NOT trigger DEVICE_ORIENTATION_SHIFTED
        runtime.write_json_atomic(
            state_file,
            {
                "ts": now - 1.0,
                "daemon_status": "STOPPED",
                "orientation": {"pitch_deg": 45.0, "roll_deg": 0.0, "heading_deg": 90.0, "gravity_mps2": 9.81},
                "sensors": {"accel": {"status": "LIVE"}},
            },
        )
        imu_stopped = rrm.read_sensor_orientation_adapter(
            state_file=state_file,
            jsonl_file=None,
            baseline_orientation={"pitch_deg": 1.0, "roll_deg": 0.0, "heading_deg": 90.0},
            now=now,
        )
        self.assertEqual(imu_stopped["status"], "STANDBY")
        self.assertEqual(imu_stopped["reason"], "STOPPED")
        snap_stopped = rrm.infer_room_occupancy(obs, sensor_adapter=imu_stopped, now=now)
        self.assertEqual(snap_stopped["status"], "LIVE")
        self.assertNotEqual(snap_stopped["reason"], "DEVICE_ORIENTATION_SHIFTED")
        self.assertEqual(snap_stopped["confidence"], snap_wifi_only["confidence"])

        # 3. Calibration with standby IMU omits non-live reference_orientation
        cal = rrm.calibrate_room_baseline(obs, sensor_adapter=imu_standby, min_samples=3, now=now)
        self.assertEqual(cal["status"], "CALIBRATED")
        self.assertIsNone(cal["reference_orientation"])


class TestRfRoomMapNumericValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="rrm_val_")
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))

    def _parse_expect_exit_2(self, argv: list[str]) -> str:
        parser = rrm.build_arg_parser()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                parser.parse_args(argv)
        self.assertEqual(ctx.exception.code, 2, f"Expected exit 2 for argv={argv!r}")
        return stderr.getvalue()

    def test_cli_defaults_and_valid_boundaries_preserved(self) -> None:
        parser = rrm.build_arg_parser()
        defaults = parser.parse_args([])
        self.assertEqual(defaults.window_s, rrm.DEFAULT_WINDOW_S)
        self.assertEqual(defaults.max_age_s, rrm.DEFAULT_MAX_AGE_S)
        self.assertEqual(defaults.link_threshold, rrm.DEFAULT_LINK_THRESHOLD)
        self.assertEqual(defaults.corr_threshold, rrm.DEFAULT_CORR_THRESHOLD)
        self.assertEqual(defaults.max_events_bytes, rrm.DEFAULT_MAX_EVENTS_BYTES)
        self.assertEqual(defaults.backup_count, rrm.DEFAULT_BACKUP_COUNT)
        self.assertEqual(defaults.calibration_window_s, rrm.DEFAULT_CALIBRATION_WINDOW_S)
        self.assertEqual(defaults.min_calibration_samples, rrm.DEFAULT_CALIBRATION_MIN_SAMPLES)
        self.assertEqual(defaults.interval, rrm.DEFAULT_INTERVAL_S)
        self.assertIsNone(defaults.duration)
        self.assertIsNone(defaults.max_cycles)

        bounded = parser.parse_args(
            [
                "--window-s", "0.5",
                "--max-age-s", "0.25",
                "--link-threshold", "0.01",
                "--corr-threshold", "-1.0",
                "--max-events-bytes", "256",
                "--backup-count", "0",
                "--calibration-window-s", "1.0",
                "--min-calibration-samples", "2",
                "--interval", "0.1",
                "--duration", "5.0",
                "--max-cycles", "1",
            ]
        )
        self.assertEqual(bounded.corr_threshold, -1.0)
        self.assertEqual(bounded.max_events_bytes, 256)
        self.assertEqual(bounded.backup_count, 0)
        self.assertEqual(bounded.min_calibration_samples, 2)
        self.assertEqual(bounded.duration, 5.0)
        self.assertEqual(bounded.max_cycles, 1)

        upper_corr = parser.parse_args(["--corr-threshold", "1.0"])
        self.assertEqual(upper_corr.corr_threshold, 1.0)

    def test_cli_rejects_invalid_numeric_flags(self) -> None:
        positive_float_flags = [
            "--window-s",
            "--max-age-s",
            "--link-threshold",
            "--calibration-window-s",
            "--interval",
            "--duration",
        ]
        for flag in positive_float_flags:
            for bad in ("nan", "inf", "-inf", "0", "-1", "-0.5", "notanumber"):
                with self.subTest(flag=flag, bad=bad):
                    self._parse_expect_exit_2([flag, bad])

        for bad in ("nan", "inf", "-inf", "-1.01", "1.01", "2.0", "bad"):
            with self.subTest(flag="--corr-threshold", bad=bad):
                self._parse_expect_exit_2(["--corr-threshold", bad])

        int_flag_bad_cases = {
            "--max-events-bytes": ("255", "0", "-10", "512.5", "nan"),
            "--backup-count": ("-1", "-5", "1.5", "inf"),
            "--min-calibration-samples": ("1", "0", "-2", "2.5", "nan"),
            "--max-cycles": ("0", "-1", "2.5", "nan"),
        }
        for flag, bad_vals in int_flag_bad_cases.items():
            for bad in bad_vals:
                with self.subTest(flag=flag, bad=bad):
                    self._parse_expect_exit_2([flag, bad])

    def test_main_enforces_cross_flag_rotation_bounds_before_lock(self) -> None:
        lockfile = os.path.join(self.tmpdir, "room.lock")
        state_file = os.path.join(self.tmpdir, "state.json")
        events_file = os.path.join(self.tmpdir, "events.jsonl")
        baseline_file = os.path.join(self.tmpdir, "baseline.json")

        # backup_count > 0 with max_events_bytes < 512 must fail before acquiring lockfile
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                rrm.main(
                    [
                        "--once",
                        "--lockfile", lockfile,
                        "--state-file", state_file,
                        "--events-file", events_file,
                        "--baseline-file", baseline_file,
                        "--max-events-bytes", "256",
                        "--backup-count", "1",
                    ]
                )
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("512", stderr.getvalue())
        self.assertFalse(os.path.exists(lockfile))

        # backup_count == 0 with max_events_bytes == 256 succeeds
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = rrm.main(
                [
                    "--once",
                    "--json",
                    "--lockfile", lockfile,
                    "--state-file", state_file,
                    "--events-file", events_file,
                    "--baseline-file", baseline_file,
                    "--motion-events", os.path.join(self.tmpdir, "missing_events.jsonl"),
                    "--motion-state", os.path.join(self.tmpdir, "missing_state.json"),
                    "--phy-db", os.path.join(self.tmpdir, "missing_phy.db"),
                    "--phy-jsonl", os.path.join(self.tmpdir, "missing_phy.jsonl"),
                    "--lte-dir", os.path.join(self.tmpdir, "missing_lte"),
                    "--lte-state", os.path.join(self.tmpdir, "missing_lte.json"),
                    "--rtl-dir", os.path.join(self.tmpdir, "missing_rtl"),
                    "--sensor-state", os.path.join(self.tmpdir, "missing_sensor.json"),
                    "--sensor-jsonl", os.path.join(self.tmpdir, "missing_sensor.jsonl"),
                    "--max-events-bytes", "256",
                    "--backup-count", "0",
                ]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["status"], "STANDBY")

    def test_calibration_and_inference_reject_invalid_numeric_params(self) -> None:
        now = 1_750_040_000.0
        obs = [
            _make_obs(
                now - 2.0,
                [
                    {"bssid": "aa:01", "freq_mhz": 5180, "rssi_dbm": -50.0, "short_var": 0.0, "z_score": 0.0},
                    {"bssid": "aa:02", "freq_mhz": 5240, "rssi_dbm": -52.0, "short_var": 0.0, "z_score": 0.0},
                    {"bssid": "aa:03", "freq_mhz": 2437, "rssi_dbm": -54.0, "short_var": 0.0, "z_score": 0.0},
                ],
            )
        ]

        # Mode 1: calibration window_s & min_samples validation
        for bad_w in (float("nan"), float("inf"), float("-inf"), 0.0, -5.0, True, False):
            with self.subTest(bad_window_s=bad_w):
                with self.assertRaises(ValueError):
                    rrm.calibrate_room_baseline(obs, window_s=bad_w, now=now)

        for bad_min in (1, 0, -3, 2.5, True, False):
            with self.subTest(bad_min_samples=bad_min):
                with self.assertRaises(ValueError):
                    rrm.calibrate_room_baseline(obs, min_samples=bad_min, now=now)

        # Mode 2 & 3: link_threshold <= 0.0 (false WHOLE_ROOM_HIGH_ACTIVITY) & NaN/Inf (silent EMPTY)
        for bad_lt in (0.0, -1.0, float("nan"), float("inf"), float("-inf"), True, False):
            with self.subTest(bad_link_threshold=bad_lt):
                with self.assertRaises(ValueError):
                    rrm.compute_perturbation_vectors(obs, link_threshold=bad_lt)
                with self.assertRaises(ValueError):
                    rrm.compute_perturbation_vectors([], link_threshold=bad_lt)
                with self.assertRaises(ValueError):
                    rrm.infer_room_occupancy(obs, link_threshold=bad_lt, now=now)
                with self.assertRaises(ValueError):
                    rrm.infer_room_occupancy([], link_threshold=bad_lt, now=now)

        # corr_threshold bounds [-1.0, 1.0]
        corr_matrix = {"bssids": [], "matrix": [], "pairs": []}
        for bad_ct in (float("nan"), float("inf"), float("-inf"), -1.01, 1.01, True, False):
            with self.subTest(bad_corr_threshold=bad_ct):
                with self.assertRaises(ValueError):
                    rrm.cluster_perturbed_links([], corr_matrix, corr_threshold=bad_ct)
                with self.assertRaises(ValueError):
                    rrm.infer_room_occupancy([], corr_threshold=bad_ct, now=now)

        # Boundary corr_threshold values -1.0 and 1.0 remain valid
        self.assertEqual(
            rrm.cluster_perturbed_links([], corr_matrix, corr_threshold=-1.0)["occupancy_zone"],
            rrm.ZONE_STANDBY,
        )
        self.assertEqual(
            rrm.cluster_perturbed_links([], corr_matrix, corr_threshold=1.0)["occupancy_zone"],
            rrm.ZONE_STANDBY,
        )

        # min_var_floor & min_std_floor must be strictly positive finite non-booleans
        standby_obs = [{"state": "STANDBY", "reason": "WARMUP", "ts_epoch": now, "bssid_vectors": []}]
        for bad_floor in (0.0, -0.0, -0.25, float("nan"), float("inf"), float("-inf"), True, False):
            with self.subTest(bad_min_var_floor=bad_floor):
                with self.assertRaises(ValueError):
                    rrm.compute_perturbation_vectors(obs, min_var_floor=bad_floor)
                with self.assertRaises(ValueError):
                    rrm.compute_perturbation_vectors([], min_var_floor=bad_floor)
                with self.assertRaises(ValueError):
                    rrm.infer_room_occupancy(obs, min_var_floor=bad_floor, now=now)
                with self.assertRaises(ValueError):
                    rrm.infer_room_occupancy([], min_var_floor=bad_floor, now=now)
                with self.assertRaises(ValueError):
                    rrm.infer_room_occupancy(standby_obs, min_var_floor=bad_floor, now=now)
            with self.subTest(bad_min_std_floor=bad_floor):
                with self.assertRaises(ValueError):
                    rrm.compute_perturbation_vectors(obs, min_std_floor=bad_floor)
                with self.assertRaises(ValueError):
                    rrm.compute_perturbation_vectors([], min_std_floor=bad_floor)
                with self.assertRaises(ValueError):
                    rrm.infer_room_occupancy(obs, min_std_floor=bad_floor, now=now)
                with self.assertRaises(ValueError):
                    rrm.infer_room_occupancy([], min_std_floor=bad_floor, now=now)
                with self.assertRaises(ValueError):
                    rrm.infer_room_occupancy(standby_obs, min_std_floor=bad_floor, now=now)

        # max_bssid_age_s must be non-negative finite non-boolean (0.0 allowed for strict latest-scan)
        for bad_age in (-0.001, -6.0, float("nan"), float("inf"), float("-inf"), True, False):
            with self.subTest(bad_max_bssid_age_s=bad_age):
                with self.assertRaises(ValueError):
                    rrm.compute_perturbation_vectors(obs, max_bssid_age_s=bad_age)
                with self.assertRaises(ValueError):
                    rrm.compute_perturbation_vectors([], max_bssid_age_s=bad_age)
                with self.assertRaises(ValueError):
                    rrm.infer_room_occupancy(obs, max_bssid_age_s=bad_age, now=now)
                with self.assertRaises(ValueError):
                    rrm.infer_room_occupancy([], max_bssid_age_s=bad_age, now=now)
                with self.assertRaises(ValueError):
                    rrm.infer_room_occupancy(standby_obs, max_bssid_age_s=bad_age, now=now)

        # Strict latest-scan mode max_bssid_age_s=0.0 remains valid and JSON-safe
        snap_zero_age = rrm.infer_room_occupancy(obs, max_bssid_age_s=0.0, now=now)
        self.assertEqual(snap_zero_age["status"], "LIVE")
        json.dumps(snap_zero_age, allow_nan=False)

    def test_negative_short_var_and_baseline_var_fallback(self) -> None:
        now = 1_750_040_050.0
        # 20 dBm RSSI swing (no ewma_dbm, z_score=0.0) with corrupted negative short_var=-9.0
        # must fall back to win_var (sample variance = 200.0) instead of masking movement as EMPTY
        swing_obs = [
            _make_obs(
                now - 4.0,
                [
                    {"bssid": "aa:01", "freq_mhz": 5180, "rssi_dbm": -50.0, "short_var": 0.1, "z_score": 0.0},
                ],
            ),
            _make_obs(
                now - 2.0,
                [
                    {"bssid": "aa:01", "freq_mhz": 5180, "rssi_dbm": -70.0, "short_var": -9.0, "z_score": 0.0},
                ],
            ),
        ]
        vecs = rrm.compute_perturbation_vectors(swing_obs)
        self.assertEqual(len(vecs), 1)
        self.assertAlmostEqual(vecs[0]["short_var"], 200.0)
        self.assertTrue(vecs[0]["active"])

        snap = rrm.infer_room_occupancy(swing_obs, now=now)
        self.assertEqual(snap["status"], "LIVE")
        self.assertNotEqual(snap["occupancy_zone"], rrm.ZONE_EMPTY)
        self.assertAlmostEqual(snap["perturbation_vectors"][0]["short_var"], 200.0)
        self.assertTrue(snap["perturbation_vectors"][0]["active"])
        json.dumps(snap, allow_nan=False)

        # Boolean and non-finite short_var also fall back to win_var cleanly
        for bad_short_var in (-9.0, True, False, float("nan"), float("inf"), float("-inf")):
            with self.subTest(bad_short_var=bad_short_var):
                obs_bad = [
                    _make_obs(
                        now - 4.0,
                        [{"bssid": "aa:01", "freq_mhz": 5180, "rssi_dbm": -50.0, "short_var": 0.1, "z_score": 0.0}],
                    ),
                    _make_obs(
                        now - 2.0,
                        [{"bssid": "aa:01", "freq_mhz": 5180, "rssi_dbm": -70.0, "short_var": bad_short_var, "z_score": 0.0}],
                    ),
                ]
                v_bad = rrm.compute_perturbation_vectors(obs_bad)
                self.assertAlmostEqual(v_bad[0]["short_var"], 200.0)
                self.assertTrue(v_bad[0]["active"])

        # Corrupted baseline_var (negative, bool, NaN) falls back to validated min_var_floor
        for bad_base_var in (-4.0, True, False, float("nan"), float("inf")):
            with self.subTest(bad_base_var=bad_base_var):
                baseline = {
                    "status": "CALIBRATED",
                    "links": {
                        "aa:01": {
                            "mean_rssi_dbm": -50.0,
                            "baseline_var": bad_base_var,
                            "freq_mhz": 5180,
                            "band": rrm.BAND_5GHZ,
                        }
                    },
                }
                snap_cal = rrm.infer_room_occupancy(
                    swing_obs,
                    baseline=baseline,
                    min_var_floor=0.5,
                    min_std_floor=0.5,
                    now=now,
                )
                self.assertEqual(snap_cal["status"], "LIVE")
                self.assertTrue(snap_cal["perturbation_vectors"][0]["calibrated"])
                self.assertTrue(snap_cal["perturbation_vectors"][0]["active"])
                json.dumps(snap_cal, allow_nan=False)

    def test_readers_and_adapters_reject_staleness_bypass_params(self) -> None:
        now = 1_750_040_100.0
        bad_windows = (float("nan"), float("inf"), float("-inf"), 0.0, -10.0, True, False)
        for bad in bad_windows:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    rrm.read_wifi_motion_observations(
                        events_path=None, state_path=None, window_s=bad, now=now
                    )
                with self.assertRaises(ValueError):
                    rrm.read_wifi_phy_metadata(
                        db_path=None, jsonl_path=None, max_age_s=bad, now=now
                    )
                with self.assertRaises(ValueError):
                    rrm.read_lte_phy_adapter(
                        lte_dir=None, state_file=None, max_age_s=bad, now=now
                    )
                with self.assertRaises(ValueError):
                    rrm.read_rtl_sdr_adapter(
                        rtl_dir=None, max_age_s=bad, now=now
                    )
                with self.assertRaises(ValueError):
                    rrm.read_sensor_orientation_adapter(
                        state_file=None, jsonl_file=None, max_age_s=bad, now=now
                    )

    def test_daemon_init_calibration_and_run_reject_invalid_params_before_work(self) -> None:
        writer = runtime.RotatingJsonlWriter(
            os.path.join(self.tmpdir, "events.jsonl"),
            max_total_bytes=4096,
            backup_count=1,
        )
        common_kwargs = {
            "motion_events_path": os.path.join(self.tmpdir, "m_events.jsonl"),
            "motion_state_path": os.path.join(self.tmpdir, "m_state.json"),
            "phy_db_path": os.path.join(self.tmpdir, "phy.db"),
            "phy_jsonl_path": os.path.join(self.tmpdir, "phy.jsonl"),
            "lte_dir": os.path.join(self.tmpdir, "lte"),
            "lte_state_path": os.path.join(self.tmpdir, "lte.json"),
            "rtl_dir": os.path.join(self.tmpdir, "rtl"),
            "sensor_state_path": os.path.join(self.tmpdir, "sensor.json"),
            "sensor_jsonl_path": os.path.join(self.tmpdir, "sensor.jsonl"),
            "baseline_path": os.path.join(self.tmpdir, "baseline.json"),
            "state_path": os.path.join(self.tmpdir, "state.json"),
            "events_writer": writer,
        }

        for kw in (
            {"window_s": float("inf")},
            {"window_s": 0.0},
            {"window_s": True},
            {"max_age_s": float("nan")},
            {"max_age_s": -1.0},
            {"link_threshold": 0.0},
            {"link_threshold": float("nan")},
            {"corr_threshold": 1.5},
            {"corr_threshold": float("nan")},
            {"corr_threshold": False},
        ):
            with self.subTest(init_kw=kw):
                with self.assertRaises(ValueError):
                    rrm.RfRoomMapDaemon(**common_kwargs, **kw)

        step_calls = 0

        def _fail_if_step_called() -> dict:
            nonlocal step_calls
            step_calls += 1
            return {}

        daemon = rrm.RfRoomMapDaemon(**common_kwargs, sleep_fn=lambda _s: None)
        daemon.step = _fail_if_step_called  # type: ignore[method-assign]

        for bad_cal_w in (float("nan"), float("inf"), 0.0, -2.0, True):
            with self.subTest(bad_cal_w=bad_cal_w):
                with self.assertRaises(ValueError):
                    daemon.run_calibration(calibration_window_s=bad_cal_w)

        for bad_min_s in (1, 0, -1, 2.5, False):
            with self.subTest(bad_min_s=bad_min_s):
                with self.assertRaises(ValueError):
                    daemon.run_calibration(min_samples=bad_min_s)

        # Mode 5: daemon.run rejects invalid interval_s, duration_s, max_cycles before first cycle
        for run_kw in (
            {"interval_s": float("inf"), "max_cycles": 1},
            {"interval_s": float("nan"), "max_cycles": 1},
            {"interval_s": 0.0, "max_cycles": 1},
            {"interval_s": -1.0, "max_cycles": 1},
            {"interval_s": True, "max_cycles": 1},
            {"duration_s": float("nan")},
            {"duration_s": float("inf")},
            {"duration_s": 0.0},
            {"duration_s": -0.5},
            {"duration_s": True},
            {"max_cycles": 0},
            {"max_cycles": -1},
            {"max_cycles": 1.5},
            {"max_cycles": True},
        ):
            with self.subTest(run_kw=run_kw):
                with self.assertRaises(ValueError):
                    daemon.run(**run_kw)
        self.assertEqual(step_calls, 0)

    def test_direct_chroot_script_execution(self) -> None:
        script_path = str(REPO_ROOT / "deck" / "lab" / "rf_room_map.py")
        clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}

        help_proc = subprocess.run(
            [sys.executable, script_path, "--help"],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        self.assertIn("--calibration-window-s", help_proc.stdout)

        bad_proc = subprocess.run(
            [sys.executable, script_path, "--calibration-window-s", "nan", "--calibrate"],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(bad_proc.returncode, 2, bad_proc.stderr)
        self.assertIn("non-finite", bad_proc.stderr.lower())


class TestDeltaHeadingRotationAndFiniteGuards(unittest.TestCase):
    def _make_baseline(
        self,
        *,
        heading_deg: object = 180.0,
        include_ref_orientation: bool = True,
    ) -> dict:
        ref_orientation = (
            {
                "pitch_deg": 0.0,
                "roll_deg": 0.0,
                "heading_deg": heading_deg,
                "gravity_mps2": 9.81,
            }
            if include_ref_orientation
            else None
        )
        return {
            "schema_version": 1,
            "status": "CALIBRATED",
            "reason": "OK",
            "bssid_count": 2,
            "links": {
                "ap:01": {
                    "bssid": "ap:01",
                    "mean_rssi_dbm": -50.0,
                    "baseline_var": 0.25,
                    "baseline_std_dbm": 0.5,
                    "freq_mhz": 5180,
                    "band": "5 GHz",
                    "channel_width": "80 MHz",
                    "width_mhz": 80,
                    "weight": 1.62,
                    "slot_angle_deg": 0.0,
                    "sector": "SECTOR_A",
                },
                "ap:02": {
                    "bssid": "ap:02",
                    "mean_rssi_dbm": -55.0,
                    "baseline_var": 0.25,
                    "baseline_std_dbm": 0.5,
                    "freq_mhz": 2437,
                    "band": "2.4 GHz",
                    "channel_width": "20 MHz",
                    "width_mhz": 20,
                    "weight": 1.0,
                    "slot_angle_deg": 180.0,
                    "sector": "SECTOR_B",
                },
            },
            "reference_orientation": ref_orientation,
        }

    def _make_perturbed_obs(self, now: float) -> list[dict]:
        # Only ap:01 (slot_angle_deg = 0.0) is perturbed; ap:02 stays calm at baseline mean
        return [
            _make_obs(
                now - 6.0 + i * 2.0,
                [
                    {
                        "bssid": "ap:01",
                        "freq_mhz": 5180,
                        "rssi_dbm": -50.0 - delta,
                        "short_var": 4.0,
                        "z_score": -4.0,
                    },
                    {
                        "bssid": "ap:02",
                        "freq_mhz": 2437,
                        "rssi_dbm": -55.0,
                        "short_var": 0.05,
                        "z_score": 0.0,
                    },
                ],
            )
            for i, delta in enumerate([3.0, 5.0, 7.0, 6.0])
        ]

    def _make_pert_vecs(self) -> list[dict]:
        return [
            {
                "bssid": "ap:01",
                "band": "5 GHz",
                "norm_perturbation": 4.0,
                "weighted_score": 6.48,
                "active": True,
            },
            {
                "bssid": "ap:02",
                "band": "2.4 GHz",
                "norm_perturbation": 0.0,
                "weighted_score": 0.0,
                "active": False,
            },
        ]

    def test_stationary_live_and_standby_magnetometer_toggle_keeps_coordinates_stable(self) -> None:
        now = 1_750_050_000.0
        baseline = self._make_baseline(heading_deg=180.0)
        obs = self._make_perturbed_obs(now)

        standby_sensor = {
            "adapter": "sensor_probe",
            "status": "STANDBY",
            "reason": "MAGNETOMETER_DROPOUT",
            "stationary": None,
            "tilt_delta_deg": None,
            "orientation": None,
            "confidence_boost": 0.0,
        }
        live_sensor = {
            "adapter": "sensor_probe",
            "status": "LIVE",
            "reason": "STATIONARY_CONFIRMED",
            "stationary": True,
            "tilt_delta_deg": 0.0,
            "orientation": {
                "pitch_deg": 0.0,
                "roll_deg": 0.0,
                "heading_deg": 180.0,
                "gravity_mps2": 9.81,
            },
            "confidence_boost": 0.08,
        }
        live_accel_only_sensor = {
            "adapter": "sensor_probe",
            "status": "LIVE",
            "reason": "STATIONARY_CONFIRMED",
            "stationary": True,
            "tilt_delta_deg": 0.0,
            "orientation": {
                "pitch_deg": 0.0,
                "roll_deg": 0.0,
                "heading_deg": None,
                "gravity_mps2": 9.81,
            },
            "confidence_boost": 0.08,
        }

        snap_standby = rrm.infer_room_occupancy(
            obs, baseline=baseline, sensor_adapter=standby_sensor, now=now
        )
        snap_live = rrm.infer_room_occupancy(
            obs, baseline=baseline, sensor_adapter=live_sensor, now=now
        )
        snap_live_no_mag = rrm.infer_room_occupancy(
            obs, baseline=baseline, sensor_adapter=live_accel_only_sensor, now=now
        )

        for label, snap in (
            ("standby", snap_standby),
            ("live", snap_live),
            ("live_no_mag", snap_live_no_mag),
        ):
            with self.subTest(state=label):
                self.assertEqual(snap["status"], "LIVE")
                self.assertEqual(len(snap["clusters"]), 1)
                self.assertEqual(snap["clusters"][0]["azimuth_deg"], 0.0)
                self.assertEqual(snap["position_2d"], {"x": 1.0, "y": 0.0})
                self.assertEqual(snap["position_3d"], {"x": 1.0, "y": 0.0, "z_layer": None})

    def test_circular_wraparound_near_zero_and_360_uses_signed_delta(self) -> None:
        now = 1_750_050_100.0
        obs = self._make_perturbed_obs(now)
        vecs = self._make_pert_vecs()
        empty_corr = {"bssids": ["ap:01", "ap:02"], "matrix": [], "pairs": []}

        # 359.0 -> 1.0 is a +2.0 deg delta (not a 358.0 deg jump)
        base_359 = self._make_baseline(heading_deg=359.0)
        res_plus = rrm.cluster_perturbed_links(vecs, empty_corr, baseline=base_359, heading_deg=1.0)
        self.assertEqual(res_plus["clusters"][0]["azimuth_deg"], 2.0)
        self.assertAlmostEqual(res_plus["position_2d"]["x"], round(math.cos(math.radians(2.0)), 4))
        self.assertAlmostEqual(res_plus["position_2d"]["y"], round(math.sin(math.radians(2.0)), 4))

        # Verify through infer_room_occupancy as well
        sensor_plus = {
            "adapter": "sensor_probe",
            "status": "LIVE",
            "reason": "STATIONARY_CONFIRMED",
            "stationary": True,
            "tilt_delta_deg": 2.0,
            "orientation": {"pitch_deg": 0.0, "roll_deg": 0.0, "heading_deg": 1.0},
            "confidence_boost": 0.08,
        }
        snap_plus = rrm.infer_room_occupancy(
            obs, baseline=base_359, sensor_adapter=sensor_plus, now=now
        )
        self.assertEqual(snap_plus["clusters"][0]["azimuth_deg"], 2.0)
        self.assertEqual(snap_plus["position_2d"], res_plus["position_2d"])

        # 1.0 -> 359.0 is a -2.0 deg delta -> slot 0.0 wraps to 358.0 deg
        base_1 = self._make_baseline(heading_deg=1.0)
        res_minus = rrm.cluster_perturbed_links(vecs, empty_corr, baseline=base_1, heading_deg=359.0)
        self.assertEqual(res_minus["clusters"][0]["azimuth_deg"], 358.0)
        self.assertAlmostEqual(res_minus["position_2d"]["x"], round(math.cos(math.radians(358.0)), 4))
        self.assertAlmostEqual(res_minus["position_2d"]["y"], round(math.sin(math.radians(358.0)), 4))

    def test_missing_or_invalid_reference_orientation_applies_zero_rotation(self) -> None:
        now = 1_750_050_200.0
        obs = self._make_perturbed_obs(now)
        live_sensor = {
            "adapter": "sensor_probe",
            "status": "LIVE",
            "reason": "STATIONARY_CONFIRMED",
            "stationary": True,
            "tilt_delta_deg": 0.0,
            "orientation": {"pitch_deg": 0.0, "roll_deg": 0.0, "heading_deg": 180.0},
            "confidence_boost": 0.08,
        }
        standby_sensor = {
            "adapter": "sensor_probe",
            "status": "STANDBY",
            "reason": "NOT_CONFIGURED",
            "stationary": None,
            "confidence_boost": 0.0,
        }

        cases = [
            ("ref_orientation_none", self._make_baseline(include_ref_orientation=False)),
            ("ref_heading_none", self._make_baseline(heading_deg=None)),
            ("ref_heading_nan", self._make_baseline(heading_deg=float("nan"))),
            ("ref_heading_inf", self._make_baseline(heading_deg=float("inf"))),
            ("ref_heading_bool", self._make_baseline(heading_deg=True)),
            ("ref_heading_str", self._make_baseline(heading_deg="north")),
        ]
        for label, baseline in cases:
            with self.subTest(case=label):
                snap_standby = rrm.infer_room_occupancy(
                    obs, baseline=baseline, sensor_adapter=standby_sensor, now=now
                )
                snap_live = rrm.infer_room_occupancy(
                    obs, baseline=baseline, sensor_adapter=live_sensor, now=now
                )
                self.assertEqual(snap_live["clusters"][0]["azimuth_deg"], 0.0)
                self.assertEqual(snap_live["position_2d"], {"x": 1.0, "y": 0.0})
                self.assertEqual(snap_live["position_2d"], snap_standby["position_2d"])
                self.assertEqual(snap_live["position_3d"], snap_standby["position_3d"])
                self.assertEqual(
                    snap_live["clusters"][0]["azimuth_deg"],
                    snap_standby["clusters"][0]["azimuth_deg"],
                )

    def test_non_finite_or_invalid_heading_deg_produces_finite_unrotated_coordinates(self) -> None:
        baseline = self._make_baseline(heading_deg=180.0)
        vecs = self._make_pert_vecs()
        empty_corr = {"bssids": ["ap:01", "ap:02"], "matrix": [], "pairs": []}
        unrotated = rrm.cluster_perturbed_links(vecs, empty_corr, baseline=baseline, heading_deg=None)
        self.assertEqual(unrotated["clusters"][0]["azimuth_deg"], 0.0)
        self.assertEqual(unrotated["position_2d"], {"x": 1.0, "y": 0.0})

        bad_headings = (
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
            "bad-heading",
        )
        for bad_heading in bad_headings:
            with self.subTest(heading_deg=bad_heading):
                res = rrm.cluster_perturbed_links(
                    vecs,
                    empty_corr,
                    baseline=baseline,
                    heading_deg=bad_heading,  # type: ignore[arg-type]
                )
                az = res["clusters"][0]["azimuth_deg"]
                pos_2d = res["position_2d"]
                pos_3d = res["position_3d"]
                self.assertTrue(math.isfinite(az))
                self.assertTrue(math.isfinite(pos_2d["x"]))
                self.assertTrue(math.isfinite(pos_2d["y"]))
                self.assertTrue(math.isfinite(pos_3d["x"]))
                self.assertTrue(math.isfinite(pos_3d["y"]))
                self.assertEqual(az, unrotated["clusters"][0]["azimuth_deg"])
                self.assertEqual(pos_2d, unrotated["position_2d"])
                self.assertEqual(pos_3d, unrotated["position_3d"])

    def test_device_orientation_shifted_gate_remains_standby(self) -> None:
        now = 1_750_050_300.0
        baseline = self._make_baseline(heading_deg=180.0)
        obs = self._make_perturbed_obs(now)
        shifted_sensor = {
            "adapter": "sensor_probe",
            "status": "LIVE",
            "reason": "DEVICE_ORIENTATION_SHIFTED",
            "stationary": False,
            "tilt_delta_deg": 25.0,
            "orientation": {"pitch_deg": 25.0, "roll_deg": 0.0, "heading_deg": 180.0},
            "confidence_boost": -0.25,
        }
        snap = rrm.infer_room_occupancy(
            obs, baseline=baseline, sensor_adapter=shifted_sensor, now=now
        )
        self.assertEqual(snap["status"], "STANDBY")
        self.assertEqual(snap["reason"], "DEVICE_ORIENTATION_SHIFTED")
        self.assertIsNone(snap["position_2d"])
        self.assertIsNone(snap["position_3d"])


class TestDaemonHeartbeatPollingAndSlidingBuffer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="rf_room_map_poll_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_daemon(
        self,
        *,
        motion_events: str,
        motion_state: str,
        baseline_file: str,
        room_state: str,
        room_events: str,
        wall_time_fn,
        sleep_fn,
        window_s: float = 30.0,
    ) -> rrm.RfRoomMapDaemon:
        missing = os.path.join(self.tmpdir, "missing")
        return rrm.RfRoomMapDaemon(
            motion_events_path=motion_events,
            motion_state_path=motion_state,
            phy_db_path=missing,
            phy_jsonl_path=missing,
            lte_dir=missing,
            lte_state_path=missing,
            rtl_dir=missing,
            sensor_state_path=missing,
            sensor_jsonl_path=missing,
            baseline_path=baseline_file,
            state_path=room_state,
            events_writer=runtime.RotatingJsonlWriter(room_events, max_total_bytes=65536),
            window_s=window_s,
            wall_time_fn=wall_time_fn,
            sleep_fn=sleep_fn,
        )

    def test_run_calibration_polls_live_wifi_motion_lab_transitions_only_heartbeats(self) -> None:
        motion_state = os.path.join(self.tmpdir, "wifi_motion_state.json")
        motion_events = os.path.join(self.tmpdir, "wifi_motion_events.jsonl")
        baseline_file = os.path.join(self.tmpdir, "room_baseline.json")
        room_state = os.path.join(self.tmpdir, "room_map_state.json")
        room_events = os.path.join(self.tmpdir, "room_map_events.jsonl")

        base_wall = 1_750_060_000.0
        clock = {"mono": 100.0, "wall": base_wall}
        scan_idx = {"n": 0}
        deltas = [-0.2, 0.1, 0.25, -0.15, 0.2, -0.1]

        class _SteadyHeartbeatSampler:
            def __init__(self) -> None:
                self._last_scan_mono = None
                self._cached = None

            def sample(self):
                now_m = clock["mono"]
                fresh = self._last_scan_mono is None or (now_m - self._last_scan_mono) >= 3.0
                if fresh:
                    self._last_scan_mono = now_m
                    d = deltas[scan_idx["n"] % len(deltas)]
                    scan_idx["n"] += 1
                    self._cached = [
                        {"bssid": "aa:00:00:00:00:01", "freq": 5180, "rssi_dbm": -52.0 + d},
                        {"bssid": "aa:00:00:00:00:02", "freq": 2437, "rssi_dbm": -58.0 + d * 0.8},
                    ]
                return {
                    "source": "scan_results",
                    "sensing_mode": "unassociated_scan",
                    "scan_fresh": fresh,
                    "ambient_bssids": list(self._cached),
                }, None

            def close(self):
                pass

        motion_daemon = wml.WifiMotionLabDaemon(
            sampler=_SteadyHeartbeatSampler(),  # type: ignore[arg-type]
            detector=wml.MotionDetector(wml.DetectorConfig(window_s=30.0, ambient_warmup_samples=3)),
            state_path=motion_state,
            events_writer=runtime.RotatingJsonlWriter(motion_events, max_total_bytes=65536),
            poll_hz=2.0,
            log_samples=False,
            state_heartbeat_s=3.0,
            monotonic_fn=lambda: clock["mono"],
            wall_time_fn=lambda: clock["wall"],
            sleep_fn=lambda _s: None,
        )

        # Complete warmup so exactly 1 live STILL state heartbeat is present before calibration starts
        for _ in range(13):
            motion_daemon.step()
            clock["mono"] += 0.5
            clock["wall"] += 0.5
        motion_daemon.step()
        initial_obs, initial_reason = rrm.read_wifi_motion_observations(
            events_path=motion_events,
            state_path=motion_state,
            window_s=30.0,
            now=clock["wall"],
        )
        self.assertEqual(initial_reason, "OK")
        self.assertLess(len(initial_obs), 3)

        cal_start = clock["wall"]
        sleeps: list[float] = []

        def _advance_and_drive(dt: float) -> None:
            sleeps.append(dt)
            steps = max(1, int(round(dt / 0.5)))
            sub_dt = dt / steps
            for _ in range(steps):
                clock["mono"] += sub_dt
                clock["wall"] += sub_dt
                motion_daemon.step()

        room_daemon = self._make_daemon(
            motion_events=motion_events,
            motion_state=motion_state,
            baseline_file=baseline_file,
            room_state=room_state,
            room_events=room_events,
            wall_time_fn=lambda: clock["wall"],
            sleep_fn=_advance_and_drive,
        )

        baseline = room_daemon.run_calibration(calibration_window_s=30.0, min_samples=3)
        self.assertEqual(baseline["status"], "CALIBRATED")
        self.assertEqual(baseline["reason"], "OK")
        self.assertEqual(baseline["bssid_count"], 2)
        for link in baseline["links"].values():
            self.assertGreaterEqual(link["sample_count"], 3)
        # Stopped early before exhausting the full 30.0s window
        self.assertGreater(len(sleeps), 0)
        self.assertLess(clock["wall"] - cal_start, 15.0)
        # Persisted on disk and zero per-sample JSONL writes
        loaded = rrm.load_room_baseline(baseline_file)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded["status"], "CALIBRATED")
        events = wml.read_motion_events(motion_events, limit=200)
        self.assertTrue(all(ev.get("event") == "state_transition" for ev in events))

    def test_run_calibration_polls_single_snapshot_state_file_and_stops_early(self) -> None:
        motion_state = os.path.join(self.tmpdir, "wifi_motion_state.json")
        motion_events = os.path.join(self.tmpdir, "missing_events.jsonl")
        baseline_file = os.path.join(self.tmpdir, "room_baseline.json")
        room_state = os.path.join(self.tmpdir, "room_map_state.json")
        room_events = os.path.join(self.tmpdir, "room_map_events.jsonl")

        base_wall = 1_750_061_000.0
        clock = {"wall": base_wall}
        last_hb = {"wall": base_wall}
        hb_idx = {"n": 0}
        rssi_seq = [(-51.0, -59.0), (-51.4, -59.3), (-50.8, -58.8), (-51.2, -59.1)]

        def _write_single_snapshot(ts: float) -> None:
            r1, r2 = rssi_seq[hb_idx["n"] % len(rssi_seq)]
            hb_idx["n"] += 1
            runtime.write_json_atomic(
                motion_state,
                {
                    "ts": runtime.utc_iso(ts),
                    "ts_epoch": round(ts, 3),
                    "state": "STILL",
                    "reason": "OK",
                    "warmup_complete": True,
                    "sensing_mode": "unassociated_scan",
                    "bssid_vectors": [
                        {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": r1},
                        {"bssid": "aa:00:00:00:00:02", "freq_mhz": 2437, "rssi_dbm": r2},
                    ],
                },
            )

        _write_single_snapshot(base_wall)
        sleeps: list[float] = []

        def _fake_sleep(dt: float) -> None:
            sleeps.append(dt)
            clock["wall"] += dt
            if (clock["wall"] - last_hb["wall"]) >= 3.0 - 1e-9:
                last_hb["wall"] = clock["wall"]
                _write_single_snapshot(clock["wall"])

        room_daemon = self._make_daemon(
            motion_events=motion_events,
            motion_state=motion_state,
            baseline_file=baseline_file,
            room_state=room_state,
            room_events=room_events,
            wall_time_fn=lambda: clock["wall"],
            sleep_fn=_fake_sleep,
        )

        baseline = room_daemon.run_calibration(calibration_window_s=30.0, min_samples=3)
        self.assertEqual(baseline["status"], "CALIBRATED")
        self.assertEqual(baseline["reason"], "OK")
        self.assertEqual(baseline["bssid_count"], 2)
        self.assertEqual(baseline["links"]["aa:00:00:00:00:01"]["sample_count"], 3)
        self.assertEqual(baseline["links"]["aa:00:00:00:00:02"]["sample_count"], 3)
        # 3 heartbeats at t=0, t=3, t=6 -> stops early at 6.0s instead of waiting 30.0s
        self.assertAlmostEqual(clock["wall"] - base_wall, 6.0, places=3)
        self.assertEqual(len(sleeps), 6)

    def test_run_calibration_does_not_double_count_unchanged_ts_epoch(self) -> None:
        motion_state = os.path.join(self.tmpdir, "wifi_motion_state.json")
        motion_events = os.path.join(self.tmpdir, "missing_events.jsonl")
        baseline_file = os.path.join(self.tmpdir, "room_baseline.json")
        room_state = os.path.join(self.tmpdir, "room_map_state.json")
        room_events = os.path.join(self.tmpdir, "room_map_events.jsonl")

        base_wall = 1_750_062_000.0
        clock = {"wall": base_wall}
        runtime.write_json_atomic(
            motion_state,
            {
                "ts": runtime.utc_iso(base_wall),
                "ts_epoch": round(base_wall, 3),
                "state": "STILL",
                "reason": "OK",
                "warmup_complete": True,
                "sensing_mode": "unassociated_scan",
                "bssid_vectors": [
                    {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -52.0},
                    {"bssid": "aa:00:00:00:00:02", "freq_mhz": 2437, "rssi_dbm": -58.0},
                ],
            },
        )

        sleeps: list[float] = []

        def _fake_sleep(dt: float) -> None:
            sleeps.append(dt)
            clock["wall"] += dt

        room_daemon = self._make_daemon(
            motion_events=motion_events,
            motion_state=motion_state,
            baseline_file=baseline_file,
            room_state=room_state,
            room_events=room_events,
            wall_time_fn=lambda: clock["wall"],
            sleep_fn=_fake_sleep,
        )

        baseline = room_daemon.run_calibration(calibration_window_s=30.0, min_samples=3)
        self.assertEqual(baseline["status"], "STANDBY")
        self.assertEqual(baseline["reason"], "INSUFFICIENT_CALIBRATION_SAMPLES")
        self.assertEqual(baseline["bssid_count"], 0)
        self.assertEqual(baseline["links"], {})
        self.assertAlmostEqual(clock["wall"] - base_wall, 30.0, places=3)
        self.assertEqual(len(sleeps), 30)

    def test_run_calibration_stops_early_on_request_stop(self) -> None:
        motion_state = os.path.join(self.tmpdir, "wifi_motion_state.json")
        motion_events = os.path.join(self.tmpdir, "missing_events.jsonl")
        baseline_file = os.path.join(self.tmpdir, "room_baseline.json")
        room_state = os.path.join(self.tmpdir, "room_map_state.json")
        room_events = os.path.join(self.tmpdir, "room_map_events.jsonl")

        base_wall = 1_750_063_000.0
        clock = {"wall": base_wall}
        sleeps: list[float] = []
        daemon_box: list[rrm.RfRoomMapDaemon] = []

        def _fake_sleep(dt: float) -> None:
            sleeps.append(dt)
            clock["wall"] += dt
            if len(sleeps) >= 2:
                daemon_box[0].request_stop()

        room_daemon = self._make_daemon(
            motion_events=motion_events,
            motion_state=motion_state,
            baseline_file=baseline_file,
            room_state=room_state,
            room_events=room_events,
            wall_time_fn=lambda: clock["wall"],
            sleep_fn=_fake_sleep,
        )
        daemon_box.append(room_daemon)

        baseline = room_daemon.run_calibration(calibration_window_s=30.0, min_samples=3)
        self.assertEqual(baseline["status"], "STANDBY")
        self.assertEqual(baseline["reason"], "INSUFFICIENT_CALIBRATION_SAMPLES")
        self.assertEqual(len(sleeps), 2)
        self.assertAlmostEqual(clock["wall"] - base_wall, 2.0, places=3)

    def test_run_calibration_clears_buffer_on_upstream_warmup_reset(self) -> None:
        motion_state = os.path.join(self.tmpdir, "wifi_motion_state.json")
        motion_events = os.path.join(self.tmpdir, "missing_events.jsonl")
        baseline_file = os.path.join(self.tmpdir, "room_baseline.json")
        room_state = os.path.join(self.tmpdir, "room_map_state.json")
        room_events = os.path.join(self.tmpdir, "room_map_events.jsonl")

        base_wall = 1_750_064_000.0
        clock = {"wall": base_wall}
        frames = [
            ("STILL", "OK", True, -40.0),
            ("STANDBY", "AP_ROAM_WARMUP", False, -40.0),
            ("STILL", "OK", True, -60.0),
            ("STILL", "OK", True, -61.0),
            ("STILL", "OK", True, -59.0),
        ]
        idx = {"n": 0}

        def _write_frame(ts: float, frame_i: int) -> None:
            state, reason, warmup_done, rssi = frames[min(frame_i, len(frames) - 1)]
            runtime.write_json_atomic(
                motion_state,
                {
                    "ts": runtime.utc_iso(ts),
                    "ts_epoch": round(ts, 3),
                    "state": state,
                    "reason": reason,
                    "warmup_complete": warmup_done,
                    "bssid_vectors": [
                        {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": rssi},
                    ],
                },
            )

        _write_frame(base_wall, 0)

        def _fake_sleep(dt: float) -> None:
            clock["wall"] += dt
            idx["n"] += 1
            _write_frame(clock["wall"], idx["n"])

        room_daemon = self._make_daemon(
            motion_events=motion_events,
            motion_state=motion_state,
            baseline_file=baseline_file,
            room_state=room_state,
            room_events=room_events,
            wall_time_fn=lambda: clock["wall"],
            sleep_fn=_fake_sleep,
        )

        baseline = room_daemon.run_calibration(calibration_window_s=30.0, min_samples=3)
        self.assertEqual(baseline["status"], "CALIBRATED")
        link = baseline["links"]["aa:00:00:00:00:01"]
        self.assertEqual(link["sample_count"], 3)
        # Pre-reset -40.0 dBm sample must not contaminate post-reset mean (-60.0 dBm)
        self.assertAlmostEqual(link["mean_rssi_dbm"], -60.0, places=2)

    def test_step_accumulates_sliding_buffer_across_heartbeats_and_prunes_old_samples(self) -> None:
        motion_state = os.path.join(self.tmpdir, "wifi_motion_state.json")
        motion_events = os.path.join(self.tmpdir, "missing_events.jsonl")
        baseline_file = os.path.join(self.tmpdir, "room_baseline.json")
        room_state = os.path.join(self.tmpdir, "room_map_state.json")
        room_events = os.path.join(self.tmpdir, "room_map_events.jsonl")

        base_wall = 1_750_065_000.0
        clock = {"wall": base_wall}

        def _write_hb(ts: float, r1: float, r2: float) -> None:
            runtime.write_json_atomic(
                motion_state,
                {
                    "ts": runtime.utc_iso(ts),
                    "ts_epoch": round(ts, 3),
                    "state": "STILL",
                    "reason": "OK",
                    "warmup_complete": True,
                    "sensing_mode": "unassociated_scan",
                    "bssid_vectors": [
                        {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": r1},
                        {"bssid": "aa:00:00:00:00:02", "freq_mhz": 2437, "rssi_dbm": r2},
                    ],
                },
            )

        room_daemon = self._make_daemon(
            motion_events=motion_events,
            motion_state=motion_state,
            baseline_file=baseline_file,
            room_state=room_state,
            room_events=room_events,
            wall_time_fn=lambda: clock["wall"],
            sleep_fn=lambda _s: None,
            window_s=30.0,
        )

        # Heartbeat 1 at t=0.0
        _write_hb(base_wall, -50.0, -56.0)
        snap1 = room_daemon.step()
        self.assertEqual(snap1["status"], "LIVE")
        self.assertEqual(snap1["correlation_matrix"]["pairs"][0]["overlap"], 1)
        self.assertEqual(snap1["correlation_matrix"]["pairs"][0]["corr"], 0.0)

        # Repeat read at t=1.0 with unchanged ts_epoch=0.0 -> must NOT double-count
        clock["wall"] = base_wall + 1.0
        snap1_dup = room_daemon.step()
        self.assertEqual(snap1_dup["correlation_matrix"]["pairs"][0]["overlap"], 1)
        self.assertEqual(len(room_daemon._obs_buffer), 1)

        # Heartbeat 2 at t=3.0
        clock["wall"] = base_wall + 3.0
        _write_hb(clock["wall"], -52.0, -58.0)
        snap2 = room_daemon.step()
        self.assertEqual(snap2["correlation_matrix"]["pairs"][0]["overlap"], 2)

        # Heartbeat 3 at t=6.0 -> overlap == 3 and valid positive correlation
        clock["wall"] = base_wall + 6.0
        _write_hb(clock["wall"], -55.0, -61.0)
        snap3 = room_daemon.step()
        pair3 = snap3["correlation_matrix"]["pairs"][0]
        self.assertEqual(pair3["overlap"], 3)
        self.assertGreater(pair3["corr"], 0.99)
        self.assertEqual(len(room_daemon._obs_buffer), 3)

        # Advance past window_s (30.0s): t=37.0 -> cutoff=7.0 prunes t=0, 3, 6
        clock["wall"] = base_wall + 37.0
        _write_hb(clock["wall"], -51.0, -57.0)
        snap_pruned = room_daemon.step()
        self.assertEqual(len(room_daemon._obs_buffer), 1)
        self.assertEqual(snap_pruned["correlation_matrix"]["pairs"][0]["overlap"], 1)

    def test_step_clears_buffer_on_upstream_standby(self) -> None:
        motion_state = os.path.join(self.tmpdir, "wifi_motion_state.json")
        motion_events = os.path.join(self.tmpdir, "missing_events.jsonl")
        baseline_file = os.path.join(self.tmpdir, "room_baseline.json")
        room_state = os.path.join(self.tmpdir, "room_map_state.json")
        room_events = os.path.join(self.tmpdir, "room_map_events.jsonl")

        base_wall = 1_750_066_000.0
        clock = {"wall": base_wall}
        room_daemon = self._make_daemon(
            motion_events=motion_events,
            motion_state=motion_state,
            baseline_file=baseline_file,
            room_state=room_state,
            room_events=room_events,
            wall_time_fn=lambda: clock["wall"],
            sleep_fn=lambda _s: None,
            window_s=30.0,
        )

        for i in range(3):
            clock["wall"] = base_wall + i * 3.0
            runtime.write_json_atomic(
                motion_state,
                {
                    "ts": runtime.utc_iso(clock["wall"]),
                    "ts_epoch": round(clock["wall"], 3),
                    "state": "STILL",
                    "reason": "OK",
                    "warmup_complete": True,
                    "bssid_vectors": [
                        {"bssid": "aa:00:00:00:00:01", "freq_mhz": 5180, "rssi_dbm": -50.0 - i},
                        {"bssid": "aa:00:00:00:00:02", "freq_mhz": 2437, "rssi_dbm": -56.0 - i},
                    ],
                },
            )
            room_daemon.step()
        self.assertEqual(len(room_daemon._obs_buffer), 3)

        # Upstream enters STANDBY -> buffer must clear and step() must report STANDBY
        clock["wall"] = base_wall + 9.0
        runtime.write_json_atomic(
            motion_state,
            {
                "ts": runtime.utc_iso(clock["wall"]),
                "ts_epoch": round(clock["wall"], 3),
                "state": "STANDBY",
                "reason": "WIFI_DISCONNECTED",
                "bssid_vectors": [],
            },
        )
        standby_snap = room_daemon.step()
        self.assertEqual(standby_snap["status"], "STANDBY")
        self.assertEqual(standby_snap["reason"], "WIFI_MOTION_STANDBY")
        self.assertEqual(len(room_daemon._obs_buffer), 0)

    def test_run_calibration_rejects_invalid_poll_interval(self) -> None:
        missing = os.path.join(self.tmpdir, "missing")
        room_daemon = self._make_daemon(
            motion_events=missing,
            motion_state=missing,
            baseline_file=os.path.join(self.tmpdir, "room_baseline.json"),
            room_state=os.path.join(self.tmpdir, "room_map_state.json"),
            room_events=os.path.join(self.tmpdir, "room_map_events.jsonl"),
            wall_time_fn=lambda: 1_750_067_000.0,
            sleep_fn=lambda _s: None,
        )
        for bad_poll in (0.0, -1.0, float("nan"), float("inf")):
            with self.subTest(poll_interval_s=bad_poll):
                with self.assertRaises(ValueError):
                    room_daemon.run_calibration(poll_interval_s=bad_poll)


if __name__ == "__main__":
    unittest.main()
