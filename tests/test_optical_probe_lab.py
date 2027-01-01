#!/usr/bin/env python3
"""Unit and integration tests for deck/lab/optical_probe/."""

from __future__ import annotations

import base64
import contextlib
import errno
import io
import json
import math
import os
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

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
                    "v4l2_caps": {
                        "supports_video_capture": True,
                        "supports_single_plane_capture": True,
                        "supports_mplane_capture": False,
                        "supports_readwrite": True,
                    },
                }
            ],
            sysfs_v4l2=[],
            dumpsys_info={"available": False, "parsed": {}},
            daemons=[],
            is_tb_x704v_host=True,
        )
        self.assertEqual(direct["status"], STATUS_READY)
        self.assertEqual(direct["reason"], "OK_DIRECT_V4L2")
        self.assertEqual(direct["ownership_class"], OWNERSHIP_DIRECT_V4L2)
        self.assertEqual(direct["recommended_backend"], "v4l2")
        self.assertTrue(direct["on_device_verified"])

        # Streaming-only node (no supports_readwrite) must not recommend v4l2
        streaming_only = probe.classify_camera_ownership(
            video_nodes=[
                {
                    "path": "/dev/video0",
                    "open_ok": True,
                    "open_error": None,
                    "v4l2_caps": {
                        "supports_video_capture": True,
                        "supports_single_plane_capture": True,
                        "supports_mplane_capture": False,
                        "supports_readwrite": False,
                        "supports_streaming": True,
                    },
                }
            ],
            sysfs_v4l2=[],
            dumpsys_info={"available": False, "parsed": {}},
            daemons=[],
            is_tb_x704v_host=True,
        )
        self.assertEqual(streaming_only["status"], STATUS_STANDBY)
        self.assertEqual(streaming_only["reason"], REASON_NO_BACKEND)
        self.assertEqual(streaming_only["recommended_backend"], "none")
        self.assertEqual(streaming_only["readable_capture_nodes"], [])

        # MPLANE-only node (even with readwrite) must not recommend v4l2
        mplane_only = probe.classify_camera_ownership(
            video_nodes=[
                {
                    "path": "/dev/video0",
                    "open_ok": True,
                    "open_error": None,
                    "v4l2_caps": {
                        "supports_video_capture": True,
                        "supports_single_plane_capture": False,
                        "supports_mplane_capture": True,
                        "supports_readwrite": True,
                    },
                }
            ],
            sysfs_v4l2=[],
            dumpsys_info={"available": False, "parsed": {}},
            daemons=[],
            is_tb_x704v_host=True,
        )
        self.assertEqual(mplane_only["status"], STATUS_STANDBY)
        self.assertEqual(mplane_only["reason"], REASON_NO_BACKEND)
        self.assertEqual(mplane_only["recommended_backend"], "none")
        self.assertEqual(mplane_only["readable_capture_nodes"], [])

        # Synthetic v4l2_caps lacking supports_single_plane_capture must not recommend v4l2
        synthetic_missing_flag = probe.classify_camera_ownership(
            video_nodes=[
                {
                    "path": "/dev/video0",
                    "open_ok": True,
                    "open_error": None,
                    "v4l2_caps": {
                        "supports_video_capture": True,
                        "supports_readwrite": True,
                    },
                }
            ],
            sysfs_v4l2=[],
            dumpsys_info={"available": False, "parsed": {}},
            daemons=[],
            is_tb_x704v_host=False,
        )
        self.assertEqual(synthetic_missing_flag["status"], STATUS_STANDBY)
        self.assertEqual(synthetic_missing_flag["recommended_backend"], "none")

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

    def test_parse_v4l2_capability_separates_single_plane_and_mplane(self) -> None:
        def _pack(flags: int) -> bytes:
            buf = bytearray(104)
            struct.pack_into(
                "<16s32s32sIII",
                buf,
                0,
                b"qcam",
                b"sensor",
                b"platform:qcam",
                0x00031200,
                flags | probe.V4L2_CAP_DEVICE_CAPS,
                flags,
            )
            return bytes(buf)

        single = probe._parse_v4l2_capability(
            _pack(probe.V4L2_CAP_VIDEO_CAPTURE | probe.V4L2_CAP_READWRITE)
        )
        self.assertIsNotNone(single)
        self.assertTrue(single["supports_single_plane_capture"])
        self.assertFalse(single["supports_mplane_capture"])
        self.assertTrue(single["supports_video_capture"])
        self.assertTrue(single["supports_readwrite"])

        mplane = probe._parse_v4l2_capability(
            _pack(probe.V4L2_CAP_VIDEO_CAPTURE_MPLANE | probe.V4L2_CAP_STREAMING)
        )
        self.assertIsNotNone(mplane)
        self.assertFalse(mplane["supports_single_plane_capture"])
        self.assertTrue(mplane["supports_mplane_capture"])
        self.assertTrue(mplane["supports_video_capture"])
        self.assertFalse(mplane["supports_readwrite"])
        self.assertTrue(mplane["supports_streaming"])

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

    def test_pixel_format_decoders_with_bytesperline_stride(self) -> None:
        # GREY / NV12: 4x2 pixels with bytesperline=8 (4 bytes data + 4 bytes 0xFF padding)
        grey_row0 = bytes([40, 50, 60, 70, 255, 255, 255, 255])
        grey_row1 = bytes([80, 90, 100, 110, 255, 255, 255, 255])
        res_grey = metrics.extract_luma_grid_from_buffer(
            grey_row0 + grey_row1, 4, 2, "GREY", bytesperline=8
        )
        self.assertIsNotNone(res_grey)
        self.assertEqual(res_grey[2], [40, 50, 60, 70, 80, 90, 100, 110])

        # Short buffer relative to strided frame size must return None
        self.assertIsNone(
            metrics.extract_luma_grid_from_buffer(
                grey_row0 + bytes([80, 90, 100, 110]), 4, 2, "GREY", bytesperline=8
            )
        )

        # YUYV: 4x2 pixels (min row = 8 bytes), bytesperline=12 (4 bytes padding)
        yuyv_row0 = bytes([100, 128, 102, 128, 104, 128, 106, 128, 255, 255, 255, 255])
        yuyv_row1 = bytes([110, 128, 112, 128, 114, 128, 116, 128, 255, 255, 255, 255])
        res_yuyv = metrics.extract_luma_grid_from_buffer(
            yuyv_row0 + yuyv_row1, 4, 2, "YUYV", bytesperline=12
        )
        self.assertIsNotNone(res_yuyv)
        self.assertEqual(res_yuyv[2], [100, 102, 104, 106, 110, 112, 114, 116])
        self.assertIsNone(
            metrics.extract_luma_grid_from_buffer(
                yuyv_row0 + yuyv_row1[:-1], 4, 2, "YUYV", bytesperline=12
            )
        )

        # UYVY: 4x2 pixels, bytesperline=12
        uyvy_row0 = bytes([128, 30, 128, 32, 128, 34, 128, 36, 255, 255, 255, 255])
        uyvy_row1 = bytes([128, 40, 128, 42, 128, 44, 128, 46, 255, 255, 255, 255])
        res_uyvy = metrics.extract_luma_grid_from_buffer(
            uyvy_row0 + uyvy_row1, 4, 2, "UYVY", bytesperline=12
        )
        self.assertIsNotNone(res_uyvy)
        self.assertEqual(res_uyvy[2], [30, 32, 34, 36, 40, 42, 44, 46])

        # RGB24 / BGR24: 2x2 pixels (min row = 6 bytes), bytesperline=8 (2 bytes padding)
        rgb_row0 = bytes([100, 100, 100, 150, 150, 150, 0, 0])
        rgb_row1 = bytes([200, 200, 200, 250, 250, 250, 0, 0])
        res_rgb = metrics.extract_luma_grid_from_buffer(
            rgb_row0 + rgb_row1, 2, 2, "RGB24", bytesperline=8
        )
        self.assertIsNotNone(res_rgb)
        self.assertEqual(res_rgb[2], [100, 150, 200, 250])
        res_bgr = metrics.extract_luma_grid_from_buffer(
            rgb_row0 + rgb_row1, 2, 2, "BGR24", bytesperline=8
        )
        self.assertIsNotNone(res_bgr)
        self.assertEqual(res_bgr[2], [100, 150, 200, 250])

        # bytesperline smaller than min row width falls back to tightly packed width
        packed = bytes([55] * 8)
        res_packed = metrics.extract_luma_grid_from_buffer(
            packed, 4, 2, "GREY", bytesperline=2
        )
        self.assertIsNotNone(res_packed)
        self.assertEqual(res_packed[2], [55] * 8)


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

    def test_camera2_bridge_status_allowlist_and_motion_history_reset(self) -> None:
        backend = backends.Camera2BridgeBackend(
            bridge_dir=self.bridge_dir, stale_sec=30.0
        )
        frame_path = os.path.join(self.bridge_dir, "optical_frame.json")
        base_ts = 1_766_198_500.0

        def _write_frame(ts: float, luma: list[int], status: object = ...) -> None:
            doc: dict = {
                "ts": ts,
                "camera_id": "0",
                "width": 4,
                "height": 4,
                "luma_grid": luma,
            }
            if status is not ...:
                doc["status"] = status
            with open(frame_path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)

        # Allowed LIVE variants: omitted, None, explicit "LIVE", mixed-case/padded " live "
        for idx, allowed_status in enumerate((..., None, "LIVE", " live ")):
            t = base_ts + idx * 1.0
            _write_frame(t, [100 + idx * 10] * 16, status=allowed_status)
            sample = backend.read_sample(now=t + 0.1)
            self.assertEqual(
                sample.status,
                STATUS_LIVE,
                f"expected LIVE for status={allowed_status!r}",
            )
            self.assertEqual(sample.reason, "OK")
            self.assertAlmostEqual(sample.mean_luma, 100.0 + idx * 10.0, places=3)

        # Confirm motion history is currently populated (next live frame yields motion_energy)
        t_live_prev = base_ts + 4.0
        _write_frame(t_live_prev, [200] * 16, status="LIVE")
        s_motion = backend.read_sample(now=t_live_prev + 0.1)
        self.assertEqual(s_motion.status, STATUS_LIVE)
        self.assertIsNotNone(s_motion.motion_energy)

        # Rejected statuses must fail closed to STANDBY and reset motion history
        rejected_statuses: list[object] = [
            "ERROR",
            "FAILED",
            "STOPPED",
            "INITIALIZING",
            "MOCK",
            "",
            "   ",
            True,
            False,
            0,
            123,
            ["LIVE"],
            {"state": "LIVE"},
        ]
        for idx, bad_status in enumerate(rejected_statuses):
            # Seed motion history with a valid frame first
            t_seed = base_ts + 10.0 + idx * 3.0
            _write_frame(t_seed, [100] * 16, status="LIVE")
            seeded = backend.read_sample(now=t_seed + 0.1)
            self.assertEqual(seeded.status, STATUS_LIVE)

            # Deliver rejected status with otherwise valid luma_grid
            t_bad = t_seed + 1.0
            _write_frame(t_bad, [180] * 16, status=bad_status)
            rejected = backend.read_sample(now=t_bad + 0.1)
            self.assertEqual(
                rejected.status,
                STATUS_STANDBY,
                f"expected STANDBY for status={bad_status!r}",
            )
            self.assertEqual(
                rejected.reason,
                f"{REASON_BRIDGE_INVALID}:unexpected_status",
                f"unexpected reason for status={bad_status!r}",
            )
            self.assertIsNone(rejected.mean_luma)
            self.assertIsNone(rejected.motion_energy)

            # Next LIVE frame must have motion_energy=None because motion history was reset
            t_after = t_seed + 2.0
            _write_frame(t_after, [220] * 16, status="LIVE")
            after = backend.read_sample(now=t_after + 0.1)
            self.assertEqual(after.status, STATUS_LIVE)
            self.assertIsNone(
                after.motion_energy,
                f"motion history was not reset after rejected status={bad_status!r}",
            )

        # STANDBY* variants continue to propagate cleanly
        t_standby = base_ts + 100.0
        _write_frame(t_standby, [100] * 16, status=" standby_camera_busy ")
        s_standby = backend.read_sample(now=t_standby + 0.1)
        self.assertEqual(s_standby.status, STATUS_STANDBY)
        self.assertEqual(s_standby.reason, "STANDBY_CAMERA_BUSY")
        self.assertIsNone(s_standby.mean_luma)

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
                str(helper_dir / "src" / "main" / "java" / "com" / "local" / "camera2bridge" / "ReconnectBackoff.java"),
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

    def test_android_helper_service_ipc_hardening_contract(self) -> None:
        helper_dir = REPO_ROOT / "deck" / "lab" / "optical_probe" / "android_helper"
        manifest_path = helper_dir / "AndroidManifest.xml"
        service_path = (
            helper_dir
            / "src"
            / "main"
            / "java"
            / "com"
            / "local"
            / "camera2bridge"
            / "Camera2BridgeService.java"
        )
        readme_path = REPO_ROOT / "deck" / "lab" / "optical_probe" / "README.md"

        android_ns = "{http://schemas.android.com/apk/res/android}"
        tree = ET.parse(manifest_path)
        root = tree.getroot()
        services = root.findall(".//service")
        self.assertTrue(services, "Expected at least one <service> in AndroidManifest.xml")

        bridge_service = None
        for svc in services:
            name = svc.attrib.get(f"{android_ns}name")
            exported = (svc.attrib.get(f"{android_ns}exported") or "").strip().lower()
            permission = (svc.attrib.get(f"{android_ns}permission") or "").strip()
            if name == ".Camera2BridgeService":
                bridge_service = svc
            if exported == "true":
                self.assertTrue(
                    bool(permission),
                    f"Exported service {name!r} in AndroidManifest.xml must declare android:permission",
                )

        self.assertIsNotNone(bridge_service, "Camera2BridgeService missing from AndroidManifest.xml")
        self.assertEqual(
            (bridge_service.attrib.get(f"{android_ns}exported") or "").strip().lower(),
            "false",
            "Camera2BridgeService must set android:exported=\"false\"",
        )

        service_src = service_path.read_text(encoding="utf-8")
        self.assertNotIn("EXTRA_OUTPUT_DIR", service_src)
        self.assertNotIn('"output_dir"', service_src)
        self.assertIn("return START_REDELIVER_INTENT;", service_src)
        self.assertNotIn("return START_STICKY;", service_src)

        readme_src = readme_path.read_text(encoding="utf-8")
        self.assertIn("adb shell su -c 'am start-foreground-service", readme_src)
        self.assertIn("adb shell su -c 'am startservice", readme_src)
        self.assertNotIn("adb shell am start-foreground-service", readme_src)
        self.assertNotIn("adb shell am startservice", readme_src)

    def test_camera2_bridge_standby_heartbeat_persists_past_stale_and_recovers_to_live(
        self,
    ) -> None:
        backend = backends.Camera2BridgeBackend(
            bridge_dir=self.bridge_dir, stale_sec=30.0
        )
        frame_path = os.path.join(self.bridge_dir, "optical_frame.json")
        t0 = 1_766_199_000.0

        def _write_standby(ts: float, reason: str, camera_id: str | None) -> None:
            doc: dict = {
                "ts": ts,
                "status": "STANDBY",
                "reason": reason,
            }
            if camera_id is not None:
                doc["camera_id"] = camera_id
            with open(frame_path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)

        def _write_live(ts: float, luma: list[int], camera_id: str = "0") -> None:
            doc = {
                "ts": ts,
                "status": "LIVE",
                "camera_id": camera_id,
                "width": 16,
                "height": 12,
                "pixel_format": "CAMERA2_LUMA",
                "luma_grid": luma,
            }
            with open(frame_path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)

        # 1. Capped-backoff heartbeat schedule (0s, +5s, +15s, +30s, +45s) keeps
        #    STANDBY_PERMISSION_DENIED fresh well past the 30s staleness window.
        heartbeat_offsets = (0.0, 5.0, 15.0, 30.0, 45.0)
        for offset in heartbeat_offsets:
            ts_hb = t0 + offset
            _write_standby(ts_hb, "STANDBY_PERMISSION_DENIED", "0")
            # Sample right before the next 15s heartbeat (e.g. +14.9s) and right after
            sample_immediate = backend.read_sample(now=ts_hb + 0.1)
            self.assertEqual(sample_immediate.status, STATUS_STANDBY)
            self.assertEqual(sample_immediate.reason, "STANDBY_PERMISSION_DENIED")
            self.assertIsNone(sample_immediate.mean_luma)

            sample_mid = backend.read_sample(now=ts_hb + 14.9)
            self.assertEqual(sample_mid.status, STATUS_STANDBY)
            self.assertEqual(sample_mid.reason, "STANDBY_PERMISSION_DENIED")
            self.assertIsNone(sample_mid.mean_luma)

        # 2. Runtime pm grant transitions cleanly from STANDBY_PERMISSION_DENIED to LIVE.
        t_live_1 = t0 + 50.0
        _write_live(t_live_1, [120] * 192)
        s_live_1 = backend.read_sample(now=t_live_1 + 0.1)
        self.assertEqual(s_live_1.status, STATUS_LIVE)
        self.assertEqual(s_live_1.reason, "OK")
        self.assertAlmostEqual(s_live_1.mean_luma, 120.0, places=3)
        self.assertIsNone(s_live_1.motion_energy)

        t_live_2 = t0 + 51.0
        _write_live(t_live_2, [120] * 96 + [20] * 96)
        s_live_2 = backend.read_sample(now=t_live_2 + 0.1)
        self.assertEqual(s_live_2.status, STATUS_LIVE)
        self.assertAlmostEqual(s_live_2.mean_luma, 70.0, places=3)
        self.assertAlmostEqual(s_live_2.motion_energy, 50.0, places=3)

        # 3. Refreshed STANDBY_NO_CAMERA frames also persist past 30s without decaying
        #    into STANDBY_BRIDGE_STALE.
        t_nocam = t0 + 100.0
        for offset in heartbeat_offsets:
            ts_hb = t_nocam + offset
            _write_standby(ts_hb, "STANDBY_NO_CAMERA", None)
            sample = backend.read_sample(now=ts_hb + 14.5)
            self.assertEqual(sample.status, STATUS_STANDBY)
            self.assertEqual(sample.reason, "STANDBY_NO_CAMERA")
            self.assertIsNone(sample.mean_luma)

        # 4. If the helper stops or freezes (no more refreshes), Camera2BridgeBackend
        #    still fails over to STANDBY_BRIDGE_STALE after 30 seconds.
        last_standby_ts = t_nocam + heartbeat_offsets[-1]
        s_still_fresh = backend.read_sample(now=last_standby_ts + 29.9)
        self.assertEqual(s_still_fresh.status, STATUS_STANDBY)
        self.assertEqual(s_still_fresh.reason, "STANDBY_NO_CAMERA")

        s_stale = backend.read_sample(now=last_standby_ts + 30.1)
        self.assertEqual(s_stale.status, STATUS_STANDBY)
        self.assertEqual(s_stale.reason, REASON_BRIDGE_STALE)
        self.assertIsNone(s_stale.mean_luma)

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

    def test_parse_alert_timestamp_compact_offsets_and_non_finite(self) -> None:
        # Compact %z offsets emitted by deck/rf_watchdog.py (must work on Python 3.10 & 3.12)
        ts_utc = correlator.parse_alert_timestamp("2026-12-20T20:00:36+0000")
        ts_est = correlator.parse_alert_timestamp("2026-12-20T15:00:36-0500")
        ts_colon = correlator.parse_alert_timestamp("2026-12-20T20:00:36+00:00")
        ts_z = correlator.parse_alert_timestamp("2026-12-20T20:00:36Z")
        ts_frac = correlator.parse_alert_timestamp("2026-12-20T20:00:36.500000+0000")

        self.assertIsNotNone(ts_utc)
        self.assertAlmostEqual(ts_utc, 1797796836.0, places=3)
        self.assertAlmostEqual(ts_est, ts_utc, places=3)
        self.assertAlmostEqual(ts_colon, ts_utc, places=3)
        self.assertAlmostEqual(ts_z, ts_utc, places=3)
        self.assertAlmostEqual(ts_frac, ts_utc + 0.5, places=3)

        # Numeric Unix epochs (float and string)
        self.assertAlmostEqual(correlator.parse_alert_timestamp(1797796836.0), 1797796836.0, places=3)
        self.assertAlmostEqual(correlator.parse_alert_timestamp("1797796836.25"), 1797796836.25, places=3)

        # Reject non-finite and negative numeric timestamps
        for bad in (
            float("nan"),
            float("inf"),
            float("-inf"),
            -1.0,
            "NaN",
            "Infinity",
            "-Infinity",
            "-10",
            True,
            False,
            None,
            "",
        ):
            self.assertIsNone(
                correlator.parse_alert_timestamp(bad),
                f"Expected None for invalid timestamp {bad!r}",
            )

        # Correlate compact-offset alerts against live samples inside window_sec
        corr = correlator.OpticalWitnessCorrelator(window_sec=15.0)
        corr.add_sample(
            {
                "ts": ts_utc + 2.0,
                "status": STATUS_LIVE,
                "backend": "camera2_bridge",
                "mean_luma": 110.0,
                "motion_energy": 9.5,
            }
        )
        for raw_ts in ("2026-12-20T20:00:36+0000", "2026-12-20T15:00:36-0500"):
            rec = corr.correlate_alert(
                {"ts": raw_ts, "rule": "EVIL_TWIN", "sev": "HIGH", "key": "k1"},
                now=ts_utc + 3.0,
            )
            self.assertTrue(rec["optical_window"]["correlated"])
            self.assertAlmostEqual(rec["alert"]["ts_epoch"], ts_utc, places=3)

    def test_v4l2_backend_multi_node_fallback_readwrite_and_stride(self) -> None:
        dev_root = os.path.join(self.tmpdir, "dev")
        os.makedirs(dev_root, exist_ok=True)
        nodes = {}
        for name in ("video0", "video1", "video2", "video10"):
            p = os.path.join(dev_root, name)
            open(p, "wb").close()
            nodes[name] = p

        opened_paths = []
        fd_to_path = {}
        next_fd = [100]

        def fake_open(path, flags):
            opened_paths.append(path)
            fd = next_fd[0]
            next_fd[0] += 1
            fd_to_path[fd] = path
            return fd

        def fake_close(fd):
            fd_to_path.pop(fd, None)

        def pack_caps(caps_flags: int) -> bytes:
            buf = bytearray(104)
            struct.pack_into(
                "<16s32s32sIII",
                buf,
                0,
                b"testdrv",
                b"testcard",
                b"bus0",
                0x00010000,
                caps_flags | probe.V4L2_CAP_DEVICE_CAPS,
                caps_flags,
            )
            return bytes(buf)

        fourcc_yuyv = (
            ord("Y") | (ord("U") << 8) | (ord("Y") << 16) | (ord("V") << 24)
        )
        # 4x2 YUYV with bytesperline=16 (8 bytes pixel data + 8 bytes 0xFF padding)
        row0 = bytes([80, 128, 80, 128, 80, 128, 80, 128] + [255] * 8)
        row1 = bytes([100, 128, 100, 128, 100, 128, 100, 128] + [255] * 8)
        strided_frame = row0 + row1

        def fake_ioctl(fd, req, buf, mutate=False):
            path = fd_to_path[fd]
            if req == probe.VIDIOC_QUERYCAP:
                if path == nodes["video0"]:
                    raise OSError(errno.ENOTTY, "Inappropriate ioctl for device")
                if path == nodes["video1"]:
                    # Capture capable, but neither READWRITE nor STREAMING -> must skip
                    buf[:104] = pack_caps(probe.V4L2_CAP_VIDEO_CAPTURE)
                    return 0
                if path == nodes["video2"]:
                    buf[:104] = pack_caps(
                        probe.V4L2_CAP_VIDEO_CAPTURE | probe.V4L2_CAP_READWRITE
                    )
                    return 0
                raise AssertionError(f"Unexpected probe of {path}")
            if req == backends.VIDIOC_G_FMT:
                struct.pack_into(
                    "<IIIIII",
                    buf,
                    backends._V4L2_FMT_UNION_OFFSET,
                    4,
                    2,
                    fourcc_yuyv,
                    0,
                    16,  # bytesperline > 4 * 2
                    len(strided_frame),
                )
                return 0
            raise AssertionError(f"Unexpected ioctl {req}")

        v = backends.V4L2Backend(dev_root=dev_root)
        # Verify numeric ordering places video2 before video10
        self.assertEqual(
            v._candidate_device_paths(),
            [nodes["video0"], nodes["video1"], nodes["video2"], nodes["video10"]],
        )

        with mock.patch("deck.lab.optical_probe.backends.os.open", side_effect=fake_open), \
             mock.patch("deck.lab.optical_probe.backends.os.close", side_effect=fake_close), \
             mock.patch("deck.lab.optical_probe.backends.fcntl.ioctl", side_effect=fake_ioctl), \
             mock.patch("deck.lab.optical_probe.backends.select.select", return_value=([102], [], [])), \
             mock.patch("deck.lab.optical_probe.backends.os.read", return_value=strided_frame):
            sample = v.read_sample(now=1_766_198_400.0)
            v.close()

        self.assertEqual(
            opened_paths, [nodes["video0"], nodes["video1"], nodes["video2"]]
        )
        self.assertEqual(sample.status, STATUS_LIVE)
        self.assertEqual(sample.source, nodes["video2"])
        self.assertEqual(sample.pixel_format, "YUYV")
        # Row 0 luma = 80, Row 1 luma = 100 -> mean = 90.0 (no 255 padding bleed)
        self.assertAlmostEqual(sample.mean_luma, 90.0, places=3)
        self.assertAlmostEqual(sample.min_luma, 80.0, places=3)
        self.assertAlmostEqual(sample.max_luma, 100.0, places=3)

    def test_v4l2_backend_rejects_mplane_only_node_before_g_fmt(self) -> None:
        dev_root = os.path.join(self.tmpdir, "dev_mplane")
        os.makedirs(dev_root, exist_ok=True)
        node_path = os.path.join(dev_root, "video0")
        open(node_path, "wb").close()

        closed_fds = []
        g_fmt_called = [False]

        def fake_open(_path, _flags):
            return 200

        def fake_close(fd):
            closed_fds.append(fd)

        def fake_ioctl(_fd, req, buf, mutate=False):
            if req == probe.VIDIOC_QUERYCAP:
                caps_flags = (
                    probe.V4L2_CAP_VIDEO_CAPTURE_MPLANE | probe.V4L2_CAP_READWRITE
                )
                struct.pack_into(
                    "<16s32s32sIII",
                    buf,
                    0,
                    b"msm_cam",
                    b"mplane_only",
                    b"bus0",
                    0x00010000,
                    caps_flags | probe.V4L2_CAP_DEVICE_CAPS,
                    caps_flags,
                )
                return 0
            if req == backends.VIDIOC_G_FMT:
                g_fmt_called[0] = True
                raise AssertionError("VIDIOC_G_FMT must not be called for MPLANE-only nodes")
            raise AssertionError(f"Unexpected ioctl {req}")

        v = backends.V4L2Backend(device_path=node_path)
        with mock.patch("deck.lab.optical_probe.backends.os.open", side_effect=fake_open), \
             mock.patch("deck.lab.optical_probe.backends.os.close", side_effect=fake_close), \
             mock.patch("deck.lab.optical_probe.backends.fcntl.ioctl", side_effect=fake_ioctl):
            sample = v.read_sample(now=1_766_198_400.0)
            v.close()

        self.assertFalse(g_fmt_called[0])
        self.assertEqual(closed_fds, [200])
        self.assertEqual(sample.status, STATUS_STANDBY)
        self.assertEqual(
            sample.reason, f"{optical_probe.REASON_V4L2_UNAVAILABLE}:mplane_only"
        )

    def test_v4l2_backend_mmap_streaming_capture_motion_and_teardown(self) -> None:
        dev_root = os.path.join(self.tmpdir, "dev_mmap")
        os.makedirs(dev_root, exist_ok=True)
        node_path = os.path.join(dev_root, "video0")
        open(node_path, "wb").close()

        fourcc_yuyv = (
            ord("Y") | (ord("U") << 8) | (ord("Y") << 16) | (ord("V") << 24)
        )
        # 4x2 YUYV with bytesperline=16 (8 bytes pixel data + 8 bytes 0xFF padding)
        frame0 = (
            bytes([60, 128, 60, 128, 60, 128, 60, 128] + [255] * 8)
            + bytes([80, 128, 80, 128, 80, 128, 80, 128] + [255] * 8)
        )
        frame1 = (
            bytes([120, 128, 120, 128, 120, 128, 120, 128] + [255] * 8)
            + bytes([140, 128, 140, 128, 140, 128, 140, 128] + [255] * 8)
        )

        class _FakeMmap:
            def __init__(self, data: bytes, offset: int, length: int) -> None:
                self._data = data
                self.offset = offset
                self.length = length
                self.closed = False

            def __getitem__(self, item):
                if self.closed:
                    raise ValueError("mmap closed")
                return self._data[item]

            def close(self) -> None:
                self.closed = True

        events = []
        opened_fds = []
        closed_fds = []
        created_mmaps: list[_FakeMmap] = []
        dq_sequence = [(0, len(frame0)), (1, len(frame1))]
        dq_pos = [0]

        def fake_open(path, flags):
            opened_fds.append((path, flags))
            return 301

        def fake_close(fd):
            closed_fds.append(fd)

        def fake_mmap(fd, length, flags=0, prot=0, offset=0):
            events.append(("mmap", fd, length, flags, prot, offset))
            payload = frame0 if offset == 0 else frame1
            mm = _FakeMmap(payload + b"\x00" * max(0, length - len(payload)), offset, length)
            created_mmaps.append(mm)
            return mm

        def fake_ioctl(fd, req, buf, mutate=False):
            if req == probe.VIDIOC_QUERYCAP:
                events.append(("QUERYCAP", fd))
                caps_flags = (
                    probe.V4L2_CAP_VIDEO_CAPTURE | probe.V4L2_CAP_STREAMING
                )
                struct.pack_into(
                    "<16s32s32sIII",
                    buf,
                    0,
                    b"uvcvideo",
                    b"USB Cam",
                    b"usb-0",
                    0x00010000,
                    caps_flags | probe.V4L2_CAP_DEVICE_CAPS,
                    caps_flags,
                )
                return 0
            if req == backends.VIDIOC_G_FMT:
                events.append(("G_FMT", fd))
                struct.pack_into(
                    "<IIIIII",
                    buf,
                    backends._V4L2_FMT_UNION_OFFSET,
                    4,
                    2,
                    fourcc_yuyv,
                    0,
                    16,
                    len(frame0),
                )
                return 0
            if req == backends.VIDIOC_REQBUFS:
                count, btype, mem = struct.unpack_from("<III", buf, 0)
                self.assertEqual(btype, backends.V4L2_BUF_TYPE_VIDEO_CAPTURE)
                self.assertEqual(mem, backends.V4L2_MEMORY_MMAP)
                events.append(("REQBUFS", count))
                struct.pack_into("<I", buf, 0, count)
                return 0
            if req == backends.VIDIOC_QUERYBUF:
                idx = struct.unpack_from("<I", buf, 0)[0]
                events.append(("QUERYBUF", idx))
                struct.pack_into("<I", buf, backends._V4L2_BUF_M_OFFSET, idx * 4096)
                struct.pack_into("<I", buf, backends._V4L2_BUF_LENGTH_OFFSET, 4096)
                return 0
            if req == backends.VIDIOC_QBUF:
                idx = struct.unpack_from("<I", buf, 0)[0]
                events.append(("QBUF", idx))
                return 0
            if req == backends.VIDIOC_STREAMON:
                btype = struct.unpack_from("<I", buf, 0)[0]
                self.assertEqual(btype, backends.V4L2_BUF_TYPE_VIDEO_CAPTURE)
                events.append(("STREAMON", btype))
                return 0
            if req == backends.VIDIOC_DQBUF:
                idx, used = dq_sequence[dq_pos[0]]
                dq_pos[0] += 1
                events.append(("DQBUF", idx))
                struct.pack_into("<I", buf, 0, idx)
                struct.pack_into("<I", buf, 8, used)
                return 0
            if req == backends.VIDIOC_STREAMOFF:
                btype = struct.unpack_from("<I", buf, 0)[0]
                self.assertEqual(btype, backends.V4L2_BUF_TYPE_VIDEO_CAPTURE)
                events.append(("STREAMOFF", btype))
                return 0
            raise AssertionError(f"Unexpected ioctl {req:#x}")

        v = backends.V4L2Backend(device_path=node_path)
        t0 = 1_766_198_400.0
        with mock.patch("deck.lab.optical_probe.backends.os.open", side_effect=fake_open), \
             mock.patch("deck.lab.optical_probe.backends.os.close", side_effect=fake_close), \
             mock.patch("deck.lab.optical_probe.backends.fcntl.ioctl", side_effect=fake_ioctl), \
             mock.patch("deck.lab.optical_probe.backends.mmap.mmap", side_effect=fake_mmap), \
             mock.patch("deck.lab.optical_probe.backends.select.select", return_value=([301], [], [])), \
             mock.patch("deck.lab.optical_probe.backends.os.read", side_effect=AssertionError("os.read must not be called in MMAP mode")):
            s0 = v.read_sample(now=t0)
            s1 = v.read_sample(now=t0 + 1.0)
            v.close()
            # Second close() must be a safe no-op
            v.close()

        self.assertEqual(s0.status, STATUS_LIVE)
        self.assertEqual(s0.pixel_format, "YUYV")
        self.assertAlmostEqual(s0.mean_luma, 70.0, places=3)
        self.assertIsNone(s0.motion_energy)

        self.assertEqual(s1.status, STATUS_LIVE)
        self.assertAlmostEqual(s1.mean_luma, 130.0, places=3)
        self.assertAlmostEqual(s1.motion_energy, 60.0, places=3)
        self.assertAlmostEqual(s1.changed_fraction, 1.0, places=3)

        self.assertEqual(len(created_mmaps), 2)
        self.assertTrue(all(mm.closed for mm in created_mmaps))
        self.assertEqual(closed_fds, [301])

        ioctl_names = [e[0] for e in events if e[0] != "mmap"]
        self.assertEqual(
            ioctl_names,
            [
                "QUERYCAP",
                "G_FMT",
                "REQBUFS",
                "QUERYBUF",
                "QUERYBUF",
                "QBUF",
                "QBUF",
                "STREAMON",
                "DQBUF",
                "QBUF",
                "DQBUF",
                "QBUF",
                "STREAMOFF",
                "REQBUFS",
            ],
        )
        # Verify final REQBUFS releases buffers with count=0
        self.assertEqual(events[-1], ("REQBUFS", 0))

    def test_v4l2_backend_mmap_setup_failure_and_ebusy_cleanup(self) -> None:
        dev_root = os.path.join(self.tmpdir, "dev_mmap_fail")
        os.makedirs(dev_root, exist_ok=True)
        node_path = os.path.join(dev_root, "video0")
        open(node_path, "wb").close()

        fourcc_yuyv = (
            ord("Y") | (ord("U") << 8) | (ord("Y") << 16) | (ord("V") << 24)
        )

        class _TrackMmap:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        # Case 1: VIDIOC_STREAMON raises EBUSY (mm-qcamera-daemon holds node)
        mmaps_1: list[_TrackMmap] = []
        closed_1: list[int] = []
        reqbufs_counts_1: list[int] = []

        def fake_ioctl_streamon_ebusy(_fd, req, buf, mutate=False):
            if req == probe.VIDIOC_QUERYCAP:
                caps = probe.V4L2_CAP_VIDEO_CAPTURE | probe.V4L2_CAP_STREAMING
                struct.pack_into(
                    "<16s32s32sIII", buf, 0, b"msm_cam", b"cam0", b"bus", 1,
                    caps | probe.V4L2_CAP_DEVICE_CAPS, caps,
                )
                return 0
            if req == backends.VIDIOC_G_FMT:
                struct.pack_into(
                    "<IIIIII", buf, backends._V4L2_FMT_UNION_OFFSET,
                    4, 2, fourcc_yuyv, 0, 8, 16,
                )
                return 0
            if req == backends.VIDIOC_REQBUFS:
                cnt = struct.unpack_from("<I", buf, 0)[0]
                reqbufs_counts_1.append(cnt)
                struct.pack_into("<I", buf, 0, cnt)
                return 0
            if req == backends.VIDIOC_QUERYBUF:
                idx = struct.unpack_from("<I", buf, 0)[0]
                struct.pack_into("<I", buf, backends._V4L2_BUF_M_OFFSET, idx * 4096)
                struct.pack_into("<I", buf, backends._V4L2_BUF_LENGTH_OFFSET, 4096)
                return 0
            if req == backends.VIDIOC_QBUF:
                return 0
            if req == backends.VIDIOC_STREAMON:
                raise OSError(errno.EBUSY, "Device or resource busy")
            raise AssertionError(f"Unexpected ioctl {req:#x}")

        def fake_mmap_1(*_a, **_kw):
            mm = _TrackMmap()
            mmaps_1.append(mm)
            return mm

        v1 = backends.V4L2Backend(device_path=node_path)
        with mock.patch("deck.lab.optical_probe.backends.os.open", return_value=401), \
             mock.patch("deck.lab.optical_probe.backends.os.close", side_effect=closed_1.append), \
             mock.patch("deck.lab.optical_probe.backends.fcntl.ioctl", side_effect=fake_ioctl_streamon_ebusy), \
             mock.patch("deck.lab.optical_probe.backends.mmap.mmap", side_effect=fake_mmap_1):
            s1 = v1.read_sample(now=1_766_198_400.0)
        self.assertEqual(s1.status, STATUS_STANDBY)
        self.assertEqual(s1.reason, optical_probe.REASON_CAMERA_BUSY)
        self.assertEqual(len(mmaps_1), 2)
        self.assertTrue(all(mm.closed for mm in mmaps_1))
        self.assertEqual(reqbufs_counts_1, [2, 0])
        self.assertEqual(closed_1, [401])

        # Case 2: Second mmap.mmap raises ENOMEM -> first mmap unmapped + fd closed
        mmaps_2: list[_TrackMmap] = []
        closed_2: list[int] = []

        def fake_mmap_2(*_a, **_kw):
            if len(mmaps_2) == 1:
                raise OSError(errno.ENOMEM, "Cannot allocate memory")
            mm = _TrackMmap()
            mmaps_2.append(mm)
            return mm

        v2 = backends.V4L2Backend(device_path=node_path)
        with mock.patch("deck.lab.optical_probe.backends.os.open", return_value=402), \
             mock.patch("deck.lab.optical_probe.backends.os.close", side_effect=closed_2.append), \
             mock.patch("deck.lab.optical_probe.backends.fcntl.ioctl", side_effect=fake_ioctl_streamon_ebusy), \
             mock.patch("deck.lab.optical_probe.backends.mmap.mmap", side_effect=fake_mmap_2):
            s2 = v2.read_sample(now=1_766_198_400.0)
        self.assertEqual(s2.status, STATUS_STANDBY)
        self.assertEqual(s2.reason, f"{optical_probe.REASON_V4L2_UNAVAILABLE}:ENOMEM")
        self.assertEqual(len(mmaps_2), 1)
        self.assertTrue(mmaps_2[0].closed)
        self.assertEqual(closed_2, [402])

    def test_v4l2_backend_mmap_runtime_eagain_ebusy_and_readwrite_precedence(self) -> None:
        dev_root = os.path.join(self.tmpdir, "dev_mmap_rt")
        os.makedirs(dev_root, exist_ok=True)
        node_path = os.path.join(dev_root, "video0")
        open(node_path, "wb").close()

        fourcc_yuyv = (
            ord("Y") | (ord("U") << 8) | (ord("Y") << 16) | (ord("V") << 24)
        )
        frame = bytes([100, 128] * 8)

        class _FakeMmap:
            def __init__(self, data: bytes) -> None:
                self._data = data
                self.closed = False

            def __getitem__(self, item):
                return self._data[item]

            def close(self) -> None:
                self.closed = True

        # Part A: EAGAIN keeps stream open, then EBUSY tears down cleanly
        state = {"dq_err": None, "streamoff_calls": 0, "closed_fds": [], "mmaps": []}

        def fake_ioctl_rt(_fd, req, buf, mutate=False):
            if req == probe.VIDIOC_QUERYCAP:
                caps = probe.V4L2_CAP_VIDEO_CAPTURE | probe.V4L2_CAP_STREAMING
                struct.pack_into(
                    "<16s32s32sIII", buf, 0, b"uvc", b"cam", b"bus", 1,
                    caps | probe.V4L2_CAP_DEVICE_CAPS, caps,
                )
                return 0
            if req == backends.VIDIOC_G_FMT:
                struct.pack_into(
                    "<IIIIII", buf, backends._V4L2_FMT_UNION_OFFSET,
                    4, 2, fourcc_yuyv, 0, 8, len(frame),
                )
                return 0
            if req == backends.VIDIOC_REQBUFS:
                cnt = struct.unpack_from("<I", buf, 0)[0]
                struct.pack_into("<I", buf, 0, cnt)
                return 0
            if req == backends.VIDIOC_QUERYBUF:
                idx = struct.unpack_from("<I", buf, 0)[0]
                struct.pack_into("<I", buf, backends._V4L2_BUF_M_OFFSET, idx * 4096)
                struct.pack_into("<I", buf, backends._V4L2_BUF_LENGTH_OFFSET, 4096)
                return 0
            if req in (backends.VIDIOC_QBUF, backends.VIDIOC_STREAMON):
                return 0
            if req == backends.VIDIOC_DQBUF:
                if state["dq_err"] is not None:
                    raise state["dq_err"]
                struct.pack_into("<I", buf, 0, 0)
                struct.pack_into("<I", buf, 8, len(frame))
                return 0
            if req == backends.VIDIOC_STREAMOFF:
                state["streamoff_calls"] += 1
                return 0
            raise AssertionError(f"Unexpected ioctl {req:#x}")

        def fake_mmap_rt(*_a, **_kw):
            mm = _FakeMmap(frame)
            state["mmaps"].append(mm)
            return mm

        v = backends.V4L2Backend(device_path=node_path)
        t0 = 1_766_198_400.0
        with mock.patch("deck.lab.optical_probe.backends.os.open", return_value=501), \
             mock.patch("deck.lab.optical_probe.backends.os.close", side_effect=state["closed_fds"].append), \
             mock.patch("deck.lab.optical_probe.backends.fcntl.ioctl", side_effect=fake_ioctl_rt), \
             mock.patch("deck.lab.optical_probe.backends.mmap.mmap", side_effect=fake_mmap_rt), \
             mock.patch("deck.lab.optical_probe.backends.select.select", return_value=([501], [], [])):
            s0 = v.read_sample(now=t0)
            self.assertEqual(s0.status, STATUS_LIVE)

            # EAGAIN -> read_timeout, stream remains open
            state["dq_err"] = OSError(errno.EAGAIN, "Resource temporarily unavailable")
            s_eagain = v.read_sample(now=t0 + 1.0)
            self.assertEqual(s_eagain.status, STATUS_STANDBY)
            self.assertIn("read_timeout", s_eagain.reason)
            self.assertEqual(state["streamoff_calls"], 0)
            self.assertEqual(state["closed_fds"], [])

            # EBUSY -> full teardown (STREAMOFF + unmap + close)
            state["dq_err"] = OSError(errno.EBUSY, "Device busy")
            s_ebusy = v.read_sample(now=t0 + 2.0)
            self.assertEqual(s_ebusy.status, STATUS_STANDBY)
            self.assertEqual(s_ebusy.reason, optical_probe.REASON_CAMERA_BUSY)
            self.assertEqual(state["streamoff_calls"], 1)
            self.assertTrue(all(mm.closed for mm in state["mmaps"]))
            self.assertEqual(state["closed_fds"], [501])

        # Part B: When both READWRITE and STREAMING are advertised, prefer READWRITE
        def fake_ioctl_both(_fd, req, buf, mutate=False):
            if req == probe.VIDIOC_QUERYCAP:
                caps = (
                    probe.V4L2_CAP_VIDEO_CAPTURE
                    | probe.V4L2_CAP_READWRITE
                    | probe.V4L2_CAP_STREAMING
                )
                struct.pack_into(
                    "<16s32s32sIII", buf, 0, b"both", b"cam", b"bus", 1,
                    caps | probe.V4L2_CAP_DEVICE_CAPS, caps,
                )
                return 0
            if req == backends.VIDIOC_G_FMT:
                struct.pack_into(
                    "<IIIIII", buf, backends._V4L2_FMT_UNION_OFFSET,
                    4, 2, fourcc_yuyv, 0, 8, len(frame),
                )
                return 0
            raise AssertionError(f"REQBUFS/streaming must not be used when READWRITE is present: {req:#x}")

        v_both = backends.V4L2Backend(device_path=node_path)
        with mock.patch("deck.lab.optical_probe.backends.os.open", return_value=502), \
             mock.patch("deck.lab.optical_probe.backends.os.close"), \
             mock.patch("deck.lab.optical_probe.backends.fcntl.ioctl", side_effect=fake_ioctl_both), \
             mock.patch("deck.lab.optical_probe.backends.select.select", return_value=([502], [], [])), \
             mock.patch("deck.lab.optical_probe.backends.os.read", return_value=frame):
            s_rw = v_both.read_sample(now=t0)
            v_both.close()
        self.assertEqual(s_rw.status, STATUS_LIVE)
        self.assertAlmostEqual(s_rw.mean_luma, 100.0, places=3)

    def test_auto_backend_sticky_latch_and_cooldown_reprobe(self) -> None:
        empty_dev = os.path.join(self.tmpdir, "empty_dev")
        os.makedirs(empty_dev, exist_ok=True)
        frame_path = os.path.join(self.bridge_dir, "optical_frame.json")
        t0 = 1_766_198_400.0

        auto = backends.AutoOpticalBackend(
            dev_root=empty_dev,
            bridge_dir=self.bridge_dir,
            stale_sec=10.0,
            v4l2_retry_cooldown_s=30.0,
        )

        v4l2_calls = [0]
        v4l2_live = [False]

        def fake_v4l2_read(now=None):
            v4l2_calls[0] += 1
            ts = t0 if now is None else float(now)
            if v4l2_live[0]:
                return backends.OpticalSample(
                    ts=ts,
                    status=STATUS_LIVE,
                    reason="OK",
                    backend="v4l2",
                    source="/dev/video1",
                    mean_luma=125.0,
                )
            return backends.OpticalSample(
                ts=ts,
                status=STATUS_STANDBY,
                reason=REASON_NO_CAMERA_NODES,
                backend="v4l2",
                source=None,
            )

        auto.v4l2.read_sample = fake_v4l2_read  # type: ignore[method-assign]

        # 5-poll sequence at 1 Hz while Camera2 bridge is live -> V4L2 probed at most once
        for i in range(5):
            now = t0 + float(i)
            with open(frame_path, "w", encoding="utf-8") as fh:
                json.dump({"ts": now, "mean_luma": 100.0 + i}, fh)
            s = auto.read_sample(now=now)
            self.assertEqual(s.status, STATUS_LIVE)
            self.assertEqual(s.backend, "camera2_bridge")
        self.assertEqual(v4l2_calls[0], 1)

        # Even after cooldown expires, do not re-probe V4L2 while bridge stays LIVE
        t_after_cd = t0 + 45.0
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": t_after_cd, "mean_luma": 110.0}, fh)
        s_still_live = auto.read_sample(now=t_after_cd)
        self.assertEqual(s_still_live.status, STATUS_LIVE)
        self.assertEqual(s_still_live.backend, "camera2_bridge")
        self.assertEqual(v4l2_calls[0], 1)

        # If bridge goes stale BEFORE cooldown expires, do not re-probe V4L2
        auto._v4l2_failed_at = t_after_cd
        s_stale_in_cd = auto.read_sample(now=t_after_cd + 15.0)
        self.assertEqual(s_stale_in_cd.status, STATUS_STANDBY)
        self.assertIn(REASON_BRIDGE_STALE, s_stale_in_cd.reason)
        self.assertEqual(v4l2_calls[0], 1)

        # Once cooldown expires AND bridge is missing/stale, re-probe V4L2
        os.remove(frame_path)
        v4l2_live[0] = True
        s_recovered = auto.read_sample(now=t_after_cd + 35.0)
        self.assertEqual(v4l2_calls[0], 2)
        self.assertEqual(s_recovered.status, STATUS_LIVE)
        self.assertEqual(s_recovered.backend, "v4l2")
        auto.close()

    def test_auto_backend_unlatches_on_all_non_stale_standby_reasons_after_cooldown(self) -> None:
        empty_dev = os.path.join(self.tmpdir, "empty_dev_non_stale")
        os.makedirs(empty_dev, exist_ok=True)
        frame_path = os.path.join(self.bridge_dir, "optical_frame.json")
        t0 = 1_766_198_400.0

        cases = [
            (
                "STANDBY_CAMERA_BUSY",
                lambda ts: json.dumps(
                    {"ts": ts, "status": "STANDBY", "reason": "STANDBY_CAMERA_BUSY"}
                ),
            ),
            (
                "STANDBY_CAMERA_ERROR",
                lambda ts: json.dumps(
                    {"ts": ts, "status": "STANDBY", "reason": "STANDBY_CAMERA_ERROR"}
                ),
            ),
            (
                "STANDBY_PERMISSION_DENIED",
                lambda ts: json.dumps(
                    {"ts": ts, "status": "STANDBY", "reason": "STANDBY_PERMISSION_DENIED"}
                ),
            ),
            (
                f"{REASON_BRIDGE_INVALID}:unexpected_status",
                lambda ts: json.dumps(
                    {"ts": ts, "status": "BOGUS_STATUS", "mean_luma": 100.0}
                ),
            ),
            (
                REASON_BRIDGE_INVALID,
                lambda _ts: "{corrupt-json",
            ),
        ]

        for expected_bridge_reason, make_payload in cases:
            with self.subTest(bridge_reason=expected_bridge_reason):
                auto = backends.AutoOpticalBackend(
                    dev_root=empty_dev,
                    bridge_dir=self.bridge_dir,
                    stale_sec=30.0,
                    v4l2_retry_cooldown_s=30.0,
                )
                v4l2_calls = [0]
                v4l2_live = [False]

                def fake_v4l2_read(now=None, _calls=v4l2_calls, _live=v4l2_live):
                    _calls[0] += 1
                    ts = t0 if now is None else float(now)
                    if _live[0]:
                        return backends.OpticalSample(
                            ts=ts,
                            status=STATUS_LIVE,
                            reason="OK",
                            backend="v4l2",
                            source="/dev/video1",
                            mean_luma=128.0,
                        )
                    return backends.OpticalSample(
                        ts=ts,
                        status=STATUS_STANDBY,
                        reason=REASON_NO_CAMERA_NODES,
                        backend="v4l2",
                        source=None,
                    )

                auto.v4l2.read_sample = fake_v4l2_read  # type: ignore[method-assign]

                # Latch onto bridge while V4L2 is unavailable
                with open(frame_path, "w", encoding="utf-8") as fh:
                    json.dump({"ts": t0, "mean_luma": 110.0}, fh)
                s_live = auto.read_sample(now=t0)
                self.assertEqual(s_live.status, STATUS_LIVE)
                self.assertEqual(s_live.backend, "camera2_bridge")
                self.assertTrue(auto._latched_to_bridge)
                self.assertEqual(v4l2_calls[0], 1)

                # While cooldown has not expired, do not probe V4L2 even if V4L2 is now live
                v4l2_live[0] = True
                t_in_cd = t0 + 10.0
                with open(frame_path, "w", encoding="utf-8") as fh:
                    fh.write(make_payload(t_in_cd))
                s_in_cd = auto.read_sample(now=t_in_cd)
                self.assertEqual(v4l2_calls[0], 1)
                self.assertEqual(s_in_cd.status, STATUS_STANDBY)
                self.assertEqual(
                    s_in_cd.reason,
                    f"{REASON_NO_BACKEND}:v4l2={REASON_NO_CAMERA_NODES},bridge={expected_bridge_reason}",
                )

                # Once cooldown expires, fresh non-stale standby/invalid payload unlatches and recovers V4L2
                t_after_cd = t0 + 35.0
                with open(frame_path, "w", encoding="utf-8") as fh:
                    fh.write(make_payload(t_after_cd))
                s_recovered = auto.read_sample(now=t_after_cd)
                self.assertEqual(v4l2_calls[0], 2)
                self.assertFalse(auto._latched_to_bridge)
                self.assertIsNone(auto._v4l2_failed_at)
                self.assertEqual(s_recovered.status, STATUS_LIVE)
                self.assertEqual(s_recovered.backend, "v4l2")
                self.assertEqual(s_recovered.source, "/dev/video1")
                auto.close()

    def test_auto_backend_unlatch_v4l2_failure_caps_reprobe_and_relatches_on_bridge_live(self) -> None:
        empty_dev = os.path.join(self.tmpdir, "empty_dev_relatch")
        os.makedirs(empty_dev, exist_ok=True)
        frame_path = os.path.join(self.bridge_dir, "optical_frame.json")
        t0 = 1_766_198_400.0

        auto = backends.AutoOpticalBackend(
            dev_root=empty_dev,
            bridge_dir=self.bridge_dir,
            stale_sec=30.0,
            v4l2_retry_cooldown_s=30.0,
        )
        v4l2_calls = [0]

        def fake_v4l2_standby(now=None):
            v4l2_calls[0] += 1
            return backends.OpticalSample(
                ts=t0 if now is None else float(now),
                status=STATUS_STANDBY,
                reason=REASON_NO_CAMERA_NODES,
                backend="v4l2",
                source=None,
            )

        auto.v4l2.read_sample = fake_v4l2_standby  # type: ignore[method-assign]

        # Initial poll latches onto camera2_bridge
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": t0, "mean_luma": 100.0}, fh)
        s0 = auto.read_sample(now=t0)
        self.assertEqual(s0.status, STATUS_LIVE)
        self.assertEqual(s0.backend, "camera2_bridge")
        self.assertTrue(auto._latched_to_bridge)
        self.assertEqual(v4l2_calls[0], 1)

        # After cooldown expires, bridge enters STANDBY_CAMERA_BUSY while V4L2 also fails
        t_unlatch = t0 + 35.0
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump(
                {"ts": t_unlatch, "status": "STANDBY", "reason": "STANDBY_CAMERA_BUSY"},
                fh,
            )
        s_unlatch = auto.read_sample(now=t_unlatch)
        self.assertEqual(v4l2_calls[0], 2)
        self.assertFalse(auto._latched_to_bridge)
        self.assertEqual(auto._v4l2_failed_at, t_unlatch)
        self.assertEqual(s_unlatch.status, STATUS_STANDBY)
        self.assertEqual(
            s_unlatch.reason,
            f"{REASON_NO_BACKEND}:v4l2={REASON_NO_CAMERA_NODES},bridge=STANDBY_CAMERA_BUSY",
        )

        # Repeated 1 Hz polls while both remain unavailable stay capped at 0 extra V4L2 probes within cooldown
        for offset in range(1, 11):
            ts = t_unlatch + float(offset)
            with open(frame_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {"ts": ts, "status": "STANDBY", "reason": "STANDBY_CAMERA_BUSY"},
                    fh,
                )
            s_wait = auto.read_sample(now=ts)
            self.assertEqual(s_wait.status, STATUS_STANDBY)
            self.assertIn(REASON_NO_BACKEND, s_wait.reason)
            self.assertIn("STANDBY_CAMERA_BUSY", s_wait.reason)
        self.assertEqual(v4l2_calls[0], 2)

        # Next cooldown expiry probes V4L2 exactly once more
        t_next_cd = t_unlatch + 31.0
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump(
                {"ts": t_next_cd, "status": "STANDBY", "reason": "STANDBY_CAMERA_BUSY"},
                fh,
            )
        s_reprobe = auto.read_sample(now=t_next_cd)
        self.assertEqual(v4l2_calls[0], 3)
        self.assertEqual(s_reprobe.status, STATUS_STANDBY)

        # Bridge returns LIVE -> re-latches automatically with 0 extra V4L2 probes
        t_relatch = t_next_cd + 5.0
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": t_relatch, "mean_luma": 135.0}, fh)
        s_relatch = auto.read_sample(now=t_relatch)
        self.assertEqual(v4l2_calls[0], 3)
        self.assertEqual(s_relatch.status, STATUS_LIVE)
        self.assertEqual(s_relatch.backend, "camera2_bridge")
        self.assertTrue(auto._latched_to_bridge)

        # Remains latched across subsequent LIVE polls even after cooldown expires
        t_after_relatch_cd = t_relatch + 40.0
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": t_after_relatch_cd, "mean_luma": 140.0}, fh)
        s_post = auto.read_sample(now=t_after_relatch_cd)
        self.assertEqual(v4l2_calls[0], 3)
        self.assertEqual(s_post.status, STATUS_LIVE)
        self.assertEqual(s_post.backend, "camera2_bridge")
        auto.close()

    def test_camera2_bridge_rejects_non_finite_and_sanitizes_out_of_range_scalars(self) -> None:
        backend = backends.Camera2BridgeBackend(
            bridge_dir=self.bridge_dir, stale_sec=30.0
        )
        frame_path = os.path.join(self.bridge_dir, "optical_frame.json")
        now = 1_766_198_400.0

        # Non-finite and negative timestamps must return STANDBY_BRIDGE_INVALID
        for raw_json in (
            '{"ts": NaN, "mean_luma": 120.0}',
            '{"ts": Infinity, "mean_luma": 120.0}',
            '{"ts": -Infinity, "mean_luma": 120.0}',
            '{"ts": -5.0, "mean_luma": 120.0}',
        ):
            with open(frame_path, "w", encoding="utf-8") as fh:
                fh.write(raw_json)
            sample = backend.read_sample(now=now)
            self.assertEqual(sample.status, STATUS_STANDBY, raw_json)
            self.assertTrue(
                sample.reason.startswith(REASON_BRIDGE_INVALID),
                f"Expected {REASON_BRIDGE_INVALID} for {raw_json}, got {sample.reason}",
            )

        # Non-finite mean_luma must return STANDBY_BRIDGE_INVALID
        for raw_json in (
            f'{{"ts": {now}, "mean_luma": NaN}}',
            f'{{"ts": {now}, "mean_luma": Infinity}}',
            f'{{"ts": {now}, "mean_luma": -Infinity}}',
        ):
            with open(frame_path, "w", encoding="utf-8") as fh:
                fh.write(raw_json)
            sample = backend.read_sample(now=now)
            self.assertEqual(sample.status, STATUS_STANDBY, raw_json)
            self.assertTrue(sample.reason.startswith(REASON_BRIDGE_INVALID))

        # Out-of-range or non-finite optional scalar fields are sanitized to None
        with open(frame_path, "w", encoding="utf-8") as fh:
            fh.write(
                f'{{"ts": {now}, "mean_luma": 120.0, '
                '"min_luma": -1.0, "max_luma": 300.0, "luma_std": -0.5, '
                '"motion_energy": -4.2, "max_pixel_delta": 260.0, '
                '"changed_fraction": 1.5}'
            )
        s_oob = backend.read_sample(now=now)
        self.assertEqual(s_oob.status, STATUS_LIVE)
        self.assertAlmostEqual(s_oob.mean_luma, 120.0, places=3)
        self.assertIsNone(s_oob.min_luma)
        self.assertIsNone(s_oob.max_luma)
        self.assertIsNone(s_oob.luma_std)
        self.assertIsNone(s_oob.motion_energy)
        self.assertIsNone(s_oob.max_pixel_delta)
        self.assertIsNone(s_oob.changed_fraction)

        with open(frame_path, "w", encoding="utf-8") as fh:
            fh.write(
                f'{{"ts": {now}, "mean_luma": 120.0, '
                '"min_luma": NaN, "max_luma": Infinity, "luma_std": Infinity, '
                '"motion_energy": NaN, "max_pixel_delta": -Infinity, '
                '"changed_fraction": -0.1}'
            )
        s_nan = backend.read_sample(now=now)
        self.assertEqual(s_nan.status, STATUS_LIVE)
        self.assertIsNone(s_nan.min_luma)
        self.assertIsNone(s_nan.max_luma)
        self.assertIsNone(s_nan.luma_std)
        self.assertIsNone(s_nan.motion_energy)
        self.assertIsNone(s_nan.max_pixel_delta)
        self.assertIsNone(s_nan.changed_fraction)

        # Valid boundary optional fields are preserved
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "ts": now,
                    "mean_luma": 120.0,
                    "min_luma": 0.0,
                    "max_luma": 255.0,
                    "luma_std": 0.0,
                    "motion_energy": 0.0,
                    "max_pixel_delta": 255.0,
                    "changed_fraction": 1.0,
                },
                fh,
            )
        s_ok = backend.read_sample(now=now)
        self.assertEqual(s_ok.status, STATUS_LIVE)
        self.assertEqual(s_ok.min_luma, 0.0)
        self.assertEqual(s_ok.max_luma, 255.0)
        self.assertEqual(s_ok.luma_std, 0.0)
        self.assertEqual(s_ok.motion_energy, 0.0)
        self.assertEqual(s_ok.max_pixel_delta, 255.0)
        self.assertEqual(s_ok.changed_fraction, 1.0)
        self.assertTrue(math.isfinite(s_ok.motion_energy))

    def test_camera2_bridge_rejects_symlinks_fifos_non_dir_and_preserves_fallback(self) -> None:
        now = 1_766_198_400.0

        # 1. Missing bridge_dir -> STANDBY_BRIDGE_MISSING
        missing_dir = os.path.join(self.tmpdir, "does_not_exist")
        b_missing = backends.Camera2BridgeBackend(bridge_dir=missing_dir, stale_sec=30.0)
        s_missing = b_missing.read_sample(now=now)
        self.assertEqual(s_missing.status, STATUS_STANDBY)
        self.assertEqual(s_missing.reason, REASON_BRIDGE_MISSING)

        # 2. Non-directory bridge_dir (regular file) -> STANDBY_BRIDGE_INVALID
        file_as_dir = os.path.join(self.tmpdir, "not_a_dir")
        with open(file_as_dir, "w", encoding="utf-8") as fh:
            fh.write("{}")
        b_file_dir = backends.Camera2BridgeBackend(bridge_dir=file_as_dir, stale_sec=30.0)
        s_file_dir = b_file_dir.read_sample(now=now)
        self.assertEqual(s_file_dir.status, STATUS_STANDBY)
        self.assertTrue(s_file_dir.reason.startswith(REASON_BRIDGE_INVALID))

        # 3. Symlinked bridge_dir pointing to a valid directory -> STANDBY_BRIDGE_INVALID
        real_dir = os.path.join(self.tmpdir, "real_bridge_dir")
        os.makedirs(real_dir, exist_ok=True)
        with open(os.path.join(real_dir, "optical_frame.json"), "w", encoding="utf-8") as fh:
            json.dump({"ts": now, "luma_grid": [100] * 16, "width": 4, "height": 4}, fh)
        link_dir = os.path.join(self.tmpdir, "symlink_bridge_dir")
        os.symlink(real_dir, link_dir)
        b_link_dir = backends.Camera2BridgeBackend(bridge_dir=link_dir, stale_sec=30.0)
        s_link_dir = b_link_dir.read_sample(now=now + 0.1)
        self.assertEqual(s_link_dir.status, STATUS_STANDBY)
        self.assertTrue(s_link_dir.reason.startswith(REASON_BRIDGE_INVALID))
        self.assertIsNone(s_link_dir.mean_luma)

        # 4. Fallback to frame_summary.json works when optical_frame.json is absent
        backend = backends.Camera2BridgeBackend(bridge_dir=self.bridge_dir, stale_sec=30.0)
        primary_path = os.path.join(self.bridge_dir, "optical_frame.json")
        fallback_path = os.path.join(self.bridge_dir, "frame_summary.json")
        with open(fallback_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": now, "mean_luma": 88.5}, fh)
        s_fallback = backend.read_sample(now=now + 0.1)
        self.assertEqual(s_fallback.status, STATUS_LIVE)
        self.assertEqual(s_fallback.source, fallback_path)
        self.assertAlmostEqual(s_fallback.mean_luma, 88.5, places=3)

        # Helper to seed motion history on optical_frame.json
        def _seed_live(ts_val: float, luma_val: int) -> None:
            if os.path.lexists(primary_path):
                os.unlink(primary_path)
            with open(primary_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "ts": ts_val,
                        "camera_id": "0",
                        "width": 4,
                        "height": 4,
                        "luma_grid": [luma_val] * 16,
                    },
                    fh,
                )
            seeded = backend.read_sample(now=ts_val + 0.1)
            self.assertEqual(seeded.status, STATUS_LIVE)

        # 5. Symlinked optical_frame.json fails closed immediately (no fallback to frame_summary.json)
        #    and resets motion history
        _seed_live(now + 1.0, 100)
        external_file = os.path.join(self.tmpdir, "external_secret.json")
        with open(external_file, "w", encoding="utf-8") as fh:
            json.dump({"ts": now + 2.0, "luma_grid": [180] * 16, "width": 4, "height": 4}, fh)
        os.unlink(primary_path)
        os.symlink(external_file, primary_path)
        s_sym = backend.read_sample(now=now + 2.1)
        self.assertEqual(s_sym.status, STATUS_STANDBY)
        self.assertTrue(s_sym.reason.startswith(REASON_BRIDGE_INVALID))
        self.assertEqual(s_sym.source, primary_path)
        self.assertIsNone(s_sym.mean_luma)

        # Next valid frame must have motion_energy=None (motion history reset)
        os.unlink(primary_path)
        with open(primary_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "ts": now + 3.0,
                    "camera_id": "0",
                    "width": 4,
                    "height": 4,
                    "luma_grid": [200] * 16,
                },
                fh,
            )
        s_after_sym = backend.read_sample(now=now + 3.1)
        self.assertEqual(s_after_sym.status, STATUS_LIVE)
        self.assertIsNone(s_after_sym.motion_energy)

        # 6. FIFO at optical_frame.json fails closed without blocking (no fallback)
        #    and resets motion history
        _seed_live(now + 4.0, 110)
        os.unlink(primary_path)
        os.mkfifo(primary_path)
        t_start = time.monotonic()
        s_fifo = backend.read_sample(now=now + 5.0)
        elapsed = time.monotonic() - t_start
        self.assertLess(elapsed, 2.0, "FIFO bridge read blocked unexpectedly")
        self.assertEqual(s_fifo.status, STATUS_STANDBY)
        self.assertTrue(s_fifo.reason.startswith(REASON_BRIDGE_INVALID))
        self.assertEqual(s_fifo.source, primary_path)
        self.assertIsNone(s_fifo.mean_luma)

        os.unlink(primary_path)
        with open(primary_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "ts": now + 6.0,
                    "camera_id": "0",
                    "width": 4,
                    "height": 4,
                    "luma_grid": [210] * 16,
                },
                fh,
            )
        s_after_fifo = backend.read_sample(now=now + 6.1)
        self.assertEqual(s_after_fifo.status, STATUS_LIVE)
        self.assertIsNone(s_after_fifo.motion_energy)

        # 7. Empty file -> STANDBY_BRIDGE_INVALID and resets motion history
        _seed_live(now + 7.0, 120)
        with open(primary_path, "w", encoding="utf-8") as fh:
            fh.write("")
        s_empty = backend.read_sample(now=now + 8.0)
        self.assertEqual(s_empty.status, STATUS_STANDBY)
        self.assertTrue(s_empty.reason.startswith(REASON_BRIDGE_INVALID))
        self.assertIsNone(s_empty.mean_luma)

        with open(primary_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "ts": now + 9.0,
                    "camera_id": "0",
                    "width": 4,
                    "height": 4,
                    "luma_grid": [220] * 16,
                },
                fh,
            )
        s_after_empty = backend.read_sample(now=now + 9.1)
        self.assertEqual(s_after_empty.status, STATUS_LIVE)
        self.assertIsNone(s_after_empty.motion_energy)

    def test_camera2_bridge_caps_post_open_file_growth(self) -> None:
        backend = backends.Camera2BridgeBackend(
            bridge_dir=self.bridge_dir, stale_sec=30.0, max_file_bytes=1024
        )
        frame_path = os.path.join(self.bridge_dir, "optical_frame.json")
        now = 1_766_198_400.0

        # Seed motion history with a valid frame
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "ts": now,
                    "camera_id": "0",
                    "width": 4,
                    "height": 4,
                    "luma_grid": [100] * 16,
                },
                fh,
            )
        s_seed = backend.read_sample(now=now + 0.1)
        self.assertEqual(s_seed.status, STATUS_LIVE)

        # Write a valid JSON payload larger than max_file_bytes (1024),
        # and simulate post-fstat growth by having os.fstat report st_size=128.
        oversized_doc = {
            "ts": now + 1.0,
            "camera_id": "0",
            "width": 4,
            "height": 4,
            "luma_grid": [180] * 16,
            "padding": "x" * 4000,
        }
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump(oversized_doc, fh)

        real_fstat = os.fstat

        def _fake_small_fstat(fd: int) -> os.stat_result:
            st = real_fstat(fd)
            return os.stat_result(
                (
                    st.st_mode,
                    st.st_ino,
                    st.st_dev,
                    st.st_nlink,
                    st.st_uid,
                    st.st_gid,
                    128,
                    st.st_atime,
                    st.st_mtime,
                    st.st_ctime,
                )
            )

        with mock.patch("deck.lab.optical_probe.backends.os.fstat", side_effect=_fake_small_fstat):
            s_grown = backend.read_sample(now=now + 1.1)

        self.assertEqual(s_grown.status, STATUS_STANDBY)
        self.assertEqual(s_grown.reason, f"{REASON_BRIDGE_INVALID}:size_1025")
        self.assertIsNone(s_grown.mean_luma)

        # Motion history must be reset after post-open oversize failure
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "ts": now + 2.0,
                    "camera_id": "0",
                    "width": 4,
                    "height": 4,
                    "luma_grid": [220] * 16,
                },
                fh,
            )
        s_after = backend.read_sample(now=now + 2.1)
        self.assertEqual(s_after.status, STATUS_LIVE)
        self.assertIsNone(s_after.motion_energy)

    def test_camera2_bridge_validates_explicit_frame_dimensions(self) -> None:
        backend = backends.Camera2BridgeBackend(
            bridge_dir=self.bridge_dir, stale_sec=30.0
        )
        frame_path = os.path.join(self.bridge_dir, "optical_frame.json")
        base_ts = 1_766_198_600.0

        # Omitted and None width/height remain allowed on both luma_grid and scalar payloads
        allowed_cases = [
            {"ts": base_ts, "luma_grid": [100] * 16},
            {"ts": base_ts + 1.0, "luma_grid": [110] * 16, "width": None, "height": None},
            {"ts": base_ts + 2.0, "mean_luma": 120.0},
            {"ts": base_ts + 3.0, "mean_luma": 125.0, "width": None, "height": None},
        ]
        for idx, doc in enumerate(allowed_cases):
            with open(frame_path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
            sample = backend.read_sample(now=doc["ts"] + 0.1)
            self.assertEqual(sample.status, STATUS_LIVE, f"case {idx}: {doc}")
            self.assertIsNone(sample.frame_width)
            self.assertIsNone(sample.frame_height)

        # Boolean, zero, negative, float, and string dimensions must fail closed
        # on both luma_grid and scalar summary payloads and reset motion history.
        invalid_dim_pairs = [
            (True, 4),
            (False, 4),
            (4, True),
            (4, False),
            (0, 4),
            (4, 0),
            (-10, 4),
            (4, -1),
            (4.0, 4),
            (4, "4"),
        ]
        step = 0
        for payload_kind in ("luma_grid", "scalar"):
            for bad_w, bad_h in invalid_dim_pairs:
                step += 1
                t_seed = base_ts + 10.0 + step * 3.0
                with open(frame_path, "w", encoding="utf-8") as fh:
                    json.dump(
                        {
                            "ts": t_seed,
                            "camera_id": "0",
                            "width": 4,
                            "height": 4,
                            "luma_grid": [100] * 16,
                        },
                        fh,
                    )
                s_seed = backend.read_sample(now=t_seed + 0.1)
                self.assertEqual(s_seed.status, STATUS_LIVE)

                t_bad = t_seed + 1.0
                bad_doc: dict = {
                    "ts": t_bad,
                    "camera_id": "0",
                    "width": bad_w,
                    "height": bad_h,
                }
                if payload_kind == "luma_grid":
                    bad_doc["luma_grid"] = [160] * 16
                else:
                    bad_doc["mean_luma"] = 160.0

                with open(frame_path, "w", encoding="utf-8") as fh:
                    json.dump(bad_doc, fh)
                s_bad = backend.read_sample(now=t_bad + 0.1)
                self.assertEqual(
                    s_bad.status,
                    STATUS_STANDBY,
                    f"expected STANDBY for {payload_kind} width={bad_w!r} height={bad_h!r}",
                )
                self.assertEqual(
                    s_bad.reason,
                    f"{REASON_BRIDGE_INVALID}:invalid_dimensions",
                    f"unexpected reason for {payload_kind} width={bad_w!r} height={bad_h!r}",
                )
                self.assertIsNone(s_bad.mean_luma)
                self.assertIsNone(s_bad.frame_width)
                self.assertIsNone(s_bad.frame_height)

                # Motion history must have been reset
                t_after = t_seed + 2.0
                with open(frame_path, "w", encoding="utf-8") as fh:
                    json.dump(
                        {
                            "ts": t_after,
                            "camera_id": "0",
                            "width": 4,
                            "height": 4,
                            "luma_grid": [220] * 16,
                        },
                        fh,
                    )
                s_after = backend.read_sample(now=t_after + 0.1)
                self.assertEqual(s_after.status, STATUS_LIVE)
                self.assertIsNone(
                    s_after.motion_energy,
                    f"motion history not reset for {payload_kind} width={bad_w!r} height={bad_h!r}",
                )

    def test_camera2_bridge_marks_duplicate_frames_path1_and_path2_and_preserves_auto_latch(self) -> None:
        frame_path = os.path.join(self.bridge_dir, "optical_frame.json")
        now = 1_766_198_400.0

        # Path 1 (luma_grid): repeated frame_ts sets is_duplicate=True, keeps STATUS_LIVE
        b1 = backends.Camera2BridgeBackend(bridge_dir=self.bridge_dir, stale_sec=30.0)
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": now, "luma_grid": [100] * 16}, fh)
        p1_a = b1.read_sample(now=now + 0.1)
        p1_b = b1.read_sample(now=now + 1.1)
        self.assertEqual(p1_a.status, STATUS_LIVE)
        self.assertFalse(p1_a.is_duplicate)
        self.assertEqual(p1_b.status, STATUS_LIVE)
        self.assertTrue(p1_b.is_duplicate)
        self.assertIsNone(p1_b.motion_energy)
        self.assertAlmostEqual(p1_b.mean_luma, 100.0, places=3)

        # STANDBY gap must not hide the next new frame
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": now + 2.0, "status": "STANDBY", "reason": "STANDBY_CAMERA_BUSY"}, fh)
        p1_standby = b1.read_sample(now=now + 2.1)
        self.assertEqual(p1_standby.status, STATUS_STANDBY)
        self.assertFalse(p1_standby.is_duplicate)

        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": now + 3.0, "luma_grid": [200] * 16}, fh)
        p1_next = b1.read_sample(now=now + 3.1)
        self.assertEqual(p1_next.status, STATUS_LIVE)
        self.assertFalse(p1_next.is_duplicate)
        self.assertIsNone(p1_next.motion_energy)
        self.assertIsNone(p1_next.changed_fraction)

        # Next static frame after baseline reports zero motion
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": now + 4.0, "luma_grid": [200] * 16}, fh)
        p1_static = b1.read_sample(now=now + 4.1)
        self.assertEqual(p1_static.status, STATUS_LIVE)
        self.assertFalse(p1_static.is_duplicate)
        self.assertEqual(p1_static.motion_energy, 0.0)
        self.assertEqual(p1_static.changed_fraction, 0.0)

        # Path 2 (scalar summary): repeated frame_ts sets is_duplicate=True, keeps scalars intact
        b2 = backends.Camera2BridgeBackend(bridge_dir=self.bridge_dir, stale_sec=30.0)
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": now + 10.0, "mean_luma": 120.0, "motion_energy": 1.0}, fh)
        p2_a = b2.read_sample(now=now + 10.1)
        p2_b = b2.read_sample(now=now + 11.1)
        self.assertEqual(p2_a.status, STATUS_LIVE)
        self.assertFalse(p2_a.is_duplicate)
        self.assertAlmostEqual(p2_a.motion_energy, 1.0, places=3)
        self.assertEqual(p2_b.status, STATUS_LIVE)
        self.assertTrue(p2_b.is_duplicate)
        self.assertAlmostEqual(p2_b.mean_luma, 120.0, places=3)
        self.assertAlmostEqual(p2_b.motion_energy, 1.0, places=3)

        # AutoOpticalBackend stays latched to camera2_bridge across duplicate polls
        empty_dev = os.path.join(self.tmpdir, "empty_dev_dup")
        os.makedirs(empty_dev, exist_ok=True)
        auto = backends.AutoOpticalBackend(
            dev_root=empty_dev,
            bridge_dir=self.bridge_dir,
            stale_sec=30.0,
            v4l2_retry_cooldown_s=0.0,
        )
        v4l2_calls = [0]

        def fake_v4l2_read(now=None):
            v4l2_calls[0] += 1
            return backends.OpticalSample(
                ts=float(now or 0.0),
                status=STATUS_STANDBY,
                reason=REASON_NO_CAMERA_NODES,
                backend="v4l2",
            )

        auto.v4l2.read_sample = fake_v4l2_read  # type: ignore[method-assign]
        a1 = auto.read_sample(now=now + 10.2)
        a2 = auto.read_sample(now=now + 11.2)
        a3 = auto.read_sample(now=now + 12.2)
        self.assertEqual(v4l2_calls[0], 1)
        self.assertEqual(a1.status, STATUS_LIVE)
        self.assertFalse(a1.is_duplicate)
        self.assertEqual(a2.status, STATUS_LIVE)
        self.assertTrue(a2.is_duplicate)
        self.assertEqual(a3.status, STATUS_LIVE)
        self.assertTrue(a3.is_duplicate)
        auto.close()

    def test_correlator_deduplicates_path1_uneven_polling_and_preserves_buffer(self) -> None:
        # Reproduction from commit 40f6e95: uneven Path 1 polling (1x luma=100, 5x luma=200)
        # previously biased mean_luma to 183.3333 instead of 150.0.
        frame_path = os.path.join(self.bridge_dir, "optical_frame.json")
        t0 = 1_766_198_400.0
        backend = backends.Camera2BridgeBackend(bridge_dir=self.bridge_dir, stale_sec=30.0)
        corr = correlator.OpticalWitnessCorrelator(window_sec=15.0)

        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": t0, "luma_grid": [100] * 16}, fh)
        corr.add_sample(backend.read_sample(now=t0 + 0.1).to_dict())

        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": t0 + 1.0, "luma_grid": [200] * 16}, fh)
        for i in range(5):
            corr.add_sample(backend.read_sample(now=t0 + 1.1 + i).to_dict())

        self.assertEqual(corr.sample_count(), 2)
        rec = corr.correlate_alert(
            {"ts": t0 + 0.5, "rule": "EVIL_TWIN", "sev": "HIGH", "key": "k1"},
            now=t0 + 6.0,
        )
        self.assertTrue(rec["optical_window"]["correlated"])
        self.assertEqual(rec["optical_window"]["sample_count"], 2)
        self.assertAlmostEqual(rec["optical_window"]["mean_luma"], 150.0, places=4)

        # Legacy dicts without is_duplicate and out-of-order replays are also deduplicated
        legacy_corr = correlator.OpticalWitnessCorrelator(window_sec=15.0, max_samples=16)
        legacy_corr.add_sample(
            {"ts": t0, "status": STATUS_LIVE, "backend": "camera2_bridge", "mean_luma": 100.0}
        )
        for _ in range(25):
            legacy_corr.add_sample(
                {"ts": t0 + 1.0, "status": STATUS_LIVE, "backend": "camera2_bridge", "mean_luma": 200.0}
            )
        # Out-of-order duplicate of t0 should still be deduplicated in correlate_alert
        legacy_corr.add_sample(
            {"ts": t0, "status": STATUS_LIVE, "backend": "camera2_bridge", "mean_luma": 100.0}
        )
        self.assertEqual(legacy_corr.sample_count(), 3)
        legacy_rec = legacy_corr.correlate_alert(
            {"ts": t0 + 0.5, "rule": "EVIL_TWIN", "sev": "HIGH", "key": "k2"},
            now=t0 + 2.0,
        )
        self.assertEqual(legacy_rec["optical_window"]["sample_count"], 2)
        self.assertAlmostEqual(legacy_rec["optical_window"]["mean_luma"], 150.0, places=4)

    def test_camera2_bridge_resets_motion_history_on_standby_camera_switch_gap_close_and_path2(self) -> None:
        frame_path = os.path.join(self.bridge_dir, "optical_frame.json")
        t = 1_766_198_400.0
        backend = backends.Camera2BridgeBackend(
            bridge_dir=self.bridge_dir,
            stale_sec=30.0,
            max_frame_gap_s=10.0,
        )

        def write_grid(ts: float, val: int, camera_id: str = "0") -> None:
            with open(frame_path, "w", encoding="utf-8") as fh:
                json.dump({"ts": ts, "camera_id": camera_id, "luma_grid": [val] * 16}, fh)

        # Baseline + real motion before any outage
        write_grid(t, 50, "0")
        s0 = backend.read_sample(now=t + 0.1)
        self.assertEqual(s0.status, STATUS_LIVE)
        self.assertIsNone(s0.motion_energy)

        write_grid(t + 1.0, 80, "0")
        s1 = backend.read_sample(now=t + 1.1)
        self.assertAlmostEqual(s1.motion_energy, 30.0, places=3)

        # 1. Missing bridge STANDBY resets motion history
        os.remove(frame_path)
        sb_missing = backend.read_sample(now=t + 2.0)
        self.assertEqual(sb_missing.status, STATUS_STANDBY)
        write_grid(t + 3.0, 200, "0")
        r_after_missing = backend.read_sample(now=t + 3.1)
        self.assertEqual(r_after_missing.status, STATUS_LIVE)
        self.assertIsNone(r_after_missing.motion_energy)
        self.assertIsNone(r_after_missing.changed_fraction)
        write_grid(t + 4.0, 200, "0")
        r_static_1 = backend.read_sample(now=t + 4.1)
        self.assertEqual(r_static_1.motion_energy, 0.0)
        self.assertEqual(r_static_1.changed_fraction, 0.0)

        # 2. Transient invalid JSON STANDBY resets motion history while preserving duplicate detection
        with open(frame_path, "w", encoding="utf-8") as fh:
            fh.write("{corrupt")
        sb_invalid = backend.read_sample(now=t + 4.2)
        self.assertEqual(sb_invalid.status, STATUS_STANDBY)
        # Same frame (ts=t+4.0, camera_id="0") back on disk is still detected as duplicate
        write_grid(t + 4.0, 200, "0")
        dup_after_err = backend.read_sample(now=t + 4.3)
        self.assertEqual(dup_after_err.status, STATUS_LIVE)
        self.assertTrue(dup_after_err.is_duplicate)
        self.assertIsNone(dup_after_err.motion_energy)
        # Next new frame starts fresh baseline (no diff against pre-error luma)
        write_grid(t + 5.0, 50, "0")
        r_after_err = backend.read_sample(now=t + 5.1)
        self.assertFalse(r_after_err.is_duplicate)
        self.assertIsNone(r_after_err.motion_energy)

        # 3. camera_id switch (even at the same timestamp) is not duplicate and resets motion history
        write_grid(t + 5.0, 170, "1")
        r_cam_same_ts = backend.read_sample(now=t + 5.2)
        self.assertEqual(r_cam_same_ts.status, STATUS_LIVE)
        self.assertFalse(r_cam_same_ts.is_duplicate)
        self.assertEqual(r_cam_same_ts.camera_id, "1")
        self.assertIsNone(r_cam_same_ts.motion_energy)
        write_grid(t + 6.0, 170, "1")
        r_cam_static = backend.read_sample(now=t + 6.1)
        self.assertEqual(r_cam_static.motion_energy, 0.0)
        self.assertEqual(r_cam_static.changed_fraction, 0.0)

        # camera_id switch at advancing timestamp resets motion history
        write_grid(t + 7.0, 30, "0")
        r_cam_switch = backend.read_sample(now=t + 7.1)
        self.assertEqual(r_cam_switch.status, STATUS_LIVE)
        self.assertIsNone(r_cam_switch.motion_energy)

        # 4. Excessive frame gap (> max_frame_gap_s=10.0) resets motion history
        write_grid(t + 20.0, 190, "0")
        r_gap = backend.read_sample(now=t + 20.1)
        self.assertEqual(r_gap.status, STATUS_LIVE)
        self.assertIsNone(r_gap.motion_energy)
        write_grid(t + 21.0, 190, "0")
        r_gap_static = backend.read_sample(now=t + 21.1)
        self.assertEqual(r_gap_static.motion_energy, 0.0)

        # 5. Backward timestamp resets motion history
        write_grid(t + 19.0, 40, "0")
        r_back = backend.read_sample(now=t + 21.5)
        self.assertEqual(r_back.status, STATUS_LIVE)
        self.assertIsNone(r_back.motion_energy)
        write_grid(t + 20.0, 40, "0")
        r_back_static = backend.read_sample(now=t + 22.0)
        self.assertEqual(r_back_static.motion_energy, 0.0)

        # 6. close() resets motion history
        backend.close()
        write_grid(t + 21.0, 210, "0")
        r_after_close = backend.read_sample(now=t + 22.5)
        self.assertEqual(r_after_close.status, STATUS_LIVE)
        self.assertIsNone(r_after_close.motion_energy)
        write_grid(t + 22.0, 210, "0")
        r_close_static = backend.read_sample(now=t + 23.0)
        self.assertEqual(r_close_static.motion_energy, 0.0)

        # 7. Path 1 -> Path 2 -> Path 1 transition clears pre-scalar luma grid
        with open(frame_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": t + 23.0, "camera_id": "0", "mean_luma": 120.0, "motion_energy": 0.0}, fh)
        r_path2 = backend.read_sample(now=t + 23.1)
        self.assertEqual(r_path2.status, STATUS_LIVE)
        write_grid(t + 24.0, 60, "0")
        r_back_to_p1 = backend.read_sample(now=t + 24.1)
        self.assertEqual(r_back_to_p1.status, STATUS_LIVE)
        self.assertIsNone(r_back_to_p1.motion_energy)
        write_grid(t + 25.0, 60, "0")
        r_p1_static = backend.read_sample(now=t + 25.1)
        self.assertEqual(r_p1_static.motion_energy, 0.0)
        self.assertEqual(r_p1_static.changed_fraction, 0.0)

    def test_camera2_bridge_outage_recovery_rejects_false_motion_spike_and_correlator_peak(self) -> None:
        frame_path = os.path.join(self.bridge_dir, "optical_frame.json")
        t0 = 1_766_198_400.0
        backend = backends.Camera2BridgeBackend(bridge_dir=self.bridge_dir, stale_sec=30.0)
        corr = correlator.OpticalWitnessCorrelator(window_sec=15.0)
        samples: List[Dict[str, Any]] = []

        # Pre-outage static dark scene (luma=50)
        for i in range(3):
            ts = t0 + float(i)
            with open(frame_path, "w", encoding="utf-8") as fh:
                json.dump({"ts": ts, "camera_id": "0", "luma_grid": [50] * 16}, fh)
            s = backend.read_sample(now=ts + 0.1).to_dict()
            samples.append(s)
            corr.add_sample(s)

        # 10-minute STANDBY outage (stale bridge file)
        stale_sample = backend.read_sample(now=t0 + 600.0)
        self.assertEqual(stale_sample.status, STATUS_STANDBY)
        self.assertEqual(stale_sample.reason, REASON_BRIDGE_STALE)
        samples.append(stale_sample.to_dict())

        # Post-outage static lit scene (luma=150) — zero real motion
        t_resume = t0 + 601.0
        for i in range(4):
            ts = t_resume + float(i)
            with open(frame_path, "w", encoding="utf-8") as fh:
                json.dump({"ts": ts, "camera_id": "0", "luma_grid": [150] * 16}, fh)
            s = backend.read_sample(now=ts + 0.1).to_dict()
            samples.append(s)
            corr.add_sample(s)

        # First resumed frame establishes fresh baseline; subsequent static frames report 0.0
        resumed_live = [s for s in samples if s["status"] == STATUS_LIVE and s["ts"] >= t_resume]
        self.assertIsNone(resumed_live[0]["motion_energy"])
        self.assertIsNone(resumed_live[0]["changed_fraction"])
        for s in resumed_live[1:]:
            self.assertEqual(s["motion_energy"], 0.0)
            self.assertEqual(s["changed_fraction"], 0.0)

        # Stage B verifier must reject (no fabricated spike)
        spike_check = verify.verify_motion_energy_spike(samples)
        self.assertFalse(spike_check["passed"])
        self.assertEqual(spike_check["peak_motion_energy"], 0.0)

        # Correlator must report peak_motion_energy == 0.0 (not 100.0)
        witness_rec = corr.correlate_alert(
            {"ts": t_resume + 1.5, "rule": "EVIL_TWIN", "sev": "HIGH", "key": "k_outage"},
            now=t_resume + 5.0,
        )
        self.assertTrue(witness_rec["optical_window"]["correlated"])
        self.assertEqual(witness_rec["optical_window"]["peak_motion_energy"], 0.0)
        self.assertEqual(witness_rec["optical_window"]["mean_motion_energy"], 0.0)

    def test_v4l2_backend_resets_motion_history_on_close_errors_device_switch_and_gaps(self) -> None:
        dev_root = os.path.join(self.tmpdir, "dev_reset")
        os.makedirs(dev_root, exist_ok=True)
        node0 = os.path.join(dev_root, "video0")
        node1 = os.path.join(dev_root, "video1")
        open(node0, "wb").close()
        open(node1, "wb").close()

        fourcc_yuyv = (
            ord("Y") | (ord("U") << 8) | (ord("Y") << 16) | (ord("V") << 24)
        )

        def make_yuyv_frame(luma_val: int) -> bytes:
            # 4x2 YUYV frame (16 bytes)
            return bytes([luma_val, 128] * 8)

        state: Dict[str, Any] = {
            "next_fd": 300,
            "fd_to_path": {},
            "open_allowed": {node0, node1},
            "select_ready": True,
            "read_error": None,
            "frame_bytes": make_yuyv_frame(50),
        }

        def fake_open(path, _flags):
            if path not in state["open_allowed"]:
                raise OSError(errno.EBUSY, "Device or resource busy")
            fd = state["next_fd"]
            state["next_fd"] += 1
            state["fd_to_path"][fd] = path
            return fd

        def fake_close(fd):
            state["fd_to_path"].pop(fd, None)

        def fake_ioctl(_fd, req, buf, mutate=False):
            if req == probe.VIDIOC_QUERYCAP:
                caps_flags = probe.V4L2_CAP_VIDEO_CAPTURE | probe.V4L2_CAP_READWRITE
                struct.pack_into(
                    "<16s32s32sIII",
                    buf,
                    0,
                    b"testdrv",
                    b"testcard",
                    b"bus0",
                    0x00010000,
                    caps_flags | probe.V4L2_CAP_DEVICE_CAPS,
                    caps_flags,
                )
                return 0
            if req == backends.VIDIOC_G_FMT:
                struct.pack_into(
                    "<IIIIII",
                    buf,
                    backends._V4L2_FMT_UNION_OFFSET,
                    4,
                    2,
                    fourcc_yuyv,
                    0,
                    8,
                    16,
                )
                return 0
            raise AssertionError(f"Unexpected ioctl {req}")

        def fake_select(rlist, _wlist, _xlist, _timeout):
            return (rlist, [], []) if state["select_ready"] else ([], [], [])

        def fake_read(_fd, _size):
            if state["read_error"] is not None:
                raise state["read_error"]
            return state["frame_bytes"]

        v = backends.V4L2Backend(dev_root=dev_root, max_frame_gap_s=10.0)
        t = 1_766_198_400.0

        with mock.patch("deck.lab.optical_probe.backends.os.open", side_effect=fake_open), \
             mock.patch("deck.lab.optical_probe.backends.os.close", side_effect=fake_close), \
             mock.patch("deck.lab.optical_probe.backends.fcntl.ioctl", side_effect=fake_ioctl), \
             mock.patch("deck.lab.optical_probe.backends.select.select", side_effect=fake_select), \
             mock.patch("deck.lab.optical_probe.backends.os.read", side_effect=fake_read):
            # Initial baseline + normal motion
            s0 = v.read_sample(now=t)
            self.assertEqual(s0.status, STATUS_LIVE)
            self.assertEqual(s0.source, node0)
            self.assertIsNone(s0.motion_energy)

            state["frame_bytes"] = make_yuyv_frame(90)
            s1 = v.read_sample(now=t + 1.0)
            self.assertAlmostEqual(s1.motion_energy, 40.0, places=3)

            # 1. close() resets motion history
            v.close()
            state["frame_bytes"] = make_yuyv_frame(200)
            s_close = v.read_sample(now=t + 2.0)
            self.assertEqual(s_close.status, STATUS_LIVE)
            self.assertIsNone(s_close.motion_energy)
            s_close_static = v.read_sample(now=t + 3.0)
            self.assertEqual(s_close_static.motion_energy, 0.0)
            self.assertEqual(s_close_static.changed_fraction, 0.0)

            # 2. read_timeout resets motion history
            state["select_ready"] = False
            sb_timeout = v.read_sample(now=t + 4.0)
            self.assertEqual(sb_timeout.status, STATUS_STANDBY)
            self.assertIn("read_timeout", sb_timeout.reason)
            state["select_ready"] = True
            state["frame_bytes"] = make_yuyv_frame(40)
            s_timeout = v.read_sample(now=t + 5.0)
            self.assertEqual(s_timeout.status, STATUS_LIVE)
            self.assertIsNone(s_timeout.motion_energy)
            s_timeout_static = v.read_sample(now=t + 6.0)
            self.assertEqual(s_timeout_static.motion_energy, 0.0)

            # 3. OSError (EBUSY) resets motion history and closes fd
            state["read_error"] = OSError(errno.EBUSY, "Device busy")
            sb_err = v.read_sample(now=t + 7.0)
            self.assertEqual(sb_err.status, STATUS_STANDBY)
            self.assertEqual(sb_err.reason, optical_probe.REASON_CAMERA_BUSY)
            state["read_error"] = None
            state["frame_bytes"] = make_yuyv_frame(180)
            s_err = v.read_sample(now=t + 8.0)
            self.assertEqual(s_err.status, STATUS_LIVE)
            self.assertIsNone(s_err.motion_energy)
            s_err_static = v.read_sample(now=t + 9.0)
            self.assertEqual(s_err_static.motion_energy, 0.0)

            # 4. Short/corrupt frame resets motion history
            state["frame_bytes"] = b"\x00\x01"
            sb_short = v.read_sample(now=t + 10.0)
            self.assertEqual(sb_short.status, STATUS_STANDBY)
            self.assertIn("unsupported_or_short_frame", sb_short.reason)
            state["frame_bytes"] = make_yuyv_frame(60)
            s_short = v.read_sample(now=t + 11.0)
            self.assertEqual(s_short.status, STATUS_LIVE)
            self.assertIsNone(s_short.motion_energy)
            s_short_static = v.read_sample(now=t + 12.0)
            self.assertEqual(s_short_static.motion_energy, 0.0)

            # 5. Device switch (video0 -> video1) resets motion history even without STANDBY
            v._active_path = node1
            state["frame_bytes"] = make_yuyv_frame(210)
            s_switch = v.read_sample(now=t + 13.0)
            self.assertEqual(s_switch.status, STATUS_LIVE)
            self.assertEqual(s_switch.source, node1)
            self.assertIsNone(s_switch.motion_energy)
            s_switch_static = v.read_sample(now=t + 14.0)
            self.assertEqual(s_switch_static.motion_energy, 0.0)

            # 6. Backward timestamp resets motion history
            state["frame_bytes"] = make_yuyv_frame(30)
            s_back = v.read_sample(now=t + 13.5)
            self.assertEqual(s_back.status, STATUS_LIVE)
            self.assertIsNone(s_back.motion_energy)

            # 7. Excessive frame gap (> max_frame_gap_s=10.0) resets motion history
            state["frame_bytes"] = make_yuyv_frame(190)
            s_gap = v.read_sample(now=t + 30.0)
            self.assertEqual(s_gap.status, STATUS_LIVE)
            self.assertIsNone(s_gap.motion_energy)
            s_gap_static = v.read_sample(now=t + 31.0)
            self.assertEqual(s_gap_static.motion_energy, 0.0)
            self.assertEqual(s_gap_static.changed_fraction, 0.0)

            v.close()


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

        cap_bytes = witness.MIN_TOTAL_JSONL_BYTES
        worker = witness.OpticalWitnessWorker(
            runtime_dir=self.runtime_dir,
            watchdog_state_path=str(self.wd_path),
            interval_sec=0.05,
            max_total_bytes=4096,
            env={ENV_OPT_IN: "1"},
            backend=FastStaticBackend(),
        )
        # Sub-floor caps clamp to MIN_TOTAL_JSONL_BYTES to keep both rotating
        # streams above the rotation-safe segment floor (backup_count=2).
        self.assertEqual(worker.max_total_bytes, cap_bytes)
        self.assertEqual(
            worker.samples_writer.max_total_bytes + worker.witness_writer.max_total_bytes,
            cap_bytes,
        )
        # Override sleep to avoid waiting during 60 cycles
        worker.interval_sec = 0.001
        summary = worker.run(max_cycles=60)
        self.assertEqual(summary["cycles"], 60)
        self.assertEqual(summary["storage_cap_bytes"], cap_bytes)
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

    def test_sigterm_wakes_long_interval_promptly(self) -> None:
        env = dict(os.environ)
        env[ENV_OPT_IN] = "1"
        lock_path = self.runtime_dir / "optical_probe.lock"
        state_path = self.runtime_dir / "optical_state.json"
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
                "30.0",
                "--json",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.time() + 5.0
            while time.time() < deadline and not state_path.exists():
                time.sleep(0.05)
            self.assertTrue(state_path.exists(), "Worker did not finish first cycle")
            t_term = time.monotonic()
            proc.terminate()
            out, err = proc.communicate(timeout=5.0)
            elapsed = time.monotonic() - t_term
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)

        self.assertEqual(proc.returncode, 0, f"Unexpected stderr: {err}")
        self.assertLess(elapsed, 3.0, f"SIGTERM wakeup took too long: {elapsed:.2f}s")
        summary = json.loads(out)
        self.assertTrue(summary["stopped_by_signal"])
        self.assertEqual(summary["cycles"], 1)
        self.assertFalse(runtime.is_lock_held(lock_path))

    def test_early_sigterm_during_lock_acquire_skips_cycles_and_restores_handlers(self) -> None:
        orig_sigterm = signal.getsignal(signal.SIGTERM)
        orig_sigint = signal.getsignal(signal.SIGINT)
        orig_try_acquire = runtime.LabInstanceLock.try_acquire

        def try_acquire_then_sigterm(lock_self):
            res = orig_try_acquire(lock_self)
            os.kill(os.getpid(), signal.SIGTERM)
            return res

        worker = witness.OpticalWitnessWorker(
            runtime_dir=self.runtime_dir,
            bridge_dir=str(self.bridge_dir),
            watchdog_state_path=str(self.wd_path),
            interval_sec=10.0,
            env={ENV_OPT_IN: "1"},
        )
        with mock.patch.object(
            runtime.LabInstanceLock, "try_acquire", autospec=True, side_effect=try_acquire_then_sigterm
        ):
            summary = worker.run(max_cycles=5)

        self.assertEqual(summary["status"], STATUS_STANDBY)
        self.assertEqual(summary["reason"], "STOPPED")
        self.assertTrue(summary["stopped_by_signal"])
        self.assertEqual(summary["cycles"], 0)
        self.assertFalse(runtime.is_lock_held(self.runtime_dir / "optical_probe.lock"))
        self.assertEqual(signal.getsignal(signal.SIGTERM), orig_sigterm)
        self.assertEqual(signal.getsignal(signal.SIGINT), orig_sigint)

    def test_signal_handlers_restored_on_lock_contention_and_non_main_thread_safe(self) -> None:
        orig_sigterm = signal.getsignal(signal.SIGTERM)
        orig_sigint = signal.getsignal(signal.SIGINT)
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
            self.assertEqual(summary["reason"], REASON_LOCK_CONTENDED)
        self.assertEqual(signal.getsignal(signal.SIGTERM), orig_sigterm)
        self.assertEqual(signal.getsignal(signal.SIGINT), orig_sigint)

        # Running in a non-main thread should handle ValueError from signal.signal cleanly
        thread_result: dict = {}
        thread_error: list = []

        def _run_in_thread() -> None:
            try:
                w = witness.OpticalWitnessWorker(
                    runtime_dir=self.runtime_dir,
                    bridge_dir=str(self.bridge_dir),
                    watchdog_state_path=str(self.wd_path),
                    env={ENV_OPT_IN: "1"},
                )
                thread_result["summary"] = w.run(once=True)
            except BaseException as exc:
                thread_error.append(exc)

        t = threading.Thread(target=_run_in_thread)
        t.start()
        t.join(timeout=5.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(thread_error, [])
        self.assertEqual(thread_result["summary"]["cycles"], 1)
        self.assertFalse(runtime.is_lock_held(self.runtime_dir / "optical_probe.lock"))

    def test_witness_skips_duplicate_bridge_frames_keeps_heartbeat_and_passes_path2_verify(self) -> None:
        # Reproduction from commit 40f6e95: 2 real Path 2 frames polled across 13 cycles
        # (1x static floor motion_energy=1.0, 12x hand-wave spike motion_energy=50.0).
        frame_path = self.bridge_dir / "optical_frame.json"
        base_ts = time.time()

        class Path2SlowBridgeBackend(backends.BaseOpticalBackend):
            name = "camera2_bridge"

            def __init__(self, fpath: Path, wd_path: Path, t0: float) -> None:
                self.fpath = fpath
                self.wd_path = wd_path
                self.t0 = t0
                self.inner = backends.Camera2BridgeBackend(
                    bridge_dir=str(fpath.parent), stale_sec=60.0
                )
                self.step = 0

            def read_sample(self, now=None):
                poll_ts = self.t0 + float(self.step)
                if self.step == 0:
                    with open(self.fpath, "w", encoding="utf-8") as fh:
                        json.dump(
                            {
                                "ts": self.t0,
                                "mean_luma": 120.0,
                                "motion_energy": 1.0,
                            },
                            fh,
                        )
                elif self.step == 1:
                    with open(self.fpath, "w", encoding="utf-8") as fh:
                        json.dump(
                            {
                                "ts": self.t0 + 1.0,
                                "mean_luma": 60.0,
                                "motion_energy": 50.0,
                            },
                            fh,
                        )
                elif self.step == 6:
                    # Emit an RF alert during a duplicate poll cycle
                    iso_ts = time.strftime(
                        "%Y-%m-%dT%H:%M:%S+0000", time.gmtime(self.t0 + 1.0)
                    )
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
                                        "key": "EVIL_TWIN:dup-cycle",
                                        "data": "dup-cycle-test",
                                    }
                                ],
                            },
                            fh,
                        )
                self.step += 1
                return self.inner.read_sample(now=poll_ts)

        worker = witness.OpticalWitnessWorker(
            runtime_dir=self.runtime_dir,
            watchdog_state_path=str(self.wd_path),
            interval_sec=0.05,
            max_total_bytes=64 * 1024,
            env={ENV_OPT_IN: "1"},
            backend=Path2SlowBridgeBackend(frame_path, self.wd_path, base_ts),
        )
        worker.interval_sec = 0.001
        summary = worker.run(max_cycles=13)

        self.assertEqual(summary["status"], STATUS_LIVE)
        self.assertEqual(summary["cycles"], 13)
        self.assertEqual(summary["live_samples"], 2)
        self.assertEqual(summary["duplicate_samples"], 11)
        self.assertEqual(summary["witness_records"], 1)

        # optical_samples.jsonl contains only the 2 unique frames
        logged = verify.load_jsonl_stream(str(self.runtime_dir / "optical_samples.jsonl"))
        self.assertEqual(len(logged), 2)

        # optical_state.json heartbeat stayed LIVE and updated on all 13 cycles
        with open(self.runtime_dir / "optical_state.json", "r", encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["status"], STATUS_LIVE)
        self.assertEqual(state["cycles"], 13)
        self.assertEqual(state["live_samples"], 2)
        self.assertEqual(state["duplicate_samples"], 11)
        self.assertTrue(state["last_sample"]["is_duplicate"])

        # verify.py passes all 4 checks with true SNR = 50.0
        report = verify.run_verification(
            samples_jsonl=str(self.runtime_dir / "optical_samples.jsonl"),
            witness_jsonl=str(self.runtime_dir / "optical_witness.jsonl"),
            lock_file=str(self.runtime_dir / "optical_probe.lock"),
            max_total_bytes=64 * 1024,
        )
        self.assertTrue(report["passed"], f"Expected PASS, got: {report}")
        motion_chk = report["checks"]["motion_energy_spike"]
        self.assertEqual(motion_chk["sample_count"], 2)
        self.assertAlmostEqual(motion_chk["static_floor"], 1.0, places=3)
        self.assertAlmostEqual(motion_chk["peak_motion_energy"], 50.0, places=3)
        self.assertAlmostEqual(motion_chk["snr"], 50.0, places=3)

    def test_verify_deduplicates_legacy_unfiltered_jsonl_logs(self) -> None:
        # Existing JSONL logs produced before deduplication lack is_duplicate
        t0 = 1_766_198_400.0
        legacy_samples = [
            {
                "ts": t0,
                "status": STATUS_LIVE,
                "backend": "camera2_bridge",
                "mean_luma": 120.0,
                "motion_energy": 1.0,
            }
        ] + [
            {
                "ts": t0 + 1.0,
                "status": STATUS_LIVE,
                "backend": "camera2_bridge",
                "mean_luma": 60.0,
                "motion_energy": 50.0,
            }
            for _ in range(12)
        ]

        motion_res = verify.verify_motion_energy_spike(legacy_samples)
        self.assertTrue(motion_res["passed"], f"Expected PASS, got: {motion_res}")
        self.assertEqual(motion_res["sample_count"], 2)
        self.assertAlmostEqual(motion_res["static_floor"], 1.0, places=3)
        self.assertAlmostEqual(motion_res["peak_motion_energy"], 50.0, places=3)
        self.assertAlmostEqual(motion_res["snr"], 50.0, places=3)

        luma_res = verify.verify_luminance_delta(legacy_samples)
        self.assertTrue(luma_res["passed"])
        self.assertEqual(luma_res["sample_count"], 2)
        self.assertAlmostEqual(luma_res["delta_luma"], 60.0, places=3)

    def test_verify_luminance_and_motion_reject_non_finite_and_bool_values(self) -> None:
        t0 = 1_766_198_400.0
        bad_values = [float("inf"), float("-inf"), float("nan"), True, False]

        # 1. All-corrupt streams (plus a single valid baseline) must FAIL cleanly
        for idx, bad in enumerate(bad_values):
            samples = [
                {
                    "ts": t0 + idx * 10.0,
                    "status": STATUS_LIVE,
                    "backend": "camera2_bridge",
                    "mean_luma": 10.0,
                    "motion_energy": 1.0,
                },
                {
                    "ts": t0 + idx * 10.0 + 1.0,
                    "status": STATUS_LIVE,
                    "backend": "camera2_bridge",
                    "mean_luma": bad,
                    "motion_energy": bad,
                },
            ]
            luma_res = verify.verify_luminance_delta(samples)
            self.assertFalse(luma_res["passed"], f"Expected luma FAIL for {bad!r}: {luma_res}")
            self.assertEqual(luma_res["reason"], "insufficient_live_luma_samples")
            self.assertEqual(luma_res["sample_count"], 1)
            json.dumps(luma_res, allow_nan=False)

            motion_res = verify.verify_motion_energy_spike(samples)
            self.assertFalse(motion_res["passed"], f"Expected motion FAIL for {bad!r}: {motion_res}")
            self.assertEqual(motion_res["reason"], "insufficient_motion_samples")
            self.assertEqual(motion_res["sample_count"], 1)
            json.dumps(motion_res, allow_nan=False)

        # 2. Mixed stream with below-threshold valid samples + corrupt Infinity/NaN/bool:
        #    corrupt samples must be ignored rather than inflating max_luma or peak_motion_energy.
        mixed_below_threshold = [
            {
                "ts": t0,
                "status": STATUS_LIVE,
                "backend": "camera2_bridge",
                "mean_luma": 100.0,
                "motion_energy": 1.0,
            },
            {
                "ts": t0 + 1.0,
                "status": STATUS_LIVE,
                "backend": "camera2_bridge",
                "mean_luma": 105.0,
                "motion_energy": 1.2,
            },
            {
                "ts": t0 + 2.0,
                "status": STATUS_LIVE,
                "backend": "camera2_bridge",
                "mean_luma": float("inf"),
                "motion_energy": float("inf"),
            },
            {
                "ts": t0 + 3.0,
                "status": STATUS_LIVE,
                "backend": "camera2_bridge",
                "mean_luma": float("-inf"),
                "motion_energy": float("-inf"),
            },
            {
                "ts": t0 + 4.0,
                "status": STATUS_LIVE,
                "backend": "camera2_bridge",
                "mean_luma": float("nan"),
                "motion_energy": float("nan"),
            },
            {
                "ts": t0 + 5.0,
                "status": STATUS_LIVE,
                "backend": "camera2_bridge",
                "mean_luma": True,
                "motion_energy": False,
            },
        ]
        luma_mixed = verify.verify_luminance_delta(mixed_below_threshold)
        self.assertFalse(luma_mixed["passed"])
        self.assertEqual(luma_mixed["reason"], "luminance_delta_below_threshold")
        self.assertEqual(luma_mixed["sample_count"], 2)
        self.assertAlmostEqual(luma_mixed["min_luma"], 100.0, places=4)
        self.assertAlmostEqual(luma_mixed["max_luma"], 105.0, places=4)
        self.assertAlmostEqual(luma_mixed["delta_luma"], 5.0, places=4)
        json.dumps(luma_mixed, allow_nan=False)

        motion_mixed = verify.verify_motion_energy_spike(mixed_below_threshold)
        self.assertFalse(motion_mixed["passed"])
        self.assertEqual(motion_mixed["reason"], "motion_spike_below_threshold")
        self.assertEqual(motion_mixed["sample_count"], 2)
        self.assertAlmostEqual(motion_mixed["static_floor"], 1.0, places=4)
        self.assertAlmostEqual(motion_mixed["peak_motion_energy"], 1.2, places=4)
        json.dumps(motion_mixed, allow_nan=False)

        # 3. Valid finite inputs still pass and serialize cleanly with allow_nan=False
        valid_samples = [
            {
                "ts": t0,
                "status": STATUS_LIVE,
                "backend": "camera2_bridge",
                "mean_luma": 10.0,
                "motion_energy": 1.0,
            },
            {
                "ts": t0 + 1.0,
                "status": STATUS_LIVE,
                "backend": "camera2_bridge",
                "mean_luma": 120.0,
                "motion_energy": 45.0,
            },
        ]
        luma_ok = verify.verify_luminance_delta(valid_samples)
        self.assertTrue(luma_ok["passed"])
        self.assertAlmostEqual(luma_ok["delta_luma"], 110.0, places=4)
        json.dumps(luma_ok, allow_nan=False)

        motion_ok = verify.verify_motion_energy_spike(valid_samples)
        self.assertTrue(motion_ok["passed"])
        self.assertAlmostEqual(motion_ok["peak_motion_energy"], 45.0, places=4)
        json.dumps(motion_ok, allow_nan=False)

    def test_verify_alert_correlation_rejects_non_finite_bool_and_non_dict_fields(self) -> None:
        bad_values = [float("inf"), float("-inf"), float("nan"), True, False]
        corrupt_records = []
        for bad in bad_values:
            # Corrupt mean_luma with valid delta
            corrupt_records.append(
                {
                    "record_type": "rf_optical_witness",
                    "alert": {"rule": "EVIL_TWIN"},
                    "optical_window": {
                        "correlated": True,
                        "optical_status": STATUS_LIVE,
                        "mean_luma": bad,
                        "nearest_sample_delta_s": 1.0,
                    },
                }
            )
            # Corrupt nearest_sample_delta_s with valid mean_luma
            corrupt_records.append(
                {
                    "record_type": "rf_optical_witness",
                    "alert": {"rule": "NEW_BSSID"},
                    "optical_window": {
                        "correlated": True,
                        "optical_status": STATUS_LIVE,
                        "mean_luma": 120.0,
                        "nearest_sample_delta_s": bad,
                    },
                }
            )

        # Non-dict record / alert / optical_window must not crash
        corrupt_records.extend(
            [
                "not-a-dict",  # type: ignore[list-item]
                {
                    "record_type": "rf_optical_witness",
                    "alert": "not-a-dict",
                    "optical_window": "not-a-dict",
                },
                {
                    "record_type": "rf_optical_witness",
                    "alert": {"rule": "WATCHLIST_SEEN"},
                    "optical_window": ["not", "a", "dict"],
                },
            ]
        )

        corr_fail = verify.verify_alert_correlation(corrupt_records)
        self.assertFalse(corr_fail["passed"])
        self.assertEqual(corr_fail["reason"], "no_aligned_rf_optical_witness")
        self.assertEqual(corr_fail["aligned_count"], 0)
        # 2 * len(bad_values) target-rule corrupt records + 1 target-rule non-dict window
        self.assertEqual(corr_fail["unaligned_count"], 2 * len(bad_values) + 1)
        self.assertIsNone(corr_fail["best_abs_delta_s"])
        json.dumps(corr_fail, allow_nan=False)

        # Adding one valid finite witness record alongside corrupt ones should pass cleanly
        mixed_records = corrupt_records + [
            {
                "record_type": "rf_optical_witness",
                "alert": {"rule": "EVIL_TWIN"},
                "optical_window": {
                    "correlated": True,
                    "optical_status": STATUS_LIVE,
                    "mean_luma": 115.5,
                    "nearest_sample_delta_s": -2.25,
                    "peak_motion_energy": 18.0,
                },
            }
        ]
        corr_ok = verify.verify_alert_correlation(mixed_records)
        self.assertTrue(corr_ok["passed"])
        self.assertEqual(corr_ok["reason"], "ok")
        self.assertEqual(corr_ok["aligned_count"], 1)
        self.assertEqual(corr_ok["unaligned_count"], 2 * len(bad_values) + 1)
        self.assertEqual(corr_ok["rules_matched"], ["EVIL_TWIN"])
        self.assertAlmostEqual(corr_ok["best_abs_delta_s"], 2.25, places=3)
        json.dumps(corr_ok, allow_nan=False)

    def test_correlator_validates_window_sec_and_epoch_ts(self) -> None:
        for bad_window in (
            True,
            False,
            float("nan"),
            float("inf"),
            float("-inf"),
            "15.0",
            None,
        ):
            with self.assertRaises(ValueError, msg=f"window_sec={bad_window!r}"):
                correlator.OpticalWitnessCorrelator(window_sec=bad_window)  # type: ignore[arg-type]

        # Small finite window_sec values preserve 1.0 lower clamping
        small_corr = correlator.OpticalWitnessCorrelator(window_sec=0.25)
        self.assertEqual(small_corr.window_sec, 1.0)
        neg_corr = correlator.OpticalWitnessCorrelator(window_sec=-5.0)
        self.assertEqual(neg_corr.window_sec, 1.0)

        t0 = 1_766_198_400.0
        corr = correlator.OpticalWitnessCorrelator(window_sec=15.0)
        corr.add_sample(
            {
                "ts": t0 + 1.0,
                "status": STATUS_LIVE,
                "backend": "camera2_bridge",
                "mean_luma": 100.0,
                "motion_energy": 4.0,
            }
        )

        writer = runtime.RotatingJsonlWriter(
            str(self.runtime_dir / "correlator_epoch_validation.jsonl"),
            max_total_bytes=64 * 1024,
        )

        # Invalid _epoch_ts falls back to valid ts
        for bad_epoch in (
            True,
            False,
            float("nan"),
            float("inf"),
            float("-inf"),
            -10.0,
            "invalid",
        ):
            rec = corr.correlate_alert(
                {
                    "rule": "EVIL_TWIN",
                    "ts": t0,
                    "_epoch_ts": bad_epoch,
                },
                now=t0 + 2.0,
            )
            self.assertEqual(rec["alert"]["ts_epoch"], round(t0, 3))
            self.assertTrue(rec["optical_window"]["correlated"])
            self.assertEqual(rec["optical_window"]["sample_count"], 1)
            json.dumps(rec, allow_nan=False)
            writer.append(rec)

        # Invalid _epoch_ts AND missing/invalid ts yields clean uncorrelated record
        for bad_epoch in (True, float("nan"), float("inf"), -1.0):
            rec = corr.correlate_alert(
                {
                    "rule": "NEW_BSSID",
                    "ts": "not-a-timestamp",
                    "_epoch_ts": bad_epoch,
                },
                now=t0 + 2.0,
            )
            self.assertIsNone(rec["alert"]["ts_epoch"])
            self.assertFalse(rec["optical_window"]["correlated"])
            self.assertEqual(
                rec["optical_window"]["optical_status"],
                "STANDBY_NO_SAMPLES_IN_WINDOW",
            )
            self.assertEqual(rec["optical_window"]["sample_count"], 0)
            json.dumps(rec, allow_nan=False)
            writer.append(rec)

    def test_correlator_enforces_physical_metric_bounds_and_strict_jsonl(self) -> None:
        t0 = 1_766_198_400.0
        writer = runtime.RotatingJsonlWriter(
            str(self.runtime_dir / "correlator_bounds_validation.jsonl"),
            max_total_bytes=64 * 1024,
        )

        # 1. Mixed valid + corrupt samples: sample_count and nearest_sample
        #    must ignore samples with invalid mean_luma even if closer in time.
        corr = correlator.OpticalWitnessCorrelator(window_sec=15.0)
        corrupt_samples = [
            {"ts": t0 + 0.1, "status": STATUS_LIVE, "backend": "b", "mean_luma": True, "motion_energy": 50.0},
            {"ts": t0 + 0.2, "status": STATUS_LIVE, "backend": "b", "mean_luma": float("nan"), "motion_energy": 50.0},
            {"ts": t0 + 0.3, "status": STATUS_LIVE, "backend": "b", "mean_luma": float("inf"), "motion_energy": 50.0},
            {"ts": t0 + 0.4, "status": STATUS_LIVE, "backend": "b", "mean_luma": -0.5, "motion_energy": 50.0},
            {"ts": t0 + 0.5, "status": STATUS_LIVE, "backend": "b", "mean_luma": 255.5, "motion_energy": 50.0},
        ]
        for sample in corrupt_samples:
            corr.add_sample(sample)
        # Valid luma with corrupt motion_energy (included for luma, excluded for motion)
        corr.add_sample(
            {
                "ts": t0 + 2.0,
                "status": STATUS_LIVE,
                "backend": "camera2_bridge",
                "mean_luma": 0.0,
                "motion_energy": -5.0,
            }
        )
        # Valid luma with bool/NaN motion_energy
        corr.add_sample(
            {
                "ts": t0 + 3.0,
                "status": STATUS_LIVE,
                "backend": "camera2_bridge",
                "mean_luma": 255.0,
                "motion_energy": True,
            }
        )
        # Valid luma and valid non-negative motion_energy
        corr.add_sample(
            {
                "ts": t0 + 4.0,
                "status": STATUS_LIVE,
                "backend": "camera2_bridge",
                "mean_luma": 105.0,
                "motion_energy": 12.5,
            }
        )

        rec = corr.correlate_alert({"rule": "EVIL_TWIN", "ts": t0}, now=t0 + 5.0)
        win = rec["optical_window"]
        self.assertTrue(win["correlated"])
        self.assertEqual(win["sample_count"], 3)
        self.assertEqual(win["nearest_sample_ts"], t0 + 2.0)
        self.assertAlmostEqual(win["nearest_sample_delta_s"], 2.0, places=3)
        self.assertAlmostEqual(win["min_luma"], 0.0, places=4)
        self.assertAlmostEqual(win["max_luma"], 255.0, places=4)
        self.assertAlmostEqual(win["mean_luma"], 120.0, places=4)
        self.assertAlmostEqual(win["mean_motion_energy"], 12.5, places=4)
        self.assertAlmostEqual(win["peak_motion_energy"], 12.5, places=4)
        json.dumps(rec, allow_nan=False)
        writer.append(rec)

        # 2. All-corrupt samples in window return clean STANDBY_NO_SAMPLES_IN_WINDOW
        corrupt_only = correlator.OpticalWitnessCorrelator(window_sec=15.0)
        for sample in corrupt_samples:
            corrupt_only.add_sample(sample)
        rec_empty = corrupt_only.correlate_alert(
            {"rule": "WATCHLIST_SEEN", "ts": t0}, now=t0 + 5.0
        )
        win_empty = rec_empty["optical_window"]
        self.assertFalse(win_empty["correlated"])
        self.assertEqual(win_empty["optical_status"], "STANDBY_NO_SAMPLES_IN_WINDOW")
        self.assertEqual(win_empty["sample_count"], 0)
        self.assertIsNone(win_empty["nearest_sample_ts"])
        self.assertIsNone(win_empty["mean_luma"])
        self.assertIsNone(win_empty["peak_motion_energy"])
        json.dumps(rec_empty, allow_nan=False)
        writer.append(rec_empty)

    def test_verify_deduplicate_drops_invalid_timestamps(self) -> None:
        t0 = 1_766_198_400.0
        samples = [
            {"status": STATUS_LIVE, "backend": "b", "mean_luma": 10.0, "motion_energy": 1.0},
            {"ts": None, "status": STATUS_LIVE, "backend": "b", "mean_luma": 200.0, "motion_energy": 40.0},
            {"ts": "1766198400.0", "status": STATUS_LIVE, "backend": "b", "mean_luma": 200.0, "motion_energy": 40.0},
            {"ts": True, "status": STATUS_LIVE, "backend": "b", "mean_luma": 200.0, "motion_energy": 40.0},
            {"ts": False, "status": STATUS_LIVE, "backend": "b", "mean_luma": 200.0, "motion_energy": 40.0},
            {"ts": -1.0, "status": STATUS_LIVE, "backend": "b", "mean_luma": 200.0, "motion_energy": 40.0},
            {"ts": float("nan"), "status": STATUS_LIVE, "backend": "b", "mean_luma": 200.0, "motion_energy": 40.0},
            {"ts": float("inf"), "status": STATUS_LIVE, "backend": "b", "mean_luma": 200.0, "motion_energy": 40.0},
            {"ts": float("-inf"), "status": STATUS_LIVE, "backend": "b", "mean_luma": 200.0, "motion_energy": 40.0},
        ]
        self.assertEqual(verify.deduplicate_live_samples(samples), [])

        luma_res = verify.verify_luminance_delta(samples)
        self.assertFalse(luma_res["passed"])
        self.assertEqual(luma_res["reason"], "insufficient_live_luma_samples")
        self.assertEqual(luma_res["sample_count"], 0)
        json.dumps(luma_res, allow_nan=False)

        motion_res = verify.verify_motion_energy_spike(samples)
        self.assertFalse(motion_res["passed"])
        self.assertEqual(motion_res["reason"], "insufficient_motion_samples")
        self.assertEqual(motion_res["sample_count"], 0)
        json.dumps(motion_res, allow_nan=False)

        # Valid non-negative finite timestamps (including 0.0) are preserved and deduplicated
        valid_ts = samples + [
            {"ts": 0.0, "status": STATUS_LIVE, "backend": "b", "mean_luma": 10.0, "motion_energy": 1.0},
            {"ts": 0.0, "status": STATUS_LIVE, "backend": "b", "mean_luma": 99.0, "motion_energy": 99.0},
            {"ts": t0, "status": STATUS_LIVE, "backend": "b", "mean_luma": 100.0, "motion_energy": 20.0},
        ]
        deduped = verify.deduplicate_live_samples(valid_ts)
        self.assertEqual(len(deduped), 2)
        self.assertEqual([r["ts"] for r in deduped], [0.0, t0])

    def test_verify_enforces_physical_bounds_and_degenerate_thresholds(self) -> None:
        t0 = 1_766_198_400.0
        writer = runtime.RotatingJsonlWriter(
            str(self.runtime_dir / "verifier_reports.jsonl"),
            max_total_bytes=64 * 1024,
        )

        # 1. Physical bounds on mean_luma [0, 255] and motion_energy >= 0
        out_of_range_samples = [
            {"ts": t0, "status": STATUS_LIVE, "backend": "b", "mean_luma": 100.0, "motion_energy": 2.0},
            {"ts": t0 + 1.0, "status": STATUS_LIVE, "backend": "b", "mean_luma": 105.0, "motion_energy": 2.5},
            {"ts": t0 + 2.0, "status": STATUS_LIVE, "backend": "b", "mean_luma": -10.0, "motion_energy": -50.0},
            {"ts": t0 + 3.0, "status": STATUS_LIVE, "backend": "b", "mean_luma": 300.0, "motion_energy": -0.1},
        ]
        luma_bounds = verify.verify_luminance_delta(out_of_range_samples)
        self.assertFalse(luma_bounds["passed"])
        self.assertEqual(luma_bounds["reason"], "luminance_delta_below_threshold")
        self.assertEqual(luma_bounds["sample_count"], 2)
        self.assertAlmostEqual(luma_bounds["delta_luma"], 5.0, places=4)
        json.dumps(luma_bounds, allow_nan=False)
        writer.append(luma_bounds)

        motion_bounds = verify.verify_motion_energy_spike(out_of_range_samples)
        self.assertFalse(motion_bounds["passed"])
        self.assertEqual(motion_bounds["reason"], "motion_spike_below_threshold")
        self.assertEqual(motion_bounds["sample_count"], 2)
        self.assertAlmostEqual(motion_bounds["static_floor"], 2.0, places=4)
        self.assertAlmostEqual(motion_bounds["peak_motion_energy"], 2.5, places=4)
        json.dumps(motion_bounds, allow_nan=False)
        writer.append(motion_bounds)

        # 2. Alert correlation bounds: out-of-range mean_luma & negative/corrupt peak_motion_energy
        bad_witness_records = [
            {
                "record_type": "rf_optical_witness",
                "alert": {"rule": "EVIL_TWIN"},
                "optical_window": {
                    "correlated": True,
                    "optical_status": STATUS_LIVE,
                    "mean_luma": -1.0,
                    "nearest_sample_delta_s": 0.5,
                    "peak_motion_energy": 5.0,
                },
            },
            {
                "record_type": "rf_optical_witness",
                "alert": {"rule": "EVIL_TWIN"},
                "optical_window": {
                    "correlated": True,
                    "optical_status": STATUS_LIVE,
                    "mean_luma": 256.0,
                    "nearest_sample_delta_s": 0.5,
                    "peak_motion_energy": 5.0,
                },
            },
            {
                "record_type": "rf_optical_witness",
                "alert": {"rule": "NEW_BSSID"},
                "optical_window": {
                    "correlated": True,
                    "optical_status": STATUS_LIVE,
                    "mean_luma": 120.0,
                    "nearest_sample_delta_s": 0.5,
                    "peak_motion_energy": -0.5,
                },
            },
            {
                "record_type": "rf_optical_witness",
                "alert": {"rule": "NEW_BSSID"},
                "optical_window": {
                    "correlated": True,
                    "optical_status": STATUS_LIVE,
                    "mean_luma": 120.0,
                    "nearest_sample_delta_s": 0.5,
                    "peak_motion_energy": float("nan"),
                },
            },
            {
                "record_type": "rf_optical_witness",
                "alert": {"rule": "NEW_BSSID"},
                "optical_window": {
                    "correlated": True,
                    "optical_status": STATUS_LIVE,
                    "mean_luma": 120.0,
                    "nearest_sample_delta_s": 0.5,
                    "peak_motion_energy": True,
                },
            },
        ]
        corr_bounds = verify.verify_alert_correlation(bad_witness_records)
        self.assertFalse(corr_bounds["passed"])
        self.assertEqual(corr_bounds["reason"], "no_aligned_rf_optical_witness")
        self.assertEqual(corr_bounds["aligned_count"], 0)
        self.assertEqual(corr_bounds["unaligned_count"], len(bad_witness_records))
        json.dumps(corr_bounds, allow_nan=False)
        writer.append(corr_bounds)

        # 3. Degenerate thresholds must fail closed with JSON-safe None fields
        valid_samples = [
            {"ts": t0, "status": STATUS_LIVE, "backend": "b", "mean_luma": 10.0, "motion_energy": 1.0},
            {"ts": t0 + 1.0, "status": STATUS_LIVE, "backend": "b", "mean_luma": 120.0, "motion_energy": 45.0},
        ]
        valid_witness = [
            {
                "record_type": "rf_optical_witness",
                "alert": {"rule": "EVIL_TWIN"},
                "optical_window": {
                    "correlated": True,
                    "optical_status": STATUS_LIVE,
                    "mean_luma": 120.0,
                    "nearest_sample_delta_s": 1.0,
                    "peak_motion_energy": None,
                },
            }
        ]
        bad_thresholds = (
            0.0,
            -1.0,
            True,
            False,
            float("nan"),
            float("inf"),
            float("-inf"),
        )
        for bad_t in bad_thresholds:
            luma_t = verify.verify_luminance_delta(valid_samples, min_delta=bad_t)  # type: ignore[arg-type]
            self.assertFalse(luma_t["passed"], f"min_delta={bad_t!r}")
            self.assertEqual(luma_t["reason"], "invalid_min_delta_threshold")
            self.assertIsNone(luma_t["required_min_delta"])
            json.dumps(luma_t, allow_nan=False)
            writer.append(luma_t)

            motion_d = verify.verify_motion_energy_spike(
                valid_samples, min_delta=bad_t, min_snr=2.5  # type: ignore[arg-type]
            )
            self.assertFalse(motion_d["passed"], f"motion min_delta={bad_t!r}")
            self.assertEqual(motion_d["reason"], "invalid_min_delta_threshold")
            self.assertIsNone(motion_d["required_min_delta"])
            self.assertEqual(motion_d["required_min_snr"], 2.5)
            json.dumps(motion_d, allow_nan=False)
            writer.append(motion_d)

            motion_s = verify.verify_motion_energy_spike(
                valid_samples, min_delta=5.0, min_snr=bad_t  # type: ignore[arg-type]
            )
            self.assertFalse(motion_s["passed"], f"motion min_snr={bad_t!r}")
            self.assertEqual(motion_s["reason"], "invalid_min_snr_threshold")
            self.assertEqual(motion_s["required_min_delta"], 5.0)
            self.assertIsNone(motion_s["required_min_snr"])
            json.dumps(motion_s, allow_nan=False)
            writer.append(motion_s)

            corr_t = verify.verify_alert_correlation(
                valid_witness, max_align_sec=bad_t  # type: ignore[arg-type]
            )
            self.assertFalse(corr_t["passed"], f"max_align_sec={bad_t!r}")
            self.assertEqual(corr_t["reason"], "invalid_max_align_sec_threshold")
            self.assertIsNone(corr_t["max_align_sec"])
            json.dumps(corr_t, allow_nan=False)
            writer.append(corr_t)

        # Valid witness with peak_motion_energy=None still passes
        corr_none_motion = verify.verify_alert_correlation(valid_witness)
        self.assertTrue(corr_none_motion["passed"])
        json.dumps(corr_none_motion, allow_nan=False)


class TestOpticalProbeIoSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="optical_probe_io_safety_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_load_jsonl_stream_ignores_rotated_fifo_without_blocking(self) -> None:
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo not available on this platform")
        base_path = self.tmpdir / "optical_samples.jsonl"
        fifo_backup = self.tmpdir / "optical_samples.jsonl.1"
        os.mkfifo(fifo_backup)
        base_path.write_text('{"seq": 1, "status": "LIVE"}\n', encoding="utf-8")

        t0 = time.monotonic()
        records = verify.load_jsonl_stream(str(base_path))
        elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 1.0, "load_jsonl_stream blocked on rotated FIFO")
        self.assertEqual(records, [{"seq": 1, "status": "LIVE"}])

    def test_load_jsonl_stream_refuses_symlinks_on_base_and_rotated_backups(self) -> None:
        secret = self.tmpdir / "secret_target.jsonl"
        secret.write_text('{"secret": true}\n', encoding="utf-8")

        # 1. Symlinked base file only -> zero records
        linked_base = self.tmpdir / "linked_base.jsonl"
        os.symlink(secret, linked_base)
        self.assertEqual(verify.load_jsonl_stream(str(linked_base)), [])

        # 2. Regular base file + symlinked rotated backup -> only regular base records
        regular_base = self.tmpdir / "regular_samples.jsonl"
        regular_base.write_text('{"seq": 2}\n', encoding="utf-8")
        linked_backup = self.tmpdir / "regular_samples.jsonl.1"
        os.symlink(secret, linked_backup)
        self.assertEqual(verify.load_jsonl_stream(str(regular_base)), [{"seq": 2}])

    def test_load_jsonl_stream_enforces_default_10_mib_aggregate_cap(self) -> None:
        cap = runtime.DEFAULT_MAX_JSONL_READ_BYTES
        self.assertEqual(cap, 10 * 1024 * 1024)

        # 1. Single oversized file (> 10 MiB) is refused completely
        oversized_base = self.tmpdir / "oversized.jsonl"
        line = '{"seq":1,"pad":"' + ("x" * 1000) + '"}\n'
        repeat_over = (cap // len(line)) + 2
        oversized_base.write_text(line * repeat_over, encoding="utf-8")
        self.assertGreater(oversized_base.stat().st_size, cap)
        self.assertEqual(verify.load_jsonl_stream(str(oversized_base)), [])

        # 2. Multi-segment aggregate cap: .1 (~6 MiB) + base (~5 MiB) > 10 MiB
        #    Oldest segment (.1) fits and is loaded; active file exceeds remaining budget and is refused.
        multi_base = self.tmpdir / "multi.jsonl"
        multi_backup = self.tmpdir / "multi.jsonl.1"
        six_mib_count = (6 * 1024 * 1024) // len(line)
        five_mib_count = (5 * 1024 * 1024) // len(line)
        backup_line = '{"seg":"backup","pad":"' + ("a" * 1000) + '"}\n'
        active_line = '{"seg":"active","pad":"' + ("b" * 1000) + '"}\n'
        multi_backup.write_text(backup_line * six_mib_count, encoding="utf-8")
        multi_base.write_text(active_line * five_mib_count, encoding="utf-8")
        self.assertGreater(
            multi_backup.stat().st_size + multi_base.stat().st_size, cap
        )

        loaded = verify.load_jsonl_stream(str(multi_base))
        self.assertEqual(len(loaded), six_mib_count)
        self.assertTrue(all(rec.get("seg") == "backup" for rec in loaded))

    def test_verify_storage_and_lock_rejects_invalid_max_total_bytes(self) -> None:
        samples_path = self.tmpdir / "optical_samples.jsonl"
        witness_path = self.tmpdir / "optical_witness.jsonl"
        lock_path = self.tmpdir / "optical_probe.lock"
        samples_path.write_text('{"seq": 1}\n', encoding="utf-8")
        witness_path.write_text('{"seq": 1}\n', encoding="utf-8")

        bad_caps: tuple[object, ...] = (
            0,
            -1,
            -1024,
            False,
            True,
            1.5,
            "1024",
            None,
            float("nan"),
            float("inf"),
        )
        for bad_cap in bad_caps:
            with self.subTest(max_total_bytes=bad_cap):
                res = verify.verify_storage_and_lock(
                    str(samples_path),
                    str(witness_path),
                    str(lock_path),
                    max_total_bytes=bad_cap,  # type: ignore[arg-type]
                )
                self.assertFalse(res["passed"])
                self.assertEqual(res["reason"], "invalid_max_total_bytes")
                self.assertIsNone(res["max_total_bytes"])
                json.dumps(res, allow_nan=False)

    def test_verify_storage_and_lock_excludes_symlinks_from_total_bytes(self) -> None:
        samples_path = self.tmpdir / "optical_samples.jsonl"
        witness_path = self.tmpdir / "optical_witness.jsonl"
        lock_path = self.tmpdir / "optical_probe.lock"

        external_big = self.tmpdir / "external_big.jsonl"
        external_big.write_bytes(b"x" * 8192)
        os.symlink(external_big, samples_path)
        os.symlink(external_big, self.tmpdir / "optical_witness.jsonl.1")
        witness_path.write_bytes(b'{"ok":true}\n')

        res = verify.verify_storage_and_lock(
            str(samples_path),
            str(witness_path),
            str(lock_path),
            max_total_bytes=1024,
        )
        self.assertTrue(res["passed"])
        self.assertEqual(res["reason"], "ok")
        self.assertEqual(res["total_jsonl_bytes"], len(b'{"ok":true}\n'))
        self.assertEqual(res["max_total_bytes"], 1024)
        json.dumps(res, allow_nan=False)

    def test_watchdog_tailer_rejects_symlinks_fifos_and_oversized_files(self) -> None:
        # 1. Missing file -> MISSING
        missing_path = self.tmpdir / "missing_watchdog_state.json"
        tailer_missing = correlator.WatchdogAlertTailer(str(missing_path))
        self.assertEqual(tailer_missing.poll_new_alerts(), [])
        self.assertEqual(tailer_missing.last_status, "MISSING")

        # 2. Symlink to valid JSON target -> READ_ERROR
        real_state = self.tmpdir / "real_watchdog_state.json"
        valid_doc = {
            "alerts": [
                {
                    "ts": "2026-12-20T20:00:36+0000",
                    "sev": "HIGH",
                    "rule": "EVIL_TWIN",
                    "key": "aa:bb:cc:dd:ee:ff",
                }
            ]
        }
        real_state.write_text(json.dumps(valid_doc), encoding="utf-8")
        symlink_state = self.tmpdir / "symlink_watchdog_state.json"
        os.symlink(real_state, symlink_state)
        tailer_symlink = correlator.WatchdogAlertTailer(str(symlink_state))
        self.assertEqual(tailer_symlink.poll_new_alerts(), [])
        self.assertEqual(tailer_symlink.last_status, "READ_ERROR")

        # 3. Broken symlink -> READ_ERROR (not MISSING)
        broken_symlink = self.tmpdir / "broken_watchdog_state.json"
        os.symlink(self.tmpdir / "does_not_exist.json", broken_symlink)
        tailer_broken = correlator.WatchdogAlertTailer(str(broken_symlink))
        self.assertEqual(tailer_broken.poll_new_alerts(), [])
        self.assertEqual(tailer_broken.last_status, "READ_ERROR")

        # 4. FIFO -> non-blocking READ_ERROR
        if hasattr(os, "mkfifo"):
            fifo_state = self.tmpdir / "fifo_watchdog_state.json"
            os.mkfifo(fifo_state)
            tailer_fifo = correlator.WatchdogAlertTailer(str(fifo_state))
            t0 = time.monotonic()
            alerts = tailer_fifo.poll_new_alerts()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.0, "WatchdogAlertTailer blocked on FIFO")
            self.assertEqual(alerts, [])
            self.assertEqual(tailer_fifo.last_status, "READ_ERROR")

        # 5. Oversized JSON file (> 2 MiB) -> READ_ERROR
        oversized_state = self.tmpdir / "oversized_watchdog_state.json"
        big_payload = json.dumps(
            {
                "alerts": valid_doc["alerts"],
                "padding": "z" * (runtime.DEFAULT_MAX_JSON_READ_BYTES + 1024),
            }
        )
        oversized_state.write_text(big_payload, encoding="utf-8")
        self.assertGreater(
            oversized_state.stat().st_size, runtime.DEFAULT_MAX_JSON_READ_BYTES
        )
        tailer_big = correlator.WatchdogAlertTailer(str(oversized_state))
        self.assertEqual(tailer_big.poll_new_alerts(), [])
        self.assertEqual(tailer_big.last_status, "READ_ERROR")

        # 6. Regular file under 2 MiB succeeds with OK
        tailer_ok = correlator.WatchdogAlertTailer(str(real_state))
        fresh = tailer_ok.poll_new_alerts()
        self.assertEqual(tailer_ok.last_status, "OK")
        self.assertEqual(len(fresh), 1)
        self.assertEqual(fresh[0]["rule"], "EVIL_TWIN")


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


class TestOpticalProbeAtomicWriteJson(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="optical_probe_atomic_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_atomic_write_json_writes_sorted_indented_json_and_leaves_no_tmp(self) -> None:
        target = self.tmpdir / "capability_report.json"
        optical_probe.atomic_write_json(target, {"z": 1, "a": {"b": 2}})
        raw = target.read_text(encoding="utf-8")
        self.assertTrue(raw.endswith("\n"))
        self.assertEqual(raw, json.dumps({"z": 1, "a": {"b": 2}}, indent=2, sort_keys=True) + "\n")
        self.assertEqual([p.name for p in self.tmpdir.iterdir()], ["capability_report.json"])

    def test_atomic_write_json_refuses_symlink_targets(self) -> None:
        victim = self.tmpdir / "victim.json"
        victim.write_text('{"safe": true}\n', encoding="utf-8")

        valid_link = self.tmpdir / "optical_state.json"
        os.symlink(victim, valid_link)
        broken_target = self.tmpdir / "nonexistent.json"
        broken_link = self.tmpdir / "broken_state.json"
        os.symlink(broken_target, broken_link)

        before_entries = set(os.listdir(self.tmpdir))
        for link_path in (valid_link, broken_link):
            with self.subTest(link=link_path.name):
                with self.assertRaises(OSError) as ctx:
                    optical_probe.atomic_write_json(link_path, {"overwritten": True})
                self.assertEqual(ctx.exception.errno, errno.ELOOP)
                self.assertEqual(victim.read_text(encoding="utf-8"), '{"safe": true}\n')
                self.assertTrue(os.path.islink(link_path))
                self.assertFalse(broken_target.exists())
                self.assertEqual(set(os.listdir(self.tmpdir)), before_entries)

    def test_atomic_write_json_ignores_precreated_pid_tmp_symlink(self) -> None:
        victim = self.tmpdir / "victim.txt"
        victim.write_text("untouched\n", encoding="utf-8")
        target = self.tmpdir / "optical_state.json"
        predictable_tmp = Path(f"{target}.tmp.{os.getpid()}")
        os.symlink(victim, predictable_tmp)

        optical_probe.atomic_write_json(target, {"status": STATUS_STANDBY, "cycles": 1})

        self.assertEqual(victim.read_text(encoding="utf-8"), "untouched\n")
        self.assertTrue(os.path.islink(predictable_tmp))
        self.assertEqual(
            json.loads(target.read_text(encoding="utf-8")),
            {"status": STATUS_STANDBY, "cycles": 1},
        )
        leftovers = [p.name for p in self.tmpdir.iterdir() if p.name.startswith(".tmp_lab_")]
        self.assertEqual(leftovers, [])

    def test_atomic_write_json_rejects_nan_and_unserializable_without_temp_files(self) -> None:
        target = self.tmpdir / "bad_state.json"
        before_entries = set(os.listdir(self.tmpdir))

        for bad_val in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(bad_val=bad_val):
                with self.assertRaises(ValueError):
                    optical_probe.atomic_write_json(target, {"metric": bad_val})
                self.assertFalse(target.exists())
                self.assertEqual(set(os.listdir(self.tmpdir)), before_entries)

        with self.assertRaises(TypeError):
            optical_probe.atomic_write_json(target, {"bad": object()})
        self.assertFalse(target.exists())
        self.assertEqual(set(os.listdir(self.tmpdir)), before_entries)


class TestOpticalProbeFiniteFloatValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="optical_probe_finite_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_witness_cli_rejects_non_finite_and_non_positive_timing_flags(self) -> None:
        parser = witness.build_arg_parser()
        for flag in ("--stale-sec", "--window-sec", "--interval"):
            for bad_raw in ("nan", "inf", "-inf", "0", "-1", "-0.5"):
                with self.subTest(flag=flag, value=bad_raw):
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr):
                        with self.assertRaises(SystemExit) as ctx:
                            parser.parse_args([flag, bad_raw])
                    self.assertEqual(ctx.exception.code, 2)

        parsed = parser.parse_args(
            ["--stale-sec", "12.5", "--window-sec", "7.5", "--interval", "0.25"]
        )
        self.assertEqual(parsed.stale_sec, 12.5)
        self.assertEqual(parsed.window_sec, 7.5)
        self.assertEqual(parsed.interval, 0.25)

    def test_witness_worker_validates_and_clamps_timing_inputs(self) -> None:
        bad_values = (float("nan"), float("inf"), float("-inf"), True, False)
        for param in ("stale_sec", "window_sec", "interval_sec"):
            for bad_val in bad_values:
                with self.subTest(param=param, bad_val=bad_val):
                    with self.assertRaises(ValueError):
                        witness.OpticalWitnessWorker(
                            runtime_dir=self.tmpdir,
                            **{param: bad_val},  # type: ignore[arg-type]
                        )

        clamped = witness.OpticalWitnessWorker(
            runtime_dir=self.tmpdir,
            stale_sec=0.2,
            window_sec=0.5,
            interval_sec=0.01,
        )
        self.assertEqual(clamped.stale_sec, 1.0)
        self.assertEqual(clamped.window_sec, 1.0)
        self.assertEqual(clamped.interval_sec, 0.05)

        preserved = witness.OpticalWitnessWorker(
            runtime_dir=self.tmpdir,
            stale_sec=12.5,
            window_sec=20.0,
            interval_sec=0.25,
        )
        self.assertEqual(preserved.stale_sec, 12.5)
        self.assertEqual(preserved.window_sec, 20.0)
        self.assertEqual(preserved.interval_sec, 0.25)

    def test_witness_main_enforces_strict_json_allow_nan_false(self) -> None:
        out = io.StringIO()
        with mock.patch.dict(os.environ, {ENV_OPT_IN: "0"}, clear=False):
            with contextlib.redirect_stdout(out):
                rc = witness.main(
                    ["--runtime-dir", str(self.tmpdir), "--once", "--json"]
                )
        self.assertEqual(rc, 0)
        parsed = json.loads(out.getvalue())
        self.assertEqual(parsed["status"], STATUS_STANDBY)
        json.dumps(parsed, allow_nan=False)

        for bad_val in (float("nan"), float("inf")):
            with self.subTest(bad_val=bad_val):
                with mock.patch.object(
                    witness.OpticalWitnessWorker,
                    "run",
                    return_value={"status": STATUS_STANDBY, "ts": bad_val},
                ):
                    with self.assertRaises(ValueError):
                        witness.main(
                            ["--runtime-dir", str(self.tmpdir), "--once", "--json"]
                        )

    def test_correlator_rejects_non_finite_and_boolean_now(self) -> None:
        corr = correlator.OpticalWitnessCorrelator(window_sec=15.0)
        alert = {
            "rule": "NEW_BSSID",
            "sev": "WARN",
            "ts": 1_766_198_400.0,
            "key": "aa:bb:cc:dd:ee:ff",
        }
        for bad_now in (float("nan"), float("inf"), float("-inf"), True, False):
            with self.subTest(now=bad_now):
                with self.assertRaises(ValueError):
                    corr.correlate_alert(alert, now=bad_now)  # type: ignore[arg-type]

        record = corr.correlate_alert(alert, now=1_766_198_401.25)
        self.assertEqual(record["recorded_ts"], 1_766_198_401.25)
        self.assertTrue(math.isfinite(record["recorded_ts"]))
        json.dumps(record, allow_nan=False)

        record_default = corr.correlate_alert(alert)
        self.assertTrue(math.isfinite(record_default["recorded_ts"]))
        json.dumps(record_default, allow_nan=False)

    def test_metrics_reject_non_finite_pixels_and_invalid_threshold(self) -> None:
        # Empty and mismatched inputs continue to return None (ZERO-MOCK)
        self.assertIsNone(metrics.compute_luminance_stats([]))
        self.assertIsNone(metrics.compute_motion_energy(None, [10.0, 20.0]))
        self.assertIsNone(metrics.compute_motion_energy([10.0, 20.0], None))
        self.assertIsNone(metrics.compute_motion_energy([], []))
        self.assertIsNone(metrics.compute_motion_energy([10.0], [10.0, 20.0]))

        bad_pixels = (float("nan"), float("inf"), float("-inf"), True, False)
        for bad_px in bad_pixels:
            with self.subTest(fn="compute_luminance_stats", bad_px=bad_px):
                self.assertIsNone(metrics.compute_luminance_stats([bad_px, 100.0]))  # type: ignore[list-item]
                self.assertIsNone(metrics.compute_luminance_stats([100.0, bad_px]))  # type: ignore[list-item]

            with self.subTest(fn="compute_motion_energy", bad_px=bad_px):
                self.assertIsNone(
                    metrics.compute_motion_energy([bad_px, 100.0], [100.0, 100.0])  # type: ignore[list-item]
                )
                self.assertIsNone(
                    metrics.compute_motion_energy([100.0, 100.0], [100.0, bad_px])  # type: ignore[list-item]
                )

        bad_thresholds = (float("nan"), float("inf"), float("-inf"), -1.0, True, False)
        for bad_thresh in bad_thresholds:
            with self.subTest(pixel_threshold=bad_thresh):
                with self.assertRaises(ValueError):
                    metrics.compute_motion_energy(
                        [100.0, 120.0],
                        [110.0, 130.0],
                        pixel_threshold=bad_thresh,  # type: ignore[arg-type]
                    )

        # Valid finite pixels and non-negative threshold produce strict-JSON-safe dicts
        luma_stats = metrics.compute_luminance_stats([10.0, 20.0, 30.0, 40.0])
        self.assertIsNotNone(luma_stats)
        json.dumps(luma_stats, allow_nan=False)

        motion_stats = metrics.compute_motion_energy(
            [10.0, 20.0, 30.0, 40.0],
            [10.0, 25.0, 30.0, 60.0],
            pixel_threshold=0.0,
        )
        self.assertIsNotNone(motion_stats)
        self.assertEqual(motion_stats["changed_fraction"], 1.0)
        json.dumps(motion_stats, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
