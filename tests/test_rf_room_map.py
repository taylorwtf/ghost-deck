#!/usr/bin/env python3
"""Unit and integration tests for deck/lab/rf_room_map.py and wifi_motion_lab bssid_vectors."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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

        phy_meta, phy_status = rrm.read_wifi_phy_metadata(db_path=phy_db, jsonl_path=None)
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
                    json.dumps({"ts": runtime.utc_iso(now - 8 + idx), "mode": "ism433", "rssi": rssi}) + "\n"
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

        # Tablet tilted/moved relative to baseline orientation -> dampens confidence
        imu_moved = rrm.read_sensor_orientation_adapter(
            state_file=sensor_state,
            jsonl_file=None,
            baseline_orientation={"pitch_deg": 35.0, "roll_deg": 0.0, "heading_deg": 90.0},
            now=now,
        )
        self.assertEqual(imu_moved["status"], "LIVE")
        self.assertFalse(imu_moved["stationary"])
        snap_moved = rrm.infer_room_occupancy(obs, sensor_adapter=imu_moved, now=now)
        self.assertEqual(snap_moved["reason"], "DEVICE_ORIENTATION_SHIFTED")
        self.assertLess(snap_moved["confidence"], snap_wifi_only["confidence"])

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

        # Feed WifiMotionLabDaemon stationary readings, calibrate, then feed localized fading
        frames = [
            # 4 stationary empty-room frames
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
        # Step 4 stationary frames -> calibrate
        for _ in range(4):
            motion_daemon.step()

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
        cal = room_daemon.run_calibration(calibration_window_s=60.0, min_samples=3)
        self.assertEqual(cal["status"], "CALIBRATED")
        self.assertEqual(cal["bssid_count"], 2)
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


if __name__ == "__main__":
    unittest.main()
