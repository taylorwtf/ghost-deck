#!/usr/bin/env python3
"""Unit and integration tests for deck/lab/optical_probe/."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab import optical_probe, runtime
from deck.lab.optical_probe import (
    DEFAULT_CAPABILITY_REPORT,
    DEFAULT_LOCK_FILE,
    DEFAULT_RUNTIME_DIR,
    DEFAULT_SAMPLES_JSONL,
    DEFAULT_STATE_FILE,
    DEFAULT_WITNESS_JSONL,
    ENV_OPT_IN,
    OWNERSHIP_ANDROID_DAEMON_LOCKED,
    OWNERSHIP_DIRECT_V4L2,
    OWNERSHIP_NO_CAMERA_NODES,
    OWNERSHIP_PERMISSION_DENIED,
    REASON_BRIDGE_INVALID,
    REASON_BRIDGE_MISSING,
    REASON_BRIDGE_STALE,
    REASON_DAEMON_LOCKED,
    REASON_LOCK_CONTENDED,
    REASON_NO_BACKEND,
    REASON_NO_CAMERA_NODES,
    REASON_OPT_IN_REQUIRED,
    REASON_PERMISSION_DENIED,
    STATUS_LIVE,
    STATUS_READY,
    STATUS_STANDBY,
    TARGET_ALERT_RULES,
    backends,
    correlator,
    metrics,
    probe,
    verify,
    witness,
)


class TestStageACapabilityProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="optical_probe_stage_a_")
        self.dev_root = os.path.join(self.tmpdir, "dev")
        self.sys_root = os.path.join(self.tmpdir, "sys")
        self.proc_root = os.path.join(self.tmpdir, "proc")
        os.makedirs(self.dev_root, exist_ok=True)
        os.makedirs(self.sys_root, exist_ok=True)
        os.makedirs(self.proc_root, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_missing_hardware_reports_explicit_standby_and_unverified_assumptions(self) -> None:
        def fake_dumpsys(_cmd):
            return (127, "", "dumpsys: not found")

        report = probe.run_stage_a_probe(
            dev_root=self.dev_root,
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dumpsys_runner=fake_dumpsys,
        )
        self.assertEqual(report["stage"], "A")
        self.assertEqual(report["status"], STATUS_STANDBY)
        self.assertEqual(report["reason"], REASON_NO_CAMERA_NODES)
        self.assertEqual(report["ownership"]["ownership_class"], OWNERSHIP_NO_CAMERA_NODES)
        self.assertEqual(report["ownership"]["recommended_backend"], "none")
        self.assertFalse(report["ownership"]["on_device_verified"])
        self.assertGreaterEqual(len(report["unverified_on_device_assumptions"]), 3)
        self.assertEqual(report["dev_video"], [])
        self.assertEqual(report["dev_media"], [])
        self.assertEqual(report["sysfs_video4linux"], [])
        self.assertEqual(report["sysfs_leds"], [])

    def test_android_daemon_locked_recommends_camera2_bridge_and_discovers_leds(self) -> None:
        # Populate /sys/class/video4linux/video0 (msm_camera)
        v4l_dir = os.path.join(self.sys_root, "class", "video4linux", "video0")
        os.makedirs(v4l_dir, exist_ok=True)
        with open(os.path.join(v4l_dir, "name"), "w", encoding="utf-8") as fh:
            fh.write("msm_camera_config\n")
        with open(os.path.join(v4l_dir, "index"), "w", encoding="utf-8") as fh:
            fh.write("0\n")
        with open(os.path.join(v4l_dir, "dev"), "w", encoding="utf-8") as fh:
            fh.write("81:0\n")

        # Populate /sys/class/leds/led:torch_0
        led_dir = os.path.join(self.sys_root, "class", "leds", "led:torch_0")
        os.makedirs(led_dir, exist_ok=True)
        with open(os.path.join(led_dir, "brightness"), "w", encoding="utf-8") as fh:
            fh.write("0\n")
        with open(os.path.join(led_dir, "max_brightness"), "w", encoding="utf-8") as fh:
            fh.write("255\n")
        with open(os.path.join(led_dir, "trigger"), "w", encoding="utf-8") as fh:
            fh.write("[none] torch0_trigger\n")

        # Populate /proc/412 for mm-qcamera-daemon
        pdir = os.path.join(self.proc_root, "412")
        os.makedirs(pdir, exist_ok=True)
        with open(os.path.join(pdir, "comm"), "w", encoding="utf-8") as fh:
            fh.write("mm-qcamera-daemon\n")
        with open(os.path.join(pdir, "cmdline"), "w", encoding="utf-8") as fh:
            fh.write("/vendor/bin/mm-qcamera-daemon\x00")

        # Populate /dev/media0
        open(os.path.join(self.dev_root, "media0"), "wb").close()

        def fake_dumpsys(_cmd):
            return (
                0,
                "Number of camera devices: 2\n"
                "Camera module: QCamera HAL (msm_camera)\n"
                "Device 0 is open by Client for camera 0\n",
                "",
            )

        report = probe.run_stage_a_probe(
            dev_root=self.dev_root,
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dumpsys_runner=fake_dumpsys,
        )
        self.assertEqual(report["status"], STATUS_STANDBY)
        self.assertEqual(report["reason"], REASON_DAEMON_LOCKED)
        self.assertEqual(
            report["ownership"]["ownership_class"], OWNERSHIP_ANDROID_DAEMON_LOCKED
        )
        self.assertEqual(report["ownership"]["recommended_backend"], "camera2_bridge")
        self.assertTrue(report["ownership"]["msm_camera_detected"])
        self.assertTrue(report["ownership"]["qcamera_daemon_detected"])
        self.assertEqual(len(report["dev_media"]), 1)
        self.assertEqual(len(report["sysfs_video4linux"]), 1)
        self.assertEqual(report["sysfs_video4linux"][0]["name"], "msm_camera_config")
        self.assertEqual(len(report["sysfs_leds"]), 1)
        self.assertTrue(report["sysfs_leds"][0]["is_camera_flash_candidate"])
        self.assertEqual(
            report["dumpsys_media_camera"]["parsed"]["camera_device_count"], 2
        )

    def test_classify_direct_v4l2_and_permission_denied(self) -> None:
        direct = probe.classify_camera_ownership(
            video_nodes=[
                {
                    "path": "/dev/video0",
                    "open_ok": True,
                    "open_error": None,
                    "v4l2_caps": {"supports_video_capture": True},
                }
            ],
            sysfs_v4l2=[],
            dumpsys_info={"available": False, "parsed": {}},
            daemons=[],
            is_tb_x704v_host=True,
        )
        self.assertEqual(direct["status"], STATUS_READY)
        self.assertEqual(direct["ownership_class"], OWNERSHIP_DIRECT_V4L2)
        self.assertEqual(direct["recommended_backend"], "v4l2")
        self.assertTrue(direct["on_device_verified"])

        denied = probe.classify_camera_ownership(
            video_nodes=[
                {
                    "path": "/dev/video0",
                    "open_ok": False,
                    "open_error": "EACCES",
                    "v4l2_caps": None,
                }
            ],
            sysfs_v4l2=[],
            dumpsys_info={"available": False, "parsed": {}},
            daemons=[],
            is_tb_x704v_host=False,
        )
        self.assertEqual(denied["status"], STATUS_STANDBY)
        self.assertEqual(denied["reason"], REASON_PERMISSION_DENIED)
        self.assertEqual(denied["ownership_class"], OWNERSHIP_PERMISSION_DENIED)

    def test_stage_a_cli_writes_atomic_json_without_opt_in(self) -> None:
        out_path = os.path.join(self.tmpdir, "cap.json")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = probe.main(
                [
                    "--dev-root",
                    self.dev_root,
                    "--sys-root",
                    self.sys_root,
                    "--proc-root",
                    self.proc_root,
                    "--json",
                    "--output",
                    out_path,
                ]
            )
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["stage"], "A")
        self.assertTrue(os.path.isfile(out_path))
        with open(out_path, "r", encoding="utf-8") as fh:
            on_disk = json.load(fh)
        self.assertEqual(on_disk["status"], parsed["status"])


class TestOpticalMetrics(unittest.TestCase):
    def test_luminance_and_motion_energy_dark_vs_lit_and_hand_wave(self) -> None:
        dark = [8.0] * 64
        lit_static_1 = [140.0] * 64
        lit_static_2 = [141.0] * 64
        hand_wave = [140.0] * 32 + [40.0] * 32

        dark_stats = metrics.compute_luminance_stats(dark)
        lit_stats = metrics.compute_luminance_stats(lit_static_1)
        self.assertIsNotNone(dark_stats)
        self.assertIsNotNone(lit_stats)
        self.assertGreater(lit_stats["mean_luma"] - dark_stats["mean_luma"], 120.0)

        # First frame has no prior frame -> motion_energy must be None (ZERO-MOCK)
        self.assertIsNone(metrics.compute_motion_energy(None, lit_static_1))

        static_motion = metrics.compute_motion_energy(lit_static_1, lit_static_2)
        wave_motion = metrics.compute_motion_energy(lit_static_2, hand_wave)
        self.assertIsNotNone(static_motion)
        self.assertIsNotNone(wave_motion)
        self.assertAlmostEqual(static_motion["motion_energy"], 1.0, places=3)
        self.assertGreater(wave_motion["motion_energy"], 40.0)
        self.assertAlmostEqual(wave_motion["changed_fraction"], 0.5, places=3)

    def test_pixel_format_decoders(self) -> None:
        # YUYV: 4x2 pixels -> 16 bytes, Y values at even bytes = 100
        yuyv = bytes([100, 128] * 8)
        res_yuyv = metrics.extract_luma_grid_from_buffer(yuyv, 4, 2, "YUYV")
        self.assertIsNotNone(res_yuyv)
        self.assertEqual(res_yuyv[2], [100] * 8)

        # NV12: 4x2 Y plane (8 bytes of 200) + 4 bytes UV
        nv12 = bytes([200] * 8 + [128] * 4)
        res_nv12 = metrics.extract_luma_grid_from_buffer(nv12, 4, 2, "NV12")
        self.assertIsNotNone(res_nv12)
        self.assertEqual(res_nv12[2], [200] * 8)

        # RGB24: pure white (255, 255, 255) -> Y = 255
        rgb = bytes([255, 255, 255] * 8)
        res_rgb = metrics.extract_luma_grid_from_buffer(rgb, 4, 2, "RGB24")
        self.assertIsNotNone(res_rgb)
        self.assertEqual(res_rgb[2], [255] * 8)

        # Base64 luma payload decoding
        b64 = base64.b64encode(bytes([10, 20, 30, 40])).decode("ascii")
        self.assertEqual(metrics.decode_luma_grid_payload(b64), [10.0, 20.0, 30.0, 40.0])

        # Unsupported or truncated buffer returns None (ZERO-MOCK)
        self.assertIsNone(metrics.extract_luma_grid_from_buffer(b"\x00\x01", 4, 2, "YUYV"))
        self.assertIsNone(metrics.extract_luma_grid_from_buffer(b"\x00" * 64, 4, 2, "MJPG"))


class TestStageBBackendsAndCorrelator(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="optical_probe_stage_b_")
        self.bridge_dir = os.path.join(self.tmpdir, "camera2_bridge")
        os.makedirs(self.bridge_dir, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_camera2_bridge_missing_stale_invalid_and_live_luma_grid(self) -> None:
        backend = backends.Camera2BridgeBackend(
            bridge_dir=self.bridge_dir, stale_sec=10.0
        )
        now = 1_766_198_400.0

        # 1. Missing file -> STANDBY_BRIDGE_MISSING
        s0 = backend.read_sample(now=now)
        self.assertEqual(s0.status, STATUS_STANDBY)
        self.assertEqual(s0.reason, REASON_BRIDGE_MISSING)
        self.assertIsNone(s0.mean_luma)

        # 2. Malformed JSON -> STANDBY_BRIDGE_INVALID
        frame_path = os.path.join(self.bridge_dir, "optical_frame.json")
        with open(frame_path, "w", encoding="utf-8") as fh:
            fh.write("{bad json")
        s_bad = backend.read_sample(now=now)
        self.assertEqual(s_bad.status, STATUS_STANDBY)
        self.assertEqual(s_bad.reason, REASON_BRIDGE_INVALID)

        # 3. Stale timestamp -> STANDBY_BRIDGE_STALE
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": now - 60.0, "luma_grid": [100] * 16}, fh)
        s_stale = backend.read_sample(now=now)
        self.assertEqual(s_stale.status, STATUS_STANDBY)
        self.assertEqual(s_stale.reason, REASON_BRIDGE_STALE)

        # 4. Fresh frame 1 (luma_grid) -> LIVE, motion_energy None on first frame
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "ts": now,
                    "camera_id": "0",
                    "width": 4,
                    "height": 4,
                    "luma_grid": [120] * 16,
                },
                fh,
            )
        s1 = backend.read_sample(now=now + 0.2)
        self.assertEqual(s1.status, STATUS_LIVE)
        self.assertAlmostEqual(s1.mean_luma, 120.0, places=3)
        self.assertIsNone(s1.motion_energy)

        # 5. Fresh frame 2 with hand-wave change -> LIVE with motion energy
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "ts": now + 1.0,
                    "camera_id": "0",
                    "width": 4,
                    "height": 4,
                    "luma_grid": [120] * 8 + [20] * 8,
                },
                fh,
            )
        s2 = backend.read_sample(now=now + 1.1)
        self.assertEqual(s2.status, STATUS_LIVE)
        self.assertAlmostEqual(s2.mean_luma, 70.0, places=3)
        self.assertAlmostEqual(s2.motion_energy, 50.0, places=3)

    def test_android_helper_contract_16x12_schema_and_standby_compatibility(self) -> None:
        backend = backends.Camera2BridgeBackend(
            bridge_dir=self.bridge_dir, stale_sec=30.0
        )
        frame_path = os.path.join(self.bridge_dir, "optical_frame.json")
        now = 1_766_198_400.25

        # Exact 16x12 contract payload produced by com.local.camera2bridge
        frame_1 = {
            "ts": now,
            "status": "LIVE",
            "camera_id": "0",
            "width": 16,
            "height": 12,
            "pixel_format": "CAMERA2_LUMA",
            "luma_grid": [140] * 192,
        }
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump(frame_1, fh)

        s1 = backend.read_sample(now=now + 0.1)
        self.assertEqual(s1.status, STATUS_LIVE)
        self.assertEqual(s1.reason, "OK")
        self.assertEqual(s1.camera_id, "0")
        self.assertEqual(s1.frame_width, 16)
        self.assertEqual(s1.frame_height, 12)
        self.assertEqual(s1.pixel_format, "CAMERA2_LUMA")
        self.assertAlmostEqual(s1.mean_luma, 140.0, places=3)
        self.assertIsNone(s1.motion_energy)

        # Second 16x12 frame with half-frame drop -> computes real motion energy
        frame_2 = {
            "ts": now + 1.0,
            "status": "LIVE",
            "camera_id": "0",
            "width": 16,
            "height": 12,
            "pixel_format": "CAMERA2_LUMA",
            "luma_grid": [140] * 96 + [40] * 96,
        }
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump(frame_2, fh)

        s2 = backend.read_sample(now=now + 1.1)
        self.assertEqual(s2.status, STATUS_LIVE)
        self.assertAlmostEqual(s2.mean_luma, 90.0, places=3)
        self.assertAlmostEqual(s2.motion_energy, 50.0, places=3)
        self.assertAlmostEqual(s2.changed_fraction, 0.5, places=3)

        # Explicit STANDBY payload from helper propagates cleanly (ZERO-MOCK)
        standby_doc = {
            "ts": now + 2.0,
            "status": "STANDBY",
            "reason": "STANDBY_CAMERA_BUSY",
            "camera_id": "0",
        }
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump(standby_doc, fh)

        s3 = backend.read_sample(now=now + 2.1)
        self.assertEqual(s3.status, STATUS_STANDBY)
        self.assertEqual(s3.reason, "STANDBY_CAMERA_BUSY")
        self.assertEqual(s3.camera_id, "0")
        self.assertIsNone(s3.mean_luma)

    def test_android_helper_java_producer_output_compatible_with_backend(self) -> None:
        javac = shutil.which("javac")
        java = shutil.which("java")
        if not javac or not java:
            self.skipTest("JDK (javac/java) not available in test environment")

        helper_dir = REPO_ROOT / "deck" / "lab" / "optical_probe" / "android_helper"
        classes_dir = os.path.join(self.tmpdir, "java_classes")
        os.makedirs(classes_dir, exist_ok=True)

        compile_proc = subprocess.run(
            [
                javac,
                "-d",
                classes_dir,
                str(helper_dir / "src" / "main" / "java" / "com" / "local" / "camera2bridge" / "LumaDownsampler.java"),
                str(helper_dir / "src" / "main" / "java" / "com" / "local" / "camera2bridge" / "OpticalFrameWriter.java"),
                str(helper_dir / "test" / "OpticalBridgeContractTest.java"),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(
            compile_proc.returncode,
            0,
            f"javac failed:\n{compile_proc.stderr}",
        )

        # Run Java self-tests first
        self_test = subprocess.run(
            [java, "-cp", classes_dir, "com.local.camera2bridge.OpticalBridgeContractTest"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(self_test.returncode, 0, f"Java self-test failed:\n{self_test.stderr}")

        # Emit real dark -> lit -> wave -> standby fixtures via Java OpticalFrameWriter
        backend = backends.Camera2BridgeBackend(
            bridge_dir=self.bridge_dir, stale_sec=30.0
        )
        base_ts = 1_766_198_400.0

        def _emit(mode: str, ts: float) -> None:
            proc = subprocess.run(
                [
                    java,
                    "-cp",
                    classes_dir,
                    "com.local.camera2bridge.OpticalBridgeContractTest",
                    "--emit-fixture",
                    self.bridge_dir,
                    mode,
                    f"{ts:.3f}",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"emit-fixture {mode} failed:\n{proc.stderr}")

        _emit("dark", base_ts)
        s_dark = backend.read_sample(now=base_ts + 0.1)
        self.assertEqual(s_dark.status, STATUS_LIVE)
        self.assertEqual(s_dark.frame_width, 16)
        self.assertEqual(s_dark.frame_height, 12)
        self.assertEqual(s_dark.pixel_format, "CAMERA2_LUMA")
        self.assertAlmostEqual(s_dark.mean_luma, 8.0, places=2)

        _emit("lit", base_ts + 1.0)
        s_lit = backend.read_sample(now=base_ts + 1.1)
        self.assertEqual(s_lit.status, STATUS_LIVE)
        self.assertAlmostEqual(s_lit.mean_luma, 148.0, places=2)
        self.assertGreater(s_lit.mean_luma - s_dark.mean_luma, 120.0)

        _emit("wave", base_ts + 2.0)
        s_wave = backend.read_sample(now=base_ts + 2.1)
        self.assertEqual(s_wave.status, STATUS_LIVE)
        self.assertAlmostEqual(s_wave.mean_luma, 88.0, places=2)
        self.assertAlmostEqual(s_wave.motion_energy, 60.0, places=2)

        _emit("standby", base_ts + 3.0)
        s_standby = backend.read_sample(now=base_ts + 3.1)
        self.assertEqual(s_standby.status, STATUS_STANDBY)
        self.assertEqual(s_standby.reason, "STANDBY_CAMERA_BUSY")
        self.assertIsNone(s_standby.mean_luma)

    def test_v4l2_backend_missing_node_returns_clean_standby(self) -> None:
        v = backends.V4L2Backend(
            device_path=os.path.join(self.tmpdir, "video99")
        )
        sample = v.read_sample(now=1_766_198_400.0)
        self.assertEqual(sample.status, STATUS_STANDBY)
        self.assertEqual(sample.reason, REASON_NO_CAMERA_NODES)
        self.assertIsNone(sample.mean_luma)
        v.close()

    def test_watchdog_tailer_deduplicates_and_correlates_all_target_rules(self) -> None:
        wd_path = os.path.join(self.tmpdir, "watchdog_state.json")
        tailer = correlator.WatchdogAlertTailer(wd_path)

        # Missing watchdog_state.json recovers cleanly
        self.assertEqual(tailer.poll_new_alerts(), [])
        self.assertEqual(tailer.last_status, "MISSING")

        # Write all 6 target rules + 1 non-target rule (BASELINE)
        base_ts = 1_766_198_400.0
        iso_ts = time.strftime("%Y-%m-%dT%H:%M:%S+0000", time.gmtime(base_ts))
        alerts_payload = [
            {"ts": iso_ts, "sev": "INFO", "rule": "BASELINE", "data": "ignore me"},
        ] + [
            {"ts": iso_ts, "sev": "HIGH", "rule": r, "key": f"k:{r}", "data": f"d:{r}"}
            for r in TARGET_ALERT_RULES
        ]
        with open(wd_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": iso_ts, "watch": "LIVE", "alerts": alerts_payload}, fh)

        fresh = tailer.poll_new_alerts()
        self.assertEqual(len(fresh), len(TARGET_ALERT_RULES))
        self.assertEqual({a["rule"] for a in fresh}, set(TARGET_ALERT_RULES))
        # Second poll returns empty (deduplicated)
        self.assertEqual(tailer.poll_new_alerts(), [])

        corr = correlator.OpticalWitnessCorrelator(window_sec=15.0)
        corr.add_sample(
            {
                "ts": base_ts + 1.5,
                "status": STATUS_LIVE,
                "backend": "camera2_bridge",
                "mean_luma": 132.5,
                "motion_energy": 18.2,
            }
        )
        witness_recs = correlator.correlate_batch(fresh, corr, now=base_ts + 2.0)
        self.assertEqual(len(witness_recs), len(TARGET_ALERT_RULES))
        for rec in witness_recs:
            self.assertEqual(rec["record_type"], "rf_optical_witness")
            self.assertTrue(rec["optical_window"]["correlated"])
            self.assertEqual(rec["optical_window"]["optical_status"], STATUS_LIVE)
            self.assertAlmostEqual(rec["optical_window"]["nearest_sample_delta_s"], 1.5, places=2)
            self.assertAlmostEqual(rec["optical_window"]["mean_luma"], 132.5, places=2)
            self.assertAlmostEqual(rec["optical_window"]["peak_motion_energy"], 18.2, places=2)


class TestStageBWitnessGuardsAndVerification(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="optical_probe_witness_")
        self.runtime_dir = Path(self.tmpdir) / "runtime"
        self.bridge_dir = Path(self.tmpdir) / "bridge"
        self.bridge_dir.mkdir(parents=True, exist_ok=True)
        self.wd_path = Path(self.tmpdir) / "watchdog_state.json"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_opt_in_gate_defaults_to_standby_when_unset(self) -> None:
        worker = witness.OpticalWitnessWorker(
            runtime_dir=self.runtime_dir,
            bridge_dir=str(self.bridge_dir),
            watchdog_state_path=str(self.wd_path),
            env={},
        )
        summary = worker.run(once=True)
        self.assertEqual(summary["status"], STATUS_STANDBY)
        self.assertEqual(summary["reason"], REASON_OPT_IN_REQUIRED)
        self.assertEqual(summary["cycles"], 0)
        self.assertFalse((self.runtime_dir / "optical_samples.jsonl").exists())

    def test_lock_contention_exits_standby_lock_contended(self) -> None:
        lock_path = self.runtime_dir / "optical_probe.lock"
        with runtime.LabInstanceLock(lock_path):
            worker = witness.OpticalWitnessWorker(
                runtime_dir=self.runtime_dir,
                lock_file=lock_path,
                bridge_dir=str(self.bridge_dir),
                watchdog_state_path=str(self.wd_path),
                env={ENV_OPT_IN: "1"},
            )
            summary = worker.run(once=True)
            self.assertEqual(summary["status"], STATUS_STANDBY)
            self.assertEqual(summary["reason"], REASON_LOCK_CONTENDED)
            self.assertEqual(summary["cycles"], 0)

    def test_auto_backend_without_hardware_stays_standby_and_releases_lock(self) -> None:
        empty_dev = Path(self.tmpdir) / "empty_dev"
        empty_dev.mkdir(parents=True, exist_ok=True)
        worker = witness.OpticalWitnessWorker(
            runtime_dir=self.runtime_dir,
            dev_root=str(empty_dev),
            bridge_dir=str(self.bridge_dir),
            watchdog_state_path=str(self.wd_path),
            backend_mode="auto",
            env={ENV_OPT_IN: "1"},
        )
        summary = worker.run(once=True)
        self.assertEqual(summary["status"], STATUS_STANDBY)
        self.assertTrue(summary["reason"].startswith(REASON_NO_BACKEND))
        self.assertEqual(summary["live_samples"], 0)
        self.assertEqual(summary["standby_samples"], 1)
        self.assertFalse(runtime.is_lock_held(self.runtime_dir / "optical_probe.lock"))

    def test_end_to_end_real_signal_flow_and_verifier_pass_and_fail(self) -> None:
        # Simulate a real-signal sequence via Camera2 bridge frames:
        # 1. Lens covered (dark)
        # 2. Lit room static x2 (establishes low static noise floor)
        # 3. Hand wave (motion spike) + EVIL_TWIN RF alert in watchdog_state.json
        class SequenceBridgeBackend(backends.BaseOpticalBackend):
            name = "camera2_bridge"

            def __init__(self, frame_path: Path, wd_path: Path) -> None:
                self.frame_path = frame_path
                self.wd_path = wd_path
                self.inner = backends.Camera2BridgeBackend(
                    bridge_dir=str(frame_path.parent), stale_sec=60.0
                )
                self.step = 0

            def read_sample(self, now=None):
                ts = time.time() if now is None else float(now)
                grids = [
                    [6] * 32,                       # lens covered (dark)
                    [150] * 32,                     # lit room
                    [151] * 32,                     # lit room static (motion ~1.0)
                    [150] * 32,                     # lit room static (motion ~1.0)
                    [150] * 16 + [30] * 16,         # hand wave (motion ~60.0)
                ]
                idx = min(self.step, len(grids) - 1)
                with open(self.frame_path, "w", encoding="utf-8") as fh:
                    json.dump(
                        {
                            "ts": ts,
                            "camera_id": "0",
                            "width": 8,
                            "height": 4,
                            "luma_grid": grids[idx],
                        },
                        fh,
                    )
                if self.step == 4:
                    iso_ts = time.strftime("%Y-%m-%dT%H:%M:%S+0000", time.gmtime(ts))
                    with open(self.wd_path, "w", encoding="utf-8") as fh:
                        json.dump(
                            {
                                "ts": iso_ts,
                                "watch": "LIVE",
                                "alerts": [
                                    {
                                        "ts": iso_ts,
                                        "sev": "HIGH",
                                        "rule": "EVIL_TWIN",
                                        "key": "EVIL_TWIN:CorpWiFi:aa:bb:cc:dd:ee:ff",
                                        "data": "CorpWiFi: aa:bb:cc:dd:ee:ff@2412 vs 11:22:33:44:55:66@2412",
                                    }
                                ],
                            },
                            fh,
                        )
                self.step += 1
                return self.inner.read_sample(now=ts)

        seq_backend = SequenceBridgeBackend(
            self.bridge_dir / "optical_frame.json", self.wd_path
        )
        worker = witness.OpticalWitnessWorker(
            runtime_dir=self.runtime_dir,
            watchdog_state_path=str(self.wd_path),
            interval_sec=0.05,
            max_total_bytes=64 * 1024,
            env={ENV_OPT_IN: "1"},
            backend=seq_backend,
        )
        summary = worker.run(max_cycles=5)
        self.assertEqual(summary["status"], STATUS_LIVE)
        self.assertEqual(summary["live_samples"], 5)
        self.assertEqual(summary["witness_records"], 1)
        self.assertLessEqual(summary["storage_bytes"], 64 * 1024)

        # Verify with verify.py -> must PASS all 4 checks
        report = verify.run_verification(
            samples_jsonl=str(self.runtime_dir / "optical_samples.jsonl"),
            witness_jsonl=str(self.runtime_dir / "optical_witness.jsonl"),
            lock_file=str(self.runtime_dir / "optical_probe.lock"),
            max_total_bytes=64 * 1024,
        )
        self.assertTrue(report["passed"], f"Expected PASS, got: {report}")
        self.assertEqual(report["status"], "PASS")
        self.assertGreater(report["checks"]["luminance_delta"]["delta_luma"], 100.0)
        self.assertGreater(report["checks"]["motion_energy_spike"]["peak_motion_energy"], 40.0)
        self.assertEqual(report["checks"]["alert_correlation"]["rules_matched"], ["EVIL_TWIN"])
        self.assertFalse(report["checks"]["storage_and_lock"]["lock_held"])

        # Holding the lock must cause verify.py hygiene check to FAIL
        with runtime.LabInstanceLock(self.runtime_dir / "optical_probe.lock"):
            report_locked = verify.run_verification(
                samples_jsonl=str(self.runtime_dir / "optical_samples.jsonl"),
                witness_jsonl=str(self.runtime_dir / "optical_witness.jsonl"),
                lock_file=str(self.runtime_dir / "optical_probe.lock"),
                max_total_bytes=64 * 1024,
            )
            self.assertFalse(report_locked["passed"])
            self.assertEqual(
                report_locked["checks"]["storage_and_lock"]["reason"],
                "lockfile_still_held",
            )

    def test_rotating_jsonl_storage_cap_enforced_under_heavy_writes(self) -> None:
        class FastStaticBackend(backends.BaseOpticalBackend):
            name = "camera2_bridge"

            def read_sample(self, now=None):
                return backends.OpticalSample(
                    ts=time.time() if now is None else float(now),
                    status=STATUS_LIVE,
                    reason="OK",
                    backend=self.name,
                    source="test",
                    mean_luma=128.0,
                    motion_energy=1.5,
                )

        cap_bytes = 4096
        worker = witness.OpticalWitnessWorker(
            runtime_dir=self.runtime_dir,
            watchdog_state_path=str(self.wd_path),
            interval_sec=0.05,
            max_total_bytes=cap_bytes,
            env={ENV_OPT_IN: "1"},
            backend=FastStaticBackend(),
        )
        # Override sleep to avoid waiting during 60 cycles
        worker.interval_sec = 0.001
        summary = worker.run(max_cycles=60)
        self.assertEqual(summary["cycles"], 60)
        self.assertLessEqual(summary["storage_bytes"], cap_bytes)

    def test_sigterm_releases_lock_cleanly(self) -> None:
        env = dict(os.environ)
        env[ENV_OPT_IN] = "1"
        lock_path = self.runtime_dir / "optical_probe.lock"
        proc = subprocess.Popen(
            [
                sys.executable,
                str(REPO_ROOT / "deck" / "lab" / "optical_probe" / "witness.py"),
                "--runtime-dir",
                str(self.runtime_dir),
                "--bridge-dir",
                str(self.bridge_dir),
                "--watchdog-state",
                str(self.wd_path),
                "--interval",
                "0.1",
                "--json",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.time() + 5.0
            while time.time() < deadline and not lock_path.exists():
                time.sleep(0.05)
            self.assertTrue(lock_path.exists(), "Worker did not create lockfile")
            proc.terminate()
            out, err = proc.communicate(timeout=5.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)

        self.assertEqual(proc.returncode, 0, f"Unexpected stderr: {err}")
        summary = json.loads(out)
        self.assertTrue(summary["stopped_by_signal"])
        self.assertFalse(runtime.is_lock_held(lock_path))


class TestOpticalProbeIsolationAndDirectExecution(unittest.TestCase):
    def test_default_paths_strictly_under_data_local_lab_optical_probe(self) -> None:
        paths = [
            str(DEFAULT_RUNTIME_DIR),
            str(DEFAULT_LOCK_FILE),
            str(DEFAULT_CAPABILITY_REPORT),
            str(DEFAULT_STATE_FILE),
            str(DEFAULT_SAMPLES_JSONL),
            str(DEFAULT_WITNESS_JSONL),
        ]
        for p in paths:
            self.assertTrue(
                p.startswith("/data/local/lab/optical_probe"),
                f"Expected path under /data/local/lab/optical_probe, got {p!r}",
            )
            self.assertNotIn("/data/adb/edge-core", p)
            self.assertNotIn("/root/deck/lab", p)

    def test_direct_script_execution_chroot_style(self) -> None:
        scripts = [
            REPO_ROOT / "deck" / "lab" / "optical_probe" / "probe.py",
            REPO_ROOT / "deck" / "lab" / "optical_probe" / "witness.py",
            REPO_ROOT / "deck" / "lab" / "optical_probe" / "verify.py",
        ]
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        for script in scripts:
            proc = subprocess.run(
                [sys.executable, str(script), "--help"],
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Direct execution failed for {script}: {proc.stderr}",
            )


if __name__ == "__main__":
    unittest.main()
