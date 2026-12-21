#!/usr/bin/env python3
"""Unit and integration tests for retired rf_room_map.py wrapper, rfmap adapters, and wifi_motion_lab bssid_vectors."""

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
from deck.lab.rfmap import (
    DEFAULT_OUT_DIR,
    REASON_TILT_GUARD,
    STATE_OCCUPIED,
    STATE_STANDBY,
)
from deck.lab.rfmap import adapters as rfmap_adapters
from deck.lab.rfmap import calibrate as rfmap_calibrate
from deck.lab.rfmap import worker as rfmap_worker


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


class TestRfRoomMapDeprecationAndUnifiedFlow(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="rf_room_map_dep_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_rf_room_map_cli_is_retired_deprecation_wrapper(self) -> None:
        # --help exits 0 under chroot-style execution (no PYTHONPATH)
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        help_proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "deck" / "lab" / "rf_room_map.py"), "--help"],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
            check=False,
        )
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        self.assertIn("DEPRECATED", help_proc.stdout)

        # Invoking --once --json returns deprecation payload and writes no runtime files
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rrm.main(["--once", "--json"])
        self.assertEqual(rc, 2)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "DEPRECATED")
        self.assertEqual(payload["reason"], "RF_ROOM_MAP_RETIRED")
        self.assertEqual(payload["replacements"]["worker"], "deck/lab/rfmap/worker.py")
        self.assertEqual(payload["replacements"]["calibrate"], "deck/lab/rfmap/calibrate.py")
        self.assertEqual(payload["runtime_dir"], str(DEFAULT_OUT_DIR))

        # Re-exported adapters point directly to deck.lab.rfmap.adapters
        self.assertIs(rrm.classify_band, rfmap_adapters.classify_band)
        self.assertIs(rrm.parse_channel_width_mhz, rfmap_adapters.parse_channel_width_mhz)
        self.assertIs(rrm.compute_link_weight, rfmap_adapters.compute_link_weight)
        self.assertIs(rrm.read_wifi_motion_observations, rfmap_adapters.read_wifi_motion_observations)
        self.assertIs(rrm.read_wifi_phy_metadata, rfmap_adapters.read_wifi_phy_metadata)
        self.assertIs(rrm.read_lte_phy_adapter, rfmap_adapters.read_lte_phy_adapter)
        self.assertIs(rrm.read_rtl_sdr_adapter, rfmap_adapters.read_rtl_sdr_adapter)
        self.assertIs(rrm.read_sensor_orientation_adapter, rfmap_adapters.read_sensor_orientation_adapter)

    def test_end_to_end_motion_daemon_to_rfmap_calibration_and_inference(self) -> None:
        motion_state = os.path.join(self.tmpdir, "wifi_motion_state.json")
        motion_events = os.path.join(self.tmpdir, "wifi_motion_events.jsonl")
        phy_db = os.path.join(self.tmpdir, "wifi_phy.db")
        sensor_state = os.path.join(self.tmpdir, "sensor_state.json")
        rfmap_out = Path(self.tmpdir) / "rfmap"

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

        # Feed WifiMotionLabDaemon stationary frames, then living_room perturbation frames
        frames = [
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
            # Perturbation in living_room
            [
                {"bssid": "aa:00:00:00:00:01", "freq": 5180, "rssi_dbm": -60.0},
                {"bssid": "aa:00:00:00:00:02", "freq": 2437, "rssi_dbm": -58.0},
            ],
            [
                {"bssid": "aa:00:00:00:00:01", "freq": 5180, "rssi_dbm": -62.0},
                {"bssid": "aa:00:00:00:00:02", "freq": 2437, "rssi_dbm": -58.0},
            ],
            [
                {"bssid": "aa:00:00:00:00:01", "freq": 5180, "rssi_dbm": -61.0},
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

        # 1. Step 4 quiet frames and calibrate quiet baseline + orientation
        for _ in range(4):
            motion_daemon.step()

        runtime.write_json_atomic(
            sensor_state,
            {"ts": now_box[0], "orientation": {"pitch_deg": 0.5, "roll_deg": -0.2, "heading_deg": 90.0}},
        )
        quiet_frames = rfmap_calibrate.collect_live_wifi_motion_frames(
            events_path=motion_events,
            state_path=motion_state,
            window_s=60.0,
            now=now_box[0],
        )
        sensor_ad = rfmap_adapters.read_sensor_orientation_adapter(
            state_file=sensor_state, jsonl_file=None, now=now_box[0]
        )
        cal_q = rfmap_calibrate.run_calibration(
            mode="quiet",
            calibration_path=rfmap_out / "room_calibration.json",
            frames=quiet_frames,
            baseline_orientation=sensor_ad["orientation"],
        )
        self.assertEqual(cal_q["status"], "OK")
        self.assertTrue(cal_q["baseline_orientation_recorded"])

        # 2. Step 3 perturbed frames, calibrate living_room, and run rfmap worker
        t_before_room = now_box[0]
        for _ in range(3):
            motion_daemon.step()

        obs_room, reason = rfmap_adapters.read_wifi_motion_observations(
            events_path=motion_events,
            state_path=motion_state,
            window_s=now_box[0] - t_before_room,
            now=now_box[0],
        )
        self.assertEqual(reason, "OK")
        room_frames = rfmap_adapters.motion_observations_to_calibration_frames(obs_room)
        cal_r = rfmap_calibrate.run_calibration(
            mode="room",
            calibration_path=rfmap_out / "room_calibration.json",
            frames=room_frames,
            room_id="living_room",
        )
        self.assertEqual(cal_r["status"], "OK")

        phy_meta, phy_status = rfmap_adapters.read_wifi_phy_metadata(
            db_path=phy_db, jsonl_path=None
        )
        self.assertEqual(phy_status, "LIVE")
        live_obs, sample_ts = rfmap_adapters.motion_observations_to_live_snapshot(
            obs_room, phy_metadata=phy_meta
        )
        worker = rfmap_worker.RfmapInferenceWorker(out_dir=rfmap_out)
        snap = worker.run_once(
            live_obs,
            sample_ts=sample_ts,
            now=now_box[0],
            phy_metadata=phy_meta,
            sensor_adapter=rfmap_adapters.read_sensor_orientation_adapter(
                state_file=sensor_state,
                jsonl_file=None,
                baseline_orientation=worker.read_baseline_orientation(),
                now=now_box[0],
            ),
        )
        self.assertEqual(snap["overall_state"], STATE_OCCUPIED)
        self.assertEqual(snap["active_room"], "living_room")
        self.assertTrue((rfmap_out / "occupancy_state.json").is_file())

        # 3. Tilt tablet > 8 deg -> rfmap worker transitions to STANDBY (DEVICE_ORIENTATION_SHIFTED)
        runtime.write_json_atomic(
            sensor_state,
            {"ts": now_box[0], "orientation": {"pitch_deg": 25.0, "roll_deg": -0.2, "heading_deg": 90.0}},
        )
        tilted_snap = worker.run_once(
            live_obs,
            sample_ts=sample_ts,
            now=now_box[0],
            phy_metadata=phy_meta,
            sensor_adapter=rfmap_adapters.read_sensor_orientation_adapter(
                state_file=sensor_state,
                jsonl_file=None,
                baseline_orientation=worker.read_baseline_orientation(),
                now=now_box[0],
            ),
        )
        self.assertEqual(tilted_snap["overall_state"], STATE_STANDBY)
        self.assertEqual(tilted_snap["reason"], REASON_TILT_GUARD)


if __name__ == "__main__":
    unittest.main()
