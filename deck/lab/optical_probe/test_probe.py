#!/usr/bin/env python3
"""Unit tests for OSError-safe directory listings in Stage A optical probe."""

from __future__ import annotations

import errno
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.optical_probe import (
    OWNERSHIP_ANDROID_DAEMON_LOCKED,
    OWNERSHIP_NO_CAMERA_NODES,
    REASON_DAEMON_LOCKED,
    REASON_NO_CAMERA_NODES,
    STATUS_STANDBY,
    probe,
)

_IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0


class TestStageAProbeSafeListdir(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="optical_probe_listdir_")
        self.dev_root = os.path.join(self.tmpdir, "dev")
        self.sys_root = os.path.join(self.tmpdir, "sys")
        self.proc_root = os.path.join(self.tmpdir, "proc")
        os.makedirs(self.dev_root, exist_ok=True)
        os.makedirs(self.sys_root, exist_ok=True)
        os.makedirs(self.proc_root, exist_ok=True)
        self._chmod_paths: list[str] = []

    def tearDown(self) -> None:
        for path in reversed(self._chmod_paths):
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _restrict_dir(self, path: str, mode: int = 0o111) -> None:
        os.makedirs(path, exist_ok=True)
        self._chmod_paths.append(path)
        os.chmod(path, mode)

    def test_safe_listdir_returns_sorted_entries_for_readable_dir(self) -> None:
        target = os.path.join(self.tmpdir, "readable")
        os.makedirs(target, exist_ok=True)
        for name in ("z_item", "a_item", "m_item"):
            open(os.path.join(target, name), "wb").close()

        self.assertEqual(probe._safe_listdir(target), ["a_item", "m_item", "z_item"])

    def test_safe_listdir_returns_empty_for_missing_or_file_path(self) -> None:
        missing = os.path.join(self.tmpdir, "does_not_exist")
        file_path = os.path.join(self.tmpdir, "regular_file")
        open(file_path, "wb").close()

        self.assertEqual(probe._safe_listdir(missing), [])
        self.assertEqual(probe._safe_listdir(file_path), [])

    @unittest.skipIf(_IS_ROOT, "root bypasses mode 0o111 directory read restrictions")
    def test_safe_listdir_handles_mode_0111_directory(self) -> None:
        restricted = os.path.join(self.tmpdir, "exec_only")
        self._restrict_dir(restricted, 0o111)

        self.assertTrue(os.path.isdir(restricted))
        self.assertEqual(probe._safe_listdir(restricted), [])

    def test_safe_listdir_handles_mocked_oserror_subclasses(self) -> None:
        target = os.path.join(self.tmpdir, "mock_target")
        os.makedirs(target, exist_ok=True)

        for exc in (
            PermissionError(errno.EACCES, "Permission denied", target),
            FileNotFoundError(errno.ENOENT, "No such file or directory", target),
            NotADirectoryError(errno.ENOTDIR, "Not a directory", target),
            OSError(errno.EIO, "Input/output error", target),
        ):
            with self.subTest(exc=type(exc).__name__):
                with mock.patch.object(probe.os, "listdir", side_effect=exc):
                    self.assertEqual(probe._safe_listdir(target), [])

    @unittest.skipIf(_IS_ROOT, "root bypasses mode 0o111 directory read restrictions")
    def test_helpers_degrade_gracefully_on_mode_0111_directories(self) -> None:
        v4l_base = os.path.join(self.sys_root, "class", "video4linux")
        leds_base = os.path.join(self.sys_root, "class", "leds")
        self._restrict_dir(v4l_base, 0o111)
        self._restrict_dir(leds_base, 0o111)
        self._restrict_dir(self.proc_root, 0o111)

        self.assertEqual(probe.inspect_sysfs_video4linux(self.sys_root), [])
        self.assertEqual(probe.inspect_sysfs_leds(self.sys_root), [])
        self.assertEqual(probe.inspect_camera_daemons(self.proc_root), [])

    def test_helpers_degrade_gracefully_on_mocked_listdir_errors(self) -> None:
        v4l_base = os.path.join(self.sys_root, "class", "video4linux")
        leds_base = os.path.join(self.sys_root, "class", "leds")
        os.makedirs(v4l_base, exist_ok=True)
        os.makedirs(leds_base, exist_ok=True)

        for exc in (
            PermissionError(errno.EACCES, "Permission denied"),
            OSError(errno.EIO, "I/O error"),
        ):
            with self.subTest(exc=type(exc).__name__):
                with mock.patch.object(probe.os, "listdir", side_effect=exc):
                    self.assertEqual(probe.inspect_sysfs_video4linux(self.sys_root), [])
                    self.assertEqual(probe.inspect_sysfs_leds(self.sys_root), [])
                    self.assertEqual(probe.inspect_camera_daemons(self.proc_root), [])

    @unittest.skipIf(_IS_ROOT, "root bypasses mode 0o111 directory read restrictions")
    def test_run_stage_a_probe_completes_on_mode_0111_sysfs_and_proc(self) -> None:
        self._restrict_dir(os.path.join(self.sys_root, "class", "video4linux"), 0o111)
        self._restrict_dir(os.path.join(self.sys_root, "class", "leds"), 0o111)
        self._restrict_dir(self.proc_root, 0o111)

        # Verify /dev/video* and dumpsys media.camera checks still finish
        video0 = os.path.join(self.dev_root, "video0")
        open(video0, "wb").close()

        def fake_dumpsys(_cmd):
            return (
                0,
                "Number of camera devices: 2\nCamera module: QCamera HAL (msm_camera)\n",
                "",
            )

        report = probe.run_stage_a_probe(
            dev_root=self.dev_root,
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dumpsys_runner=fake_dumpsys,
        )
        self.assertEqual(report["stage"], "A")
        self.assertEqual(report["status"], STATUS_STANDBY)
        self.assertEqual(report["reason"], REASON_DAEMON_LOCKED)
        self.assertEqual(
            report["ownership"]["ownership_class"], OWNERSHIP_ANDROID_DAEMON_LOCKED
        )
        self.assertEqual(len(report["dev_video"]), 1)
        self.assertEqual(report["sysfs_video4linux"], [])
        self.assertEqual(report["sysfs_leds"], [])
        self.assertEqual(report["camera_daemons"], [])
        self.assertTrue(report["dumpsys_media_camera"]["available"])
        self.assertEqual(
            report["dumpsys_media_camera"]["parsed"]["camera_device_count"], 2
        )
        table = probe.format_report_table(report)
        self.assertIn("Stage A", table)

    def test_run_stage_a_probe_completes_on_mocked_listdir_permission_error(self) -> None:
        os.makedirs(os.path.join(self.sys_root, "class", "video4linux"), exist_ok=True)
        os.makedirs(os.path.join(self.sys_root, "class", "leds"), exist_ok=True)

        def fake_dumpsys(_cmd):
            return (127, "", "dumpsys: not found")

        with mock.patch.object(
            probe.os,
            "listdir",
            side_effect=PermissionError(errno.EACCES, "Permission denied"),
        ):
            report = probe.run_stage_a_probe(
                dev_root=self.dev_root,
                sys_root=self.sys_root,
                proc_root=self.proc_root,
                dumpsys_runner=fake_dumpsys,
            )

        self.assertEqual(report["stage"], "A")
        self.assertEqual(report["status"], STATUS_STANDBY)
        self.assertEqual(report["reason"], REASON_NO_CAMERA_NODES)
        self.assertEqual(
            report["ownership"]["ownership_class"], OWNERSHIP_NO_CAMERA_NODES
        )
        self.assertEqual(report["sysfs_video4linux"], [])
        self.assertEqual(report["sysfs_leds"], [])
        self.assertEqual(report["camera_daemons"], [])


if __name__ == "__main__":
    unittest.main()
