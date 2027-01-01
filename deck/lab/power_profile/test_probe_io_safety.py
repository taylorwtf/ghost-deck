"""Unit tests for hardened sysfs read guards and probe persistence error surfacing."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from deck.lab.power_profile import (
    ENV_OPT_IN,
    STANDBY_OPT_IN_DISABLED,
    STANDBY_SYSFS_UNAVAILABLE,
    STANDBY_WRITE_ERROR,
    STATUS_OK,
    STATUS_STANDBY,
    VERIFY_MISSING,
    VERIFY_READONLY,
    VERIFY_UNVERIFIED,
    VERIFY_WRITABLE,
)
from deck.lab.power_profile.io_utils import (
    DEFAULT_MAX_READ_BYTES,
    check_sysfs_available,
    inspect_sysfs_node,
    safe_read_text,
)
from deck.lab.power_profile.probe import (
    main as probe_main,
    run_benchmark,
    run_capability_probe,
)


def _write_node(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)


def _build_minimal_sysfs(sys_root: Path) -> Path:
    _write_node(
        sys_root / "devices" / "system" / "cpu" / "cpu0" / "cpufreq" / "scaling_governor",
        "interactive\n",
        0o644,
    )
    _write_node(
        sys_root / "class" / "power_supply" / "battery" / "capacity",
        "80\n",
        0o444,
    )
    _write_node(
        sys_root / "class" / "power_supply" / "battery" / "voltage_now",
        "4000000\n",
        0o444,
    )
    _write_node(
        sys_root / "class" / "power_supply" / "battery" / "current_now",
        "-500000\n",
        0o444,
    )
    _write_node(
        sys_root / "class" / "thermal" / "thermal_zone0" / "type",
        "tsens_tz_sensor0\n",
        0o444,
    )
    _write_node(
        sys_root / "class" / "thermal" / "thermal_zone0" / "temp",
        "350\n",
        0o444,
    )
    (sys_root / "block").mkdir(parents=True, exist_ok=True)
    return sys_root


class TestSafeReadTextSafety(unittest.TestCase):
    def test_regular_file_and_size_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            reg = base / "attr"
            reg.write_text("  powersave \n", encoding="utf-8")
            self.assertEqual(safe_read_text(str(reg)), "powersave")

            big = base / "large_attr"
            big.write_text("A" * 1024, encoding="utf-8")
            capped = safe_read_text(str(big), max_bytes=64)
            self.assertEqual(capped, "A" * 64)

            oversized = base / "oversized_attr"
            oversized.write_text("B" * (DEFAULT_MAX_READ_BYTES + 2048), encoding="utf-8")
            default_capped = safe_read_text(str(oversized))
            self.assertIsNotNone(default_capped)
            self.assertEqual(len(default_capped or ""), DEFAULT_MAX_READ_BYTES)

    def test_follows_proc_mounts_style_symlink_to_regular_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sys_root = _build_minimal_sysfs(base / "sys")
            proc_root = base / "proc"
            self_dir = proc_root / "self"
            self_dir.mkdir(parents=True)
            real_mounts = self_dir / "mounts"
            real_mounts.write_text(f"sysfs {sys_root} sysfs rw 0 0\n", encoding="utf-8")
            mounts_link = proc_root / "mounts"
            os.symlink("self/mounts", mounts_link)

            text = safe_read_text(str(mounts_link))
            self.assertIsNotNone(text)
            self.assertIn(str(sys_root), text or "")

            avail = check_sysfs_available(
                sys_root=str(sys_root), proc_root=str(proc_root)
            )
            self.assertTrue(avail["available"])
            self.assertTrue(avail["proc_mounts_checked"])
            self.assertTrue(avail["proc_mounts_sysfs"])

        if os.path.exists("/proc/mounts"):
            real_proc_mounts = safe_read_text("/proc/mounts")
            self.assertIsNotNone(real_proc_mounts)
            self.assertGreater(len(real_proc_mounts or ""), 0)

    def test_rejects_directory_fifo_dev_null_and_dangling_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # Missing file
            self.assertIsNone(safe_read_text(str(base / "missing")))

            # Directory
            subdir = base / "adir"
            subdir.mkdir()
            self.assertIsNone(safe_read_text(str(subdir)))

            # Dangling symlink
            dangling = base / "dangling"
            os.symlink(base / "nonexistent", dangling)
            self.assertIsNone(safe_read_text(str(dangling)))

            # Readerless FIFO and symlink to FIFO must return None immediately
            if hasattr(os, "mkfifo") and hasattr(os, "O_NONBLOCK"):
                fifo = base / "readerless.fifo"
                os.mkfifo(fifo)
                start = time.monotonic()
                self.assertIsNone(safe_read_text(str(fifo)))
                self.assertLess(time.monotonic() - start, 1.0)

                fifo_link = base / "fifo_link"
                os.symlink(fifo, fifo_link)
                start = time.monotonic()
                self.assertIsNone(safe_read_text(str(fifo_link)))
                self.assertLess(time.monotonic() - start, 1.0)

            # Character device (/dev/null)
            if os.path.exists("/dev/null"):
                self.assertIsNone(safe_read_text("/dev/null"))


class TestInspectSysfsNodeSafety(unittest.TestCase):
    def test_regular_files_and_read_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            rw_file = base / "scaling_governor"
            _write_node(rw_file, "schedutil\n", 0o644)
            info = inspect_sysfs_node(str(rw_file))
            self.assertTrue(info["exists"])
            self.assertTrue(info["write_eligible"])
            self.assertEqual(info["verification_status"], VERIFY_WRITABLE)
            self.assertEqual(info["value"], "schedutil")
            self.assertIsNone(info["error"])

            ro_file = base / "cpuinfo_max_freq"
            _write_node(ro_file, "2016000\n", 0o444)
            ro_info = inspect_sysfs_node(str(ro_file))
            self.assertTrue(ro_info["exists"])
            self.assertFalse(ro_info["write_eligible"])
            self.assertEqual(ro_info["verification_status"], VERIFY_READONLY)
            self.assertEqual(ro_info["value"], "2016000")
            self.assertIsNone(ro_info["error"])

            large = base / "large_node"
            _write_node(large, "X" * 512, 0o644)
            capped = inspect_sysfs_node(str(large), max_bytes=32)
            self.assertEqual(capped["value"], "X" * 32)

            missing = inspect_sysfs_node(str(base / "does_not_exist"))
            self.assertFalse(missing["exists"])
            self.assertEqual(missing["verification_status"], VERIFY_MISSING)

    def test_parent_sys_class_and_cpufreq_directory_symlinks_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = Path(tmp) / "sys"

            gpu_name = "1c00000.qcom,kgsl-3d0"
            real_gpu_dir = (
                sys_root / "devices" / "platform" / gpu_name / "devfreq" / gpu_name
            )
            _write_node(real_gpu_dir / "governor", "msm-adreno-tz\n", 0o644)

            class_devfreq = sys_root / "class" / "devfreq"
            class_devfreq.mkdir(parents=True)
            class_gpu_link = class_devfreq / gpu_name
            os.symlink(
                os.path.join(
                    "..", "..", "devices", "platform", gpu_name, "devfreq", gpu_name
                ),
                class_gpu_link,
            )

            gpu_info = inspect_sysfs_node(str(class_gpu_link / "governor"))
            self.assertTrue(gpu_info["exists"])
            self.assertTrue(gpu_info["write_eligible"])
            self.assertEqual(gpu_info["verification_status"], VERIFY_WRITABLE)
            self.assertEqual(gpu_info["value"], "msm-adreno-tz")
            self.assertIsNone(gpu_info["error"])

            policy0 = sys_root / "devices" / "system" / "cpu" / "cpufreq" / "policy0"
            _write_node(policy0 / "scaling_governor", "interactive\n", 0o644)
            cpu0_dir = sys_root / "devices" / "system" / "cpu" / "cpu0"
            cpu0_dir.mkdir(parents=True)
            cpu0_cpufreq = cpu0_dir / "cpufreq"
            os.symlink(os.path.join("..", "cpufreq", "policy0"), cpu0_cpufreq)

            cpu_info = inspect_sysfs_node(str(cpu0_cpufreq / "scaling_governor"))
            self.assertTrue(cpu_info["exists"])
            self.assertTrue(cpu_info["write_eligible"])
            self.assertEqual(cpu_info["verification_status"], VERIFY_WRITABLE)
            self.assertEqual(cpu_info["value"], "interactive")
            self.assertIsNone(cpu_info["error"])

    def test_rejects_leaf_symlink_directory_fifo_and_dev_null(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # Leaf symlink to writable regular file
            real_file = base / "real_governor"
            _write_node(real_file, "performance\n", 0o644)
            leaf_link = base / "leaf_governor_link"
            os.symlink(real_file, leaf_link)
            link_info = inspect_sysfs_node(str(leaf_link))
            self.assertFalse(link_info["write_eligible"])
            self.assertEqual(link_info["verification_status"], VERIFY_UNVERIFIED)
            self.assertIsNone(link_info["value"])
            self.assertIn("symlink", (link_info["error"] or "").lower())

            # Dangling leaf symlink
            dangling_link = base / "dangling_link"
            os.symlink(base / "no_such_target", dangling_link)
            dangling_info = inspect_sysfs_node(str(dangling_link))
            self.assertFalse(dangling_info["write_eligible"])
            self.assertEqual(dangling_info["verification_status"], VERIFY_UNVERIFIED)
            self.assertIsNone(dangling_info["value"])
            self.assertIn("symlink", (dangling_info["error"] or "").lower())

            # Directory
            subdir = base / "subdir_node"
            subdir.mkdir()
            dir_info = inspect_sysfs_node(str(subdir))
            self.assertFalse(dir_info["write_eligible"])
            self.assertEqual(dir_info["verification_status"], VERIFY_UNVERIFIED)
            self.assertIsNone(dir_info["value"])
            self.assertIn("non-regular", (dir_info["error"] or "").lower())

            # Readerless FIFO must not hang
            if hasattr(os, "mkfifo") and hasattr(os, "O_NONBLOCK"):
                fifo = base / "readerless.fifo"
                os.mkfifo(fifo)
                start = time.monotonic()
                fifo_info = inspect_sysfs_node(str(fifo))
                elapsed = time.monotonic() - start
                self.assertLess(elapsed, 1.0)
                self.assertFalse(fifo_info["write_eligible"])
                self.assertEqual(fifo_info["verification_status"], VERIFY_UNVERIFIED)
                self.assertIsNone(fifo_info["value"])
                self.assertIn("non-regular", (fifo_info["error"] or "").lower())

            # Character device (/dev/null)
            if os.path.exists("/dev/null"):
                devnull_info = inspect_sysfs_node("/dev/null")
                self.assertFalse(devnull_info["write_eligible"])
                self.assertEqual(
                    devnull_info["verification_status"], VERIFY_UNVERIFIED
                )
                self.assertIsNone(devnull_info["value"])
                self.assertIn("non-regular", (devnull_info["error"] or "").lower())


class TestProbePersistenceErrorSurfacing(unittest.TestCase):
    def test_run_capability_probe_standby_records_manifest_write_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            missing_sys = base / "missing_sys"
            # Point manifest_out at an existing directory so atomic_write_json raises OSError
            bad_manifest_path = base / "manifest_dir"
            bad_manifest_path.mkdir()

            manifest = run_capability_probe(
                sys_root=str(missing_sys),
                env={ENV_OPT_IN: "1"},
                manifest_out=str(bad_manifest_path),
            )
            self.assertEqual(manifest["status"], STATUS_STANDBY)
            self.assertEqual(manifest["reason"], STANDBY_SYSFS_UNAVAILABLE)
            self.assertIn("manifest_write_error", manifest)
            self.assertTrue(manifest["manifest_write_error"])

    def test_run_capability_probe_ok_transitions_to_standby_write_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sys_root = _build_minimal_sysfs(base / "sys")
            bad_manifest_path = base / "manifest_dir"
            bad_manifest_path.mkdir()

            manifest = run_capability_probe(
                sys_root=str(sys_root),
                env={ENV_OPT_IN: "1"},
                manifest_out=str(bad_manifest_path),
            )
            self.assertEqual(manifest["status"], STATUS_STANDBY)
            self.assertEqual(manifest["reason"], STANDBY_WRITE_ERROR)
            self.assertIn("manifest_write_error", manifest)
            self.assertTrue(manifest["manifest_write_error"])

    def test_run_benchmark_transitions_to_standby_write_error_on_jsonl_failure(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sys_root = _build_minimal_sysfs(base / "sys")
            bad_log_path = base / "log_dir"
            bad_log_path.mkdir()

            bench = run_benchmark(
                duration_seconds=0.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                log_path=str(bad_log_path),
                env={ENV_OPT_IN: "1"},
                max_samples=2,
            )
            self.assertEqual(bench["status"], STATUS_STANDBY)
            self.assertEqual(bench["reason"], STANDBY_WRITE_ERROR)
            self.assertGreaterEqual(len(bench["write_errors"]), 1)

    def test_main_exit_codes_for_ok_standby_and_persistence_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sys_root = _build_minimal_sysfs(base / "sys")
            missing_sys = base / "missing_sys"
            bad_manifest = base / "bad_manifest_dir"
            bad_manifest.mkdir()
            bad_log = base / "bad_log_dir"
            bad_log.mkdir()
            good_manifest = base / "capability_manifest.json"
            good_log = base / "benchmark.jsonl"

            # 1. Opt-in disabled -> STANDBY, exit 0
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop(ENV_OPT_IN, None)
                with contextlib.redirect_stdout(buf):
                    rc = probe_main(["--sys-root", str(sys_root)])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], STATUS_STANDBY)
            self.assertEqual(payload["reason"], STANDBY_OPT_IN_DISABLED)

            # 2. Normal STANDBY (sysfs unavailable, no write error) -> exit 0
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {ENV_OPT_IN: "1"}):
                with contextlib.redirect_stdout(buf):
                    rc = probe_main(["--sys-root", str(missing_sys)])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], STATUS_STANDBY)
            self.assertEqual(payload["reason"], STANDBY_SYSFS_UNAVAILABLE)

            # 3. Normal OK probe + benchmark -> exit 0
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {ENV_OPT_IN: "1"}):
                with contextlib.redirect_stdout(buf):
                    rc = probe_main(
                        [
                            "--sys-root",
                            str(sys_root),
                            "--manifest-out",
                            str(good_manifest),
                            "--benchmark-seconds",
                            "0.01",
                            "--interval",
                            "0.05",
                            "--max-samples",
                            "1",
                            "--log-path",
                            str(good_log),
                        ]
                    )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], STATUS_OK)
            self.assertTrue(good_manifest.is_file())
            self.assertTrue(good_log.is_file())

            # 4. OK-branch manifest write failure -> STANDBY_WRITE_ERROR, skips benchmark, exit 1
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {ENV_OPT_IN: "1"}):
                with contextlib.redirect_stdout(buf):
                    rc = probe_main(
                        [
                            "--sys-root",
                            str(sys_root),
                            "--manifest-out",
                            str(bad_manifest),
                            "--benchmark-seconds",
                            "0.01",
                            "--max-samples",
                            "1",
                            "--log-path",
                            str(base / "should_not_run.jsonl"),
                        ]
                    )
            self.assertEqual(rc, 1)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], STATUS_STANDBY)
            self.assertEqual(payload["reason"], STANDBY_WRITE_ERROR)
            self.assertIn("manifest_write_error", payload)
            self.assertNotIn("benchmark", payload)
            self.assertFalse((base / "should_not_run.jsonl").exists())

            # 5. STANDBY-branch manifest write failure -> manifest_write_error, exit 1
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {ENV_OPT_IN: "1"}):
                with contextlib.redirect_stdout(buf):
                    rc = probe_main(
                        [
                            "--sys-root",
                            str(missing_sys),
                            "--manifest-out",
                            str(bad_manifest),
                        ]
                    )
            self.assertEqual(rc, 1)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], STATUS_STANDBY)
            self.assertEqual(payload["reason"], STANDBY_SYSFS_UNAVAILABLE)
            self.assertIn("manifest_write_error", payload)

            # 6. Benchmark JSONL write failure -> STANDBY_WRITE_ERROR, exit 1
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {ENV_OPT_IN: "1"}):
                with contextlib.redirect_stdout(buf):
                    rc = probe_main(
                        [
                            "--sys-root",
                            str(sys_root),
                            "--benchmark-seconds",
                            "0.01",
                            "--interval",
                            "0.05",
                            "--max-samples",
                            "1",
                            "--log-path",
                            str(bad_log),
                        ]
                    )
            self.assertEqual(rc, 1)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], STATUS_STANDBY)
            self.assertEqual(payload["benchmark"]["status"], STATUS_STANDBY)
            self.assertEqual(payload["benchmark"]["reason"], STANDBY_WRITE_ERROR)
            self.assertGreaterEqual(len(payload["benchmark"]["write_errors"]), 1)


if __name__ == "__main__":
    unittest.main()
