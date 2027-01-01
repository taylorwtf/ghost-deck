#!/usr/bin/env python3
"""Unit tests for deck/lab/kernel_tier1 (Kconfig validator, DTB verifier, audit probe)."""

from __future__ import annotations

import contextlib
import errno
import gzip
import io
import json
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
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab import kernel_tier1, prima_con_mode, runtime, wifi_monitor_probe
from deck.lab.kernel_tier1 import audit_probe, dtb_verify, kconfig, prima_monitor_probe


def make_synthetic_fdt(totalsize: int = kernel_tier1.EXPECTED_DTB_TOTALSIZE) -> bytes:
    """Build a valid synthetic FDT binary blob of exact length ``totalsize``."""
    off_mem_rsvmap = 40
    off_dt_struct = 64
    size_dt_struct = 32
    off_dt_strings = 96
    size_dt_strings = 16
    header = struct.pack(
        dtb_verify.FDT_HEADER_FMT,
        kernel_tier1.FDT_MAGIC,
        totalsize,
        off_dt_struct,
        off_dt_strings,
        off_mem_rsvmap,
        17,  # version
        16,  # last_comp_version
        0,   # boot_cpuid_phys
        size_dt_strings,
        size_dt_struct,
    )
    return header + b"\x00" * (totalsize - len(header))


def make_synthetic_image_gz_dtb(
    totalsize: int = kernel_tier1.EXPECTED_DTB_TOTALSIZE,
    *,
    embed_decoy_magic: bool = True,
) -> tuple[bytes, bytes]:
    """Build a synthetic Image.gz-dtb with a valid gzip prefix and trailing FDT."""
    raw_kernel = b"TBX704_SYNTHETIC_KERNEL_" * 64
    if embed_decoy_magic:
        # Include coincidental FDT magic bytes inside compressed stream payload
        raw_kernel += dtb_verify.FDT_MAGIC_BYTES + b"\x00" * 64
    gz_prefix = gzip.compress(raw_kernel)
    dtb = make_synthetic_fdt(totalsize=totalsize)
    return gz_prefix + dtb, dtb


class TestKconfigValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="kt1_kconfig_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_shipped_tier1_fragment_passes(self) -> None:
        res = kconfig.validate_kconfig_file(kernel_tier1.DEFAULT_FRAGMENT_PATH)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "PASS")
        self.assertEqual(res["missing_or_disabled"], [])
        self.assertEqual(res["forbidden_enabled"], [])
        self.assertEqual(res["malformed_lines"], [])
        self.assertEqual(len(kernel_tier1.REQUIRED_TIER1_FLAGS), 11)
        self.assertIn("CONFIG_MODULE_UNLOAD", kernel_tier1.REQUIRED_TIER1_FLAGS)
        for flag in kernel_tier1.REQUIRED_TIER1_FLAGS:
            self.assertEqual(res["required_flags"][flag], "y")

    def test_missing_module_unload_fails(self) -> None:
        base = kernel_tier1.DEFAULT_FRAGMENT_PATH.read_text(encoding="utf-8")

        disabled_frag = self.tmpdir / "disabled_module_unload.fragment"
        disabled_frag.write_text(
            base.replace("CONFIG_MODULE_UNLOAD=y", "# CONFIG_MODULE_UNLOAD is not set"),
            encoding="utf-8",
        )
        res_disabled = kconfig.validate_kconfig_file(disabled_frag)
        self.assertFalse(res_disabled["ok"])
        self.assertEqual(res_disabled["status"], "FAIL")
        self.assertIn("CONFIG_MODULE_UNLOAD=n", res_disabled["missing_or_disabled"])
        self.assertFalse(res_disabled["feature_groups"]["modules"]["ok"])

        absent_frag = self.tmpdir / "absent_module_unload.fragment"
        absent_frag.write_text(
            "\n".join(
                line for line in base.splitlines() if line.strip() != "CONFIG_MODULE_UNLOAD=y"
            )
            + "\n",
            encoding="utf-8",
        )
        res_absent = kconfig.validate_kconfig_file(absent_frag)
        self.assertFalse(res_absent["ok"])
        self.assertEqual(res_absent["status"], "FAIL")
        self.assertIn("CONFIG_MODULE_UNLOAD=ABSENT", res_absent["missing_or_disabled"])

    def test_missing_required_flag_fails(self) -> None:
        frag = self.tmpdir / "missing_vxlan.fragment"
        text = kernel_tier1.DEFAULT_FRAGMENT_PATH.read_text(encoding="utf-8")
        text = text.replace("CONFIG_VXLAN=y", "# CONFIG_VXLAN is not set")
        frag.write_text(text, encoding="utf-8")

        res = kconfig.validate_kconfig_file(frag)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "FAIL")
        self.assertIn("CONFIG_VXLAN=n", res["missing_or_disabled"])

    def test_forbidden_non_tier1_flags_are_rejected(self) -> None:
        base = kernel_tier1.DEFAULT_FRAGMENT_PATH.read_text(encoding="utf-8")
        forbidden_cases = [
            "CONFIG_KPROBES=y",
            "CONFIG_KPROBE_EVENTS=y",
            "CONFIG_BPF_SYSCALL=y",
            "CONFIG_IIO=y",
            "CONFIG_IIO_BUFFER=y",
            "CONFIG_CPU_FREQ_GOV_SCHEDUTIL=y",
            "CONFIG_USB_G_HID=m",
            "CONFIG_USB_CONFIGFS_F_HID=y",
            "CONFIG_USB_F_HID=y",
        ]
        for line in forbidden_cases:
            with self.subTest(line=line):
                frag = self.tmpdir / "bad.fragment"
                frag.write_text(base + "\n" + line + "\n", encoding="utf-8")
                res = kconfig.validate_kconfig_file(frag)
                self.assertFalse(res["ok"], f"Expected rejection for {line}")
                self.assertEqual(len(res["forbidden_enabled"]), 1)

    def test_disabled_forbidden_flags_in_full_config_are_allowed(self) -> None:
        base = kernel_tier1.DEFAULT_FRAGMENT_PATH.read_text(encoding="utf-8")
        full = (
            base
            + "\n# CONFIG_KPROBES is not set\n"
            + "# CONFIG_BPF_SYSCALL is not set\n"
            + "# CONFIG_IIO is not set\n"
            + "# CONFIG_CPU_FREQ_GOV_SCHEDUTIL is not set\n"
            + "# CONFIG_USB_G_HID is not set\n"
        )
        cfg_gz = self.tmpdir / "config.gz"
        cfg_gz.write_bytes(gzip.compress(full.encode("utf-8")))
        res = kconfig.validate_kconfig_file(cfg_gz)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["forbidden_enabled"], [])

    def test_symlink_fragment_rejected(self) -> None:
        sym = self.tmpdir / "sym.fragment"
        os.symlink(kernel_tier1.DEFAULT_FRAGMENT_PATH, sym)
        res = kconfig.validate_kconfig_file(sym)
        self.assertFalse(res["ok"])
        self.assertIn("UNSAFE_SYMLINK", str(res["error"]))

    def test_corrupt_gzip_streams_return_structured_gzip_error(self) -> None:
        valid_gz = gzip.compress(b"CONFIG_MODULES=y\n")
        bad_crc = bytearray(valid_gz)
        bad_crc[-8] ^= 0xFF  # corrupt CRC32 field

        cases = [
            (
                "corrupt_deflate",
                b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03\xff\xff\xff\xff\xff\xff\xff\xff",
            ),
            ("truncated_gzip", valid_gz[:12]),
            ("bad_crc32", bytes(bad_crc)),
        ]
        for name, payload in cases:
            with self.subTest(case=name):
                cfg_gz = self.tmpdir / f"{name}.gz"
                cfg_gz.write_bytes(payload)
                text, err = kconfig.read_kconfig_file(cfg_gz)
                self.assertEqual(text, "")
                self.assertIsNotNone(err)
                self.assertTrue(str(err).startswith("GZIP_ERROR:"), err)

                res = kconfig.validate_kconfig_file(cfg_gz)
                self.assertFalse(res["ok"])
                self.assertEqual(res["status"], "FAIL")
                self.assertTrue(str(res["error"]).startswith("GZIP_ERROR:"), res)

    def test_unreadable_kconfig_eacces_returns_open_error(self) -> None:
        frag = self.tmpdir / "unreadable.fragment"
        frag.write_text("CONFIG_MODULES=y\n", encoding="utf-8")
        real_open = os.open

        def fake_open(path: object, *args: object, **kwargs: object) -> int:
            if os.fspath(path) == os.fspath(frag):
                raise PermissionError(errno.EACCES, "Permission denied", os.fspath(frag))
            return real_open(path, *args, **kwargs)

        with mock.patch("os.open", side_effect=fake_open):
            res = kconfig.validate_kconfig_file(frag)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "FAIL")
        self.assertTrue(str(res["error"]).startswith(f"OPEN_ERROR:{errno.EACCES}:"), res)

    def test_fifo_kconfig_rejected_immediately_with_not_regular_file(self) -> None:
        fifo = self.tmpdir / "kconfig.fifo"
        os.mkfifo(fifo)

        t0 = time.monotonic()
        text, err = kconfig.read_kconfig_file(fifo)
        elapsed = time.monotonic() - t0
        self.assertEqual(text, "")
        self.assertEqual(err, f"NOT_REGULAR_FILE:{fifo}")
        self.assertLess(elapsed, 0.1)

        buf = io.StringIO()
        t1 = time.monotonic()
        with contextlib.redirect_stdout(buf):
            rc = kconfig.main(["--fragment", str(fifo), "--compact"])
        elapsed_cli = time.monotonic() - t1
        self.assertEqual(rc, 1)
        self.assertLess(elapsed_cli, 0.1)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "FAIL")
        self.assertEqual(payload["error"], f"NOT_REGULAR_FILE:{fifo}")

    def test_gzip_bomb_aborts_before_full_expansion(self) -> None:
        # 16 MiB of repetitive valid-looking content compresses well under 65 KB
        bomb_gz = self.tmpdir / "bomb.gz"
        compressed = gzip.compress(b"A" * (16 * 1024 * 1024), compresslevel=9)
        self.assertLess(len(compressed), 65536)
        bomb_gz.write_bytes(compressed)

        bytes_read = 0
        orig_gzip_read = gzip.GzipFile.read

        def tracking_read(self_gz: gzip.GzipFile, size: int = -1) -> bytes:
            nonlocal bytes_read
            chunk = orig_gzip_read(self_gz, size)
            bytes_read += len(chunk)
            return chunk

        with mock.patch.object(gzip.GzipFile, "read", tracking_read):
            text, err = kconfig.read_kconfig_file(bomb_gz)

        self.assertEqual(text, "")
        self.assertIsNotNone(err)
        self.assertTrue(str(err).startswith("GZIP_ERROR:"), err)
        # Must abort immediately upon crossing the 8 MiB ceiling (not expand all 16 MiB)
        self.assertEqual(bytes_read, kconfig.MAX_KCONFIG_DECOMPRESSED_BYTES + 1)

    def test_oversized_kconfig_returns_file_too_large(self) -> None:
        # Disk file exceeding 4 MiB raw cap (sparse via os.truncate)
        big_frag = self.tmpdir / "huge.fragment"
        big_frag.write_bytes(b"")
        os.truncate(big_frag, kconfig.MAX_KCONFIG_RAW_BYTES + 1)

        text, err = kconfig.read_kconfig_file(big_frag)
        self.assertEqual(text, "")
        self.assertTrue(str(err).startswith("FILE_TOO_LARGE:"), err)

        # Simulated zero-size procfs file exceeding custom raw cap caught in bounded os.read loop
        small_frag = self.tmpdir / "procfs_frag"
        small_frag.write_text("CONFIG_MODULES=y\n" * 64, encoding="utf-8")
        real_fstat = os.fstat

        def _fake_zero_fstat(fd: int) -> object:
            st = real_fstat(fd)
            return os.stat_result(
                (st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, 0, st.st_atime, st.st_mtime, st.st_ctime)
            )

        with mock.patch.object(runtime.os, "fstat", side_effect=_fake_zero_fstat):
            text_p, err_p = kconfig.read_kconfig_file(small_frag, max_raw_bytes=128)
        self.assertEqual(text_p, "")
        self.assertTrue(str(err_p).startswith("FILE_TOO_LARGE:"), err_p)


class TestDtbVerifier(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="kt1_dtb_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_valid_standalone_dtb_and_image_gz_dtb(self) -> None:
        img_bytes, dtb_bytes = make_synthetic_image_gz_dtb()
        img_path = self.tmpdir / "Image.gz-dtb"
        dtb_path = self.tmpdir / "tbx704-msm8953-qrd.dtb"
        img_path.write_bytes(img_bytes)
        dtb_path.write_bytes(dtb_bytes)

        res_dtb = dtb_verify.verify_standalone_dtb(dtb_path)
        self.assertTrue(res_dtb["ok"], res_dtb)
        self.assertEqual(res_dtb["fdt_header"]["totalsize"], 252_059)

        res_img = dtb_verify.verify_image_gz_dtb(img_path, standalone_dtb_path=dtb_path)
        self.assertTrue(res_img["ok"], res_img)
        self.assertEqual(res_img["remaining_bytes"], 252_059)
        self.assertTrue(res_img["byte_match_standalone"])
        self.assertTrue(res_img["has_gzip_magic"])

    def test_dtb_size_mismatch_fails_closed(self) -> None:
        img_bytes, _ = make_synthetic_image_gz_dtb(totalsize=252_000)
        img_path = self.tmpdir / "Image.gz-dtb"
        img_path.write_bytes(img_bytes)

        res = dtb_verify.verify_image_gz_dtb(img_path)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "FAIL")
        self.assertTrue(any("DTB_TOTALSIZE_MISMATCH" in e for e in res["errors"]))

    def test_trailing_garbage_after_dtb_fails_closed(self) -> None:
        img_bytes, _ = make_synthetic_image_gz_dtb()
        img_path = self.tmpdir / "Image.gz-dtb"
        img_path.write_bytes(img_bytes + b"\x00\x00\x00\x00")

        res = dtb_verify.verify_image_gz_dtb(img_path)
        self.assertFalse(res["ok"])
        self.assertTrue(any("FDT_TRAILING_BYTES_MISMATCH" in e for e in res["errors"]))

    def test_standalone_dtb_byte_mismatch_fails_closed(self) -> None:
        img_bytes, dtb_bytes = make_synthetic_image_gz_dtb()
        mutated_dtb = bytearray(dtb_bytes)
        mutated_dtb[-1] ^= 0xFF
        img_path = self.tmpdir / "Image.gz-dtb"
        dtb_path = self.tmpdir / "other.dtb"
        img_path.write_bytes(img_bytes)
        dtb_path.write_bytes(bytes(mutated_dtb))

        res = dtb_verify.verify_image_gz_dtb(img_path, standalone_dtb_path=dtb_path)
        self.assertFalse(res["ok"])
        self.assertFalse(res["byte_match_standalone"])
        self.assertIn("STANDALONE_DTB_BYTE_MISMATCH", res["errors"])

    def test_stock_boot_img_offset_verification(self) -> None:
        # Use a smaller synthetic offset for fast test execution while exercising exact logic
        synthetic_offset = 4096
        dtb = make_synthetic_fdt(totalsize=252_059)
        boot_bytes = b"\xAA" * synthetic_offset + dtb + b"\xBB" * 1024
        boot_path = self.tmpdir / "stock_boot.img"
        boot_path.write_bytes(boot_bytes)

        res = dtb_verify.verify_stock_boot_img_fdt(
            boot_path,
            expected_offset=synthetic_offset,
            expected_totalsize=252_059,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["fdt_header"]["totalsize"], 252_059)

    def test_missing_file_reports_standby_and_symlink_fails(self) -> None:
        missing = self.tmpdir / "nonexistent.dtb"
        res = dtb_verify.verify_standalone_dtb(missing)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "STANDBY")

        real = self.tmpdir / "real.dtb"
        real.write_bytes(make_synthetic_fdt())
        sym = self.tmpdir / "sym.dtb"
        os.symlink(real, sym)
        res_sym = dtb_verify.verify_standalone_dtb(sym)
        self.assertFalse(res_sym["ok"])
        self.assertEqual(res_sym["status"], "FAIL")
        self.assertIn("UNSAFE_SYMLINK", str(res_sym["error"]))

    def test_fifo_rejected_immediately_across_dtb_verify_modes(self) -> None:
        fifo = self.tmpdir / "artifact.fifo"
        os.mkfifo(fifo)

        for label, fn in (
            ("standalone_dtb", lambda: dtb_verify.verify_standalone_dtb(fifo)),
            ("image_gz_dtb", lambda: dtb_verify.verify_image_gz_dtb(fifo)),
            ("stock_boot_img", lambda: dtb_verify.verify_stock_boot_img_fdt(fifo)),
        ):
            with self.subTest(mode=label):
                t0 = time.monotonic()
                res = fn()
                elapsed = time.monotonic() - t0
                self.assertFalse(res["ok"])
                self.assertEqual(res["status"], "FAIL")
                self.assertEqual(res["error"], f"NOT_REGULAR_FILE:{fifo}")
                self.assertLess(elapsed, 0.1)

        buf = io.StringIO()
        t1 = time.monotonic()
        with contextlib.redirect_stdout(buf):
            rc = dtb_verify.main(["--dtb-only", str(fifo), "--compact"])
        elapsed_cli = time.monotonic() - t1
        self.assertEqual(rc, 1)
        self.assertLess(elapsed_cli, 0.1)
        cli_payload = json.loads(buf.getvalue())
        self.assertEqual(cli_payload["error"], f"NOT_REGULAR_FILE:{fifo}")

    def test_oversized_dtb_and_image_return_file_too_large(self) -> None:
        big_dtb = self.tmpdir / "oversized.dtb"
        big_dtb.write_bytes(b"")
        os.truncate(big_dtb, dtb_verify.MAX_STANDALONE_DTB_BYTES + 1)
        res_dtb = dtb_verify.verify_standalone_dtb(big_dtb)
        self.assertFalse(res_dtb["ok"])
        self.assertEqual(res_dtb["status"], "FAIL")
        self.assertTrue(str(res_dtb["error"]).startswith("FILE_TOO_LARGE:"), res_dtb)

        big_img = self.tmpdir / "oversized_Image.gz-dtb"
        big_img.write_bytes(b"")
        os.truncate(big_img, dtb_verify.MAX_IMAGE_OR_BOOT_IMG_BYTES + 1)
        res_img = dtb_verify.verify_image_gz_dtb(big_img)
        self.assertFalse(res_img["ok"])
        self.assertEqual(res_img["status"], "FAIL")
        self.assertTrue(str(res_img["error"]).startswith("FILE_TOO_LARGE:"), res_img)

        res_boot = dtb_verify.verify_stock_boot_img_fdt(big_img)
        self.assertFalse(res_boot["ok"])
        self.assertEqual(res_boot["status"], "FAIL")
        self.assertTrue(str(res_boot["error"]).startswith("FILE_TOO_LARGE:"), res_boot)


class TestAuditProbeAndIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="kt1_audit_test_"))
        self.runtime_root = self.tmpdir / "lab_runtime"
        self.env_on = {
            kernel_tier1.ENV_OPT_IN: "1",
            runtime.ENV_RUNTIME_ROOT: str(self.runtime_root),
        }

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _create_passing_proc_tree(self) -> tuple[Path, Path, Path, Path]:
        cfg_gz = self.tmpdir / "config.gz"
        frag_text = kernel_tier1.DEFAULT_FRAGMENT_PATH.read_text(encoding="utf-8")
        cfg_gz.write_bytes(gzip.compress(frag_text.encode("utf-8")))

        modules = self.tmpdir / "modules"
        modules.write_text(
            "wlan 4194304 0 - Live 0xffffffbffc000000\n"
            "ftdi_sio 45056 0 - Live 0xffffffbffc400000\n",
            encoding="utf-8",
        )

        version = self.tmpdir / "version"
        version.write_text(
            "Linux version 3.18.140-lineageos-gf21bb40e154a "
            "(builder@deathstar) (gcc version 14.2.0) #1 SMP PREEMPT\n",
            encoding="utf-8",
        )

        pstore = self.tmpdir / "pstore"
        pstore.mkdir()
        return cfg_gz, modules, version, pstore

    def test_opt_in_disabled_returns_standby(self) -> None:
        report = audit_probe.run_audit(env={})
        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], kernel_tier1.REASON_OPT_IN_DISABLED)
        self.assertTrue(len(report["unverified_hardware_assumptions"]) >= 4)

    def test_missing_config_gz_returns_standby_zero_mock(self) -> None:
        _, modules, version, pstore = self._create_passing_proc_tree()
        report = audit_probe.run_audit(
            env=self.env_on,
            config_gz_path=self.tmpdir / "missing_config.gz",
            modules_path=modules,
            version_path=version,
            pstore_dir=pstore,
        )
        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], kernel_tier1.REASON_CONFIG_GZ_MISSING)
        self.assertFalse(report["kconfig"]["present"])
        self.assertEqual(report["kconfig"]["required_flags"], {})

    def test_missing_proc_modules_returns_standby_zero_mock(self) -> None:
        cfg_gz, _, version, pstore = self._create_passing_proc_tree()
        report = audit_probe.run_audit(
            env=self.env_on,
            config_gz_path=cfg_gz,
            modules_path=self.tmpdir / "missing_modules",
            version_path=version,
            pstore_dir=pstore,
        )
        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], kernel_tier1.REASON_PROC_MODULES_MISSING)
        self.assertFalse(report["modules"]["present"])
        self.assertEqual(report["modules"]["loaded_modules"], [])

    def test_corrupt_config_gz_fails_closed_with_exit_code_1(self) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()
        valid_gz = cfg_gz.read_bytes()
        bad_crc = bytearray(valid_gz)
        bad_crc[-8] ^= 0xFF

        cases = [
            (
                "corrupt_deflate",
                b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03\xff\xff\xff\xff\xff\xff\xff\xff",
            ),
            ("truncated_gzip", valid_gz[:12]),
            ("bad_crc32", bytes(bad_crc)),
        ]
        for name, payload in cases:
            with self.subTest(case=name):
                cfg_gz.write_bytes(payload)
                report = audit_probe.run_audit(
                    env=self.env_on,
                    config_gz_path=cfg_gz,
                    modules_path=modules,
                    version_path=version,
                    pstore_dir=pstore,
                )
                self.assertEqual(report["status"], "FAIL", report)
                self.assertFalse(report["kconfig"]["present"])
                self.assertTrue(
                    str(report["kconfig"]["error"]).startswith("GZIP_ERROR:"),
                    report["kconfig"],
                )
                self.assertTrue(
                    any(f.startswith("KCONFIG_READ_FAILED:GZIP_ERROR:") for f in report["failures"]),
                    report["failures"],
                )

                buf = io.StringIO()
                with mock.patch.dict(os.environ, self.env_on, clear=False):
                    with contextlib.redirect_stdout(buf):
                        rc = audit_probe.main(
                            [
                                "--config-gz",
                                str(cfg_gz),
                                "--modules",
                                str(modules),
                                "--version",
                                str(version),
                                "--pstore-dir",
                                str(pstore),
                                "--compact",
                            ]
                        )
                self.assertEqual(rc, 1, buf.getvalue())
                cli_payload = json.loads(buf.getvalue())
                self.assertEqual(cli_payload["status"], "FAIL")

    def test_eacces_on_config_gz_and_modules_fails_closed_with_exit_code_1(self) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()
        real_open = os.open

        def make_eacces_open(target: Path):
            target_str = os.fspath(target)

            def _open(path: object, *args: object, **kwargs: object) -> int:
                if os.fspath(path) == target_str:
                    raise PermissionError(errno.EACCES, "Permission denied", target_str)
                return real_open(path, *args, **kwargs)

            return _open

        for label, blocked_path, expected_prefix, section_key in (
            ("config_gz", cfg_gz, f"KCONFIG_READ_FAILED:OPEN_ERROR:{errno.EACCES}:", "kconfig"),
            ("modules", modules, f"PROC_MODULES_READ_FAILED:OPEN_ERROR:{errno.EACCES}:", "modules"),
        ):
            with self.subTest(blocked=label):
                with mock.patch("os.open", side_effect=make_eacces_open(blocked_path)):
                    report = audit_probe.run_audit(
                        env=self.env_on,
                        config_gz_path=cfg_gz,
                        modules_path=modules,
                        version_path=version,
                        pstore_dir=pstore,
                    )
                    self.assertEqual(report["status"], "FAIL", report)
                    self.assertTrue(
                        str(report[section_key]["error"]).startswith(f"OPEN_ERROR:{errno.EACCES}:"),
                        report[section_key],
                    )
                    self.assertTrue(
                        any(f.startswith(expected_prefix) for f in report["failures"]),
                        report["failures"],
                    )

                    buf = io.StringIO()
                    with mock.patch.dict(os.environ, self.env_on, clear=False):
                        with contextlib.redirect_stdout(buf):
                            rc = audit_probe.main(
                                [
                                    "--config-gz",
                                    str(cfg_gz),
                                    "--modules",
                                    str(modules),
                                    "--version",
                                    str(version),
                                    "--pstore-dir",
                                    str(pstore),
                                    "--compact",
                                ]
                            )
                    self.assertEqual(rc, 1, buf.getvalue())
                    self.assertEqual(json.loads(buf.getvalue())["status"], "FAIL")

    def test_missing_config_gz_does_not_mask_modules_eacces(self) -> None:
        _, modules, version, pstore = self._create_passing_proc_tree()
        real_open = os.open
        modules_str = os.fspath(modules)

        def fake_open(path: object, *args: object, **kwargs: object) -> int:
            if os.fspath(path) == modules_str:
                raise PermissionError(errno.EACCES, "Permission denied", modules_str)
            return real_open(path, *args, **kwargs)

        with mock.patch("os.open", side_effect=fake_open):
            report = audit_probe.run_audit(
                env=self.env_on,
                config_gz_path=self.tmpdir / "missing_config.gz",
                modules_path=modules,
                version_path=version,
                pstore_dir=pstore,
            )
        self.assertEqual(report["status"], "FAIL", report)
        self.assertTrue(
            str(report["kconfig"]["error"]).startswith("MISSING_FILE:"),
            report["kconfig"],
        )
        self.assertTrue(
            str(report["modules"]["error"]).startswith(f"OPEN_ERROR:{errno.EACCES}:"),
            report["modules"],
        )
        self.assertTrue(
            any(
                f.startswith(f"PROC_MODULES_READ_FAILED:OPEN_ERROR:{errno.EACCES}:")
                for f in report["failures"]
            ),
            report["failures"],
        )

    def test_full_passing_audit_writes_report_and_rotating_jsonl(self) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()
        report = audit_probe.run_audit(
            env=self.env_on,
            config_gz_path=cfg_gz,
            modules_path=modules,
            version_path=version,
            pstore_dir=pstore,
        )
        self.assertEqual(report["status"], "PASS", report)
        self.assertEqual(report["reason"], "OK")
        self.assertTrue(report["kconfig"]["ok"])
        self.assertEqual(report["modules"]["module_count"], 2)
        self.assertTrue(report["version"]["vermagic_match"])
        self.assertTrue(report["pstore"]["clean"])

        latest = self.runtime_root / "kernel_tier1" / "latest_audit.json"
        history = self.runtime_root / "kernel_tier1" / "audit_history.jsonl"
        self.assertTrue(latest.is_file())
        self.assertTrue(history.is_file())
        lines = [json.loads(l) for l in history.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["status"], "PASS")

    def test_audit_probe_fails_when_module_unload_missing(self) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()
        frag_text = kernel_tier1.DEFAULT_FRAGMENT_PATH.read_text(encoding="utf-8")
        cfg_gz.write_bytes(
            gzip.compress(
                frag_text.replace(
                    "CONFIG_MODULE_UNLOAD=y", "# CONFIG_MODULE_UNLOAD is not set"
                ).encode("utf-8")
            )
        )
        report = audit_probe.run_audit(
            env=self.env_on,
            config_gz_path=cfg_gz,
            modules_path=modules,
            version_path=version,
            pstore_dir=pstore,
        )
        self.assertEqual(report["status"], "FAIL")
        self.assertIn("KCONFIG_TIER1_VALIDATION_FAILED", report["failures"])
        self.assertIn("CONFIG_MODULE_UNLOAD=n", report["kconfig"]["missing_or_disabled"])

    def test_pstore_crash_artifact_and_vermagic_mismatch_fail(self) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()
        (pstore / "console-ramoops-0").write_text("Kernel panic - not syncing\n", encoding="utf-8")
        version.write_text("Linux version 4.9.337-other (gcc) #1 SMP\n", encoding="utf-8")

        report = audit_probe.run_audit(
            env=self.env_on,
            config_gz_path=cfg_gz,
            modules_path=modules,
            version_path=version,
            pstore_dir=pstore,
        )
        self.assertEqual(report["status"], "FAIL")
        self.assertIn("VERMAGIC_MISMATCH", report["failures"])
        self.assertIn("PSTORE_CRASH_ARTIFACTS:1", report["failures"])

    def test_build_manifest_vermagic_parity_pass_and_mismatch(self) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()
        custom_release = "3.18.140-lineageos-g1234abcd5678"
        manifest = self.tmpdir / "build_manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "status": "PASS",
                    "commit": "1234abcd56789000111122223333444455556666",
                    "base_commit": "f21bb40e154a1111222233334444555566667777",
                    "git_dirty": False,
                    "kernel_release": custom_release,
                }
            ),
            encoding="utf-8",
        )
        version.write_text(
            f"Linux version {custom_release} (builder@deathstar) #1 SMP PREEMPT\n",
            encoding="utf-8",
        )

        report = audit_probe.run_audit(
            env=self.env_on,
            config_gz_path=cfg_gz,
            modules_path=modules,
            version_path=version,
            pstore_dir=pstore,
            build_manifest_path=manifest,
        )
        self.assertEqual(report["status"], "PASS", report)
        self.assertTrue(report["version"]["vermagic_match"])
        self.assertEqual(report["version"]["expected_vermagic"], custom_release)
        self.assertEqual(report["build_manifest"]["kernel_release"], custom_release)

        # Adding -dirty suffix to /proc/version must fail with VERMAGIC_MISMATCH
        version.write_text(
            f"Linux version {custom_release}-dirty (builder@deathstar) #1 SMP PREEMPT\n",
            encoding="utf-8",
        )
        report_mismatch = audit_probe.run_audit(
            env=self.env_on,
            config_gz_path=cfg_gz,
            modules_path=modules,
            version_path=version,
            pstore_dir=pstore,
            build_manifest_path=manifest,
        )
        self.assertEqual(report_mismatch["status"], "FAIL")
        self.assertIn("VERMAGIC_MISMATCH", report_mismatch["failures"])
        self.assertFalse(report_mismatch["version"]["vermagic_match"])

    def test_build_manifest_symlink_fails_closed(self) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()
        real_manifest = self.tmpdir / "real_manifest.json"
        real_manifest.write_text(
            json.dumps({"kernel_release": kernel_tier1.EXPECTED_KERNEL_RELEASE}),
            encoding="utf-8",
        )
        sym_manifest = self.tmpdir / "sym_manifest.json"
        os.symlink(real_manifest, sym_manifest)

        report = audit_probe.run_audit(
            env=self.env_on,
            config_gz_path=cfg_gz,
            modules_path=modules,
            version_path=version,
            pstore_dir=pstore,
            build_manifest_path=sym_manifest,
        )
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "BUILD_MANIFEST_INVALID")
        self.assertIn("UNSAFE_SYMLINK", str(report["build_manifest"]["error"]))

        # Verify CLI exits non-zero (fail closed)
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "deck" / "lab" / "kernel_tier1" / "audit_probe.py"),
                "--config-gz",
                str(cfg_gz),
                "--modules",
                str(modules),
                "--version",
                str(version),
                "--pstore-dir",
                str(pstore),
                "--build-manifest",
                str(sym_manifest),
                "--compact",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            env={**os.environ, **self.env_on},
            check=False,
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)

    def test_build_manifest_malformed_or_missing_kernel_release_fails_closed(self) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()
        cases = [
            ("invalid_json.json", "{not valid json"),
            ("non_dict.json", '["3.18.140"]'),
            ("missing_key.json", json.dumps({"status": "PASS"})),
            ("empty_release.json", json.dumps({"kernel_release": "   "})),
            ("space_in_release.json", json.dumps({"kernel_release": "3.18.140 extra"})),
        ]
        for filename, content in cases:
            with self.subTest(filename=filename):
                manifest = self.tmpdir / filename
                manifest.write_text(content, encoding="utf-8")
                report = audit_probe.run_audit(
                    env=self.env_on,
                    config_gz_path=cfg_gz,
                    modules_path=modules,
                    version_path=version,
                    pstore_dir=pstore,
                    build_manifest_path=manifest,
                )
                self.assertEqual(report["status"], "FAIL", report)
                self.assertEqual(report["reason"], "BUILD_MANIFEST_INVALID")

        # Missing manifest file also fails closed
        report_missing = audit_probe.run_audit(
            env=self.env_on,
            config_gz_path=cfg_gz,
            modules_path=modules,
            version_path=version,
            pstore_dir=pstore,
            build_manifest_path=self.tmpdir / "no_such_manifest.json",
        )
        self.assertEqual(report_missing["status"], "FAIL")
        self.assertEqual(report_missing["reason"], "BUILD_MANIFEST_INVALID")

    def test_build_manifest_conflicts_with_expected_vermagic(self) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()
        manifest = self.tmpdir / "conflict_manifest.json"
        manifest.write_text(
            json.dumps({"kernel_release": kernel_tier1.EXPECTED_KERNEL_RELEASE}),
            encoding="utf-8",
        )

        report = audit_probe.run_audit(
            env=self.env_on,
            config_gz_path=cfg_gz,
            modules_path=modules,
            version_path=version,
            pstore_dir=pstore,
            build_manifest_path=manifest,
            expected_vermagic=kernel_tier1.EXPECTED_KERNEL_RELEASE,
        )
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "BUILD_MANIFEST_CONFLICT")
        self.assertIn("BUILD_MANIFEST_CONFLICT", report["failures"])

        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "deck" / "lab" / "kernel_tier1" / "audit_probe.py"),
                "--config-gz",
                str(cfg_gz),
                "--modules",
                str(modules),
                "--version",
                str(version),
                "--pstore-dir",
                str(pstore),
                "--build-manifest",
                str(manifest),
                "--expected-vermagic",
                kernel_tier1.EXPECTED_KERNEL_RELEASE,
                "--compact",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            env={**os.environ, **self.env_on},
            check=False,
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)

    def test_cli_defaults_to_expected_kernel_release_without_manifest(self) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "deck" / "lab" / "kernel_tier1" / "audit_probe.py"),
                "--config-gz",
                str(cfg_gz),
                "--modules",
                str(modules),
                "--version",
                str(version),
                "--pstore-dir",
                str(pstore),
                "--compact",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            env={**os.environ, **self.env_on},
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], "PASS")
        self.assertEqual(
            payload["version"]["expected_vermagic"],
            kernel_tier1.EXPECTED_KERNEL_RELEASE,
        )

    def test_lock_contention_returns_standby(self) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()
        lock_path = self.runtime_root / "kernel_tier1" / "audit_probe.lock"
        with runtime.LabInstanceLock(lock_path):
            report = audit_probe.run_audit(
                env=self.env_on,
                config_gz_path=cfg_gz,
                modules_path=modules,
                version_path=version,
                pstore_dir=pstore,
            )
        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], runtime.STANDBY_LOCK_CONTENDED)

    def test_fifo_inputs_fail_fast_and_release_audit_lock(self) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()
        fifo = self.tmpdir / "audit_input.fifo"
        os.mkfifo(fifo)

        cases = [
            ("build_manifest", {"build_manifest_path": fifo}, lambda r: r["build_manifest"]["error"]),
            ("config_gz", {"config_gz_path": fifo}, lambda r: r["kconfig"]["error"]),
            ("modules", {"modules_path": fifo}, lambda r: r["modules"]["error"]),
            ("version", {"version_path": fifo}, lambda r: r["version"]["error"]),
        ]
        for label, override, extract_err in cases:
            with self.subTest(target=label):
                kwargs: dict[str, object] = {
                    "env": self.env_on,
                    "config_gz_path": cfg_gz,
                    "modules_path": modules,
                    "version_path": version,
                    "pstore_dir": pstore,
                }
                kwargs.update(override)
                t0 = time.monotonic()
                report = audit_probe.run_audit(**kwargs)  # type: ignore[arg-type]
                elapsed = time.monotonic() - t0
                self.assertEqual(report["status"], "FAIL", report)
                self.assertEqual(extract_err(report), f"NOT_REGULAR_FILE:{fifo}", report)
                self.assertLess(elapsed, 0.1)

                # Confirm LabInstanceLock was released cleanly (subsequent run passes)
                followup = audit_probe.run_audit(
                    env=self.env_on,
                    config_gz_path=cfg_gz,
                    modules_path=modules,
                    version_path=version,
                    pstore_dir=pstore,
                )
                self.assertEqual(followup["status"], "PASS", followup)

    def test_oversized_audit_inputs_return_file_too_large_and_release_lock(self) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()
        oversized = self.tmpdir / "oversized.txt"
        oversized.write_bytes(b"")
        os.truncate(oversized, audit_probe.MAX_PROC_TEXT_BYTES + 1)

        cases = [
            ("build_manifest", {"build_manifest_path": oversized}, lambda r: r["build_manifest"]["error"]),
            ("modules", {"modules_path": oversized}, lambda r: r["modules"]["error"]),
            ("version", {"version_path": oversized}, lambda r: r["version"]["error"]),
        ]
        for label, override, extract_err in cases:
            with self.subTest(target=label):
                kwargs: dict[str, object] = {
                    "env": self.env_on,
                    "config_gz_path": cfg_gz,
                    "modules_path": modules,
                    "version_path": version,
                    "pstore_dir": pstore,
                }
                kwargs.update(override)
                report = audit_probe.run_audit(**kwargs)  # type: ignore[arg-type]
                self.assertEqual(report["status"], "FAIL", report)
                self.assertTrue(str(extract_err(report)).startswith("FILE_TOO_LARGE:"), report)

                followup = audit_probe.run_audit(
                    env=self.env_on,
                    config_gz_path=cfg_gz,
                    modules_path=modules,
                    version_path=version,
                    pstore_dir=pstore,
                )
                self.assertEqual(followup["status"], "PASS", followup)

    def test_procfs_zero_size_files_succeed_in_audit_probe(self) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()
        real_fstat = os.fstat

        def _fake_procfs_fstat(fd: int) -> object:
            st = real_fstat(fd)
            return os.stat_result(
                (st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, 0, st.st_atime, st.st_mtime, st.st_ctime)
            )

        with mock.patch.object(runtime.os, "fstat", side_effect=_fake_procfs_fstat):
            report = audit_probe.run_audit(
                env=self.env_on,
                config_gz_path=cfg_gz,
                modules_path=modules,
                version_path=version,
                pstore_dir=pstore,
            )
        self.assertEqual(report["status"], "PASS", report)
        self.assertTrue(report["kconfig"]["ok"])
        self.assertEqual(report["modules"]["module_count"], 2)
        self.assertTrue(report["version"]["vermagic_match"])

        if os.path.exists("/proc/version"):
            real_ver = audit_probe.inspect_proc_version(Path("/proc/version"))
            self.assertTrue(real_ver["present"], real_ver)
            self.assertIsNone(real_ver["error"], real_ver)
            self.assertIsNotNone(real_ver["detected_release"], real_ver)

    def test_default_runtime_paths_under_data_local_lab(self) -> None:
        for path_val in (
            str(kernel_tier1.DEFAULT_OUT_DIR),
            str(kernel_tier1.DEFAULT_LOCK_PATH),
            str(kernel_tier1.DEFAULT_REPORT_PATH),
            str(kernel_tier1.DEFAULT_HISTORY_PATH),
        ):
            self.assertTrue(
                path_val.startswith("/data/local/lab/kernel_tier1"),
                f"Unexpected default path: {path_val}",
            )

    def test_direct_cli_execution_without_pythonpath(self) -> None:
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        scripts = [
            REPO_ROOT / "deck" / "lab" / "kernel_tier1" / "kconfig.py",
            REPO_ROOT / "deck" / "lab" / "kernel_tier1" / "dtb_verify.py",
            REPO_ROOT / "deck" / "lab" / "kernel_tier1" / "audit_probe.py",
            REPO_ROOT / "deck" / "lab" / "kernel_tier1" / "prima_monitor_probe.py",
        ]
        for script in scripts:
            proc = subprocess.run(
                [sys.executable, str(script), "--help"],
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"{script}: {proc.stderr}")

    def test_report_write_error_on_readonly_dir_and_file_parent_emits_stdout_json(self) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()

        # Case 1: PermissionError during tempfile.mkstemp (works even under UID 0)
        ro_dir = self.tmpdir / "ro_audit_dir"
        ro_dir.mkdir()
        ro_report = ro_dir / "latest_audit.json"
        with mock.patch.object(
            audit_probe.tempfile,
            "mkstemp",
            side_effect=PermissionError(errno.EACCES, "Permission denied", str(ro_dir)),
        ):
            buf = io.StringIO()
            with mock.patch.dict(os.environ, self.env_on, clear=False):
                with contextlib.redirect_stdout(buf):
                    rc = audit_probe.main(
                        [
                            "--config-gz",
                            str(cfg_gz),
                            "--modules",
                            str(modules),
                            "--version",
                            str(version),
                            "--pstore-dir",
                            str(pstore),
                            "--report-path",
                            str(ro_report),
                            "--compact",
                        ]
                    )
        self.assertEqual(rc, 0, buf.getvalue())
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "PASS")
        self.assertEqual(
            payload.get("report_write_error"),
            f"WRITE_ERROR:{errno.EACCES}:{ro_report}",
        )

        # Case 2: Actual 0o555 read-only directory when running as non-root
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            real_ro_dir = self.tmpdir / "real_ro_audit_dir"
            real_ro_dir.mkdir()
            os.chmod(real_ro_dir, 0o555)
            try:
                real_ro_report = real_ro_dir / "latest_audit.json"
                buf_ro = io.StringIO()
                with mock.patch.dict(os.environ, self.env_on, clear=False):
                    with contextlib.redirect_stdout(buf_ro):
                        rc_ro = audit_probe.main(
                            [
                                "--config-gz",
                                str(cfg_gz),
                                "--modules",
                                str(modules),
                                "--version",
                                str(version),
                                "--pstore-dir",
                                str(pstore),
                                "--report-path",
                                str(real_ro_report),
                                "--compact",
                            ]
                        )
            finally:
                os.chmod(real_ro_dir, 0o700)
            self.assertEqual(rc_ro, 0, buf_ro.getvalue())
            payload_ro = json.loads(buf_ro.getvalue())
            self.assertEqual(payload_ro["status"], "PASS")
            self.assertEqual(
                payload_ro.get("report_write_error"),
                f"WRITE_ERROR:{errno.EACCES}:{real_ro_report}",
            )

        # Case 3: Regular file blocking report parent directory creation
        blocking_file = self.tmpdir / "blocking_parent_file"
        blocking_file.write_text("not a dir\n", encoding="utf-8")
        blocked_report = blocking_file / "latest_audit.json"
        buf_blocked = io.StringIO()
        with mock.patch.dict(os.environ, self.env_on, clear=False):
            with contextlib.redirect_stdout(buf_blocked):
                rc_blocked = audit_probe.main(
                    [
                        "--config-gz",
                        str(cfg_gz),
                        "--modules",
                        str(modules),
                        "--version",
                        str(version),
                        "--pstore-dir",
                        str(pstore),
                        "--report-path",
                        str(blocked_report),
                        "--compact",
                    ]
                )
        self.assertEqual(rc_blocked, 0, buf_blocked.getvalue())
        payload_blocked = json.loads(buf_blocked.getvalue())
        self.assertEqual(payload_blocked["status"], "PASS")
        self.assertTrue(
            str(payload_blocked.get("report_write_error", "")).startswith("WRITE_ERROR:"),
            payload_blocked,
        )
        self.assertTrue(
            str(payload_blocked.get("report_write_error", "")).endswith(f":{blocked_report}"),
            payload_blocked,
        )

    def test_atomic_write_json_closes_fd_and_unlinks_tmp_on_fdopen_failure(self) -> None:
        out_dir = self.tmpdir / "fdopen_fail_audit"
        out_dir.mkdir()
        target = out_dir / "latest_audit.json"
        created_tmp: list[str] = []
        closed_fds: list[int] = []
        real_mkstemp = tempfile.mkstemp
        real_close = os.close

        def spy_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
            fd, path = real_mkstemp(*args, **kwargs)
            created_tmp.append(path)
            return fd, path

        def spy_close(fd: int) -> None:
            closed_fds.append(fd)
            real_close(fd)

        with (
            mock.patch.object(audit_probe.tempfile, "mkstemp", side_effect=spy_mkstemp),
            mock.patch.object(
                audit_probe.os,
                "fdopen",
                side_effect=OSError(errno.EMFILE, "Too many open files"),
            ),
            mock.patch.object(audit_probe.os, "close", side_effect=spy_close),
        ):
            err = audit_probe._atomic_write_json(target, {"ok": True})

        self.assertEqual(err, f"WRITE_ERROR:{errno.EMFILE}:{target}")
        self.assertEqual(len(created_tmp), 1)
        self.assertEqual(len(closed_fds), 1)
        self.assertFalse(Path(created_tmp[0]).exists())

    def test_run_audit_rejects_invalid_max_history_bytes_before_lock_and_report(self) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()
        lock_file = self.tmpdir / "invalid_budget.lock"
        report_file = self.tmpdir / "invalid_budget_report.json"
        history_file = self.tmpdir / "invalid_budget_history.jsonl"

        for bad_budget in (100, 0, -1, 511, True, False, 512.5):
            with self.subTest(max_history_bytes=bad_budget):
                with self.assertRaises(ValueError):
                    audit_probe.run_audit(
                        env=self.env_on,
                        config_gz_path=cfg_gz,
                        modules_path=modules,
                        version_path=version,
                        pstore_dir=pstore,
                        lock_path=lock_file,
                        report_path=report_file,
                        history_path=history_file,
                        max_history_bytes=bad_budget,  # type: ignore[arg-type]
                    )
                self.assertFalse(lock_file.exists())
                self.assertFalse(report_file.exists())
                self.assertFalse(history_file.exists())

    def test_symlink_history_path_returns_standby_unsafe_symlink_without_writes(self) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()
        target = self.tmpdir / "real_audit_history.jsonl"
        target.write_text("", encoding="utf-8")
        sym_history = self.tmpdir / "symlink_audit_history.jsonl"
        os.symlink(target, sym_history)
        dangling_sym = self.tmpdir / "dangling_audit_history.jsonl"
        os.symlink(self.tmpdir / "does_not_exist.jsonl", dangling_sym)

        for candidate in (sym_history, dangling_sym):
            report_file = self.tmpdir / f"report_{candidate.stem}.json"
            with self.subTest(history_path=candidate):
                report = audit_probe.run_audit(
                    env=self.env_on,
                    config_gz_path=cfg_gz,
                    modules_path=modules,
                    version_path=version,
                    pstore_dir=pstore,
                    report_path=report_file,
                    history_path=candidate,
                )
                self.assertEqual(report["status"], kernel_tier1.STATE_STANDBY)
                self.assertEqual(report["reason"], kernel_tier1.REASON_UNSAFE_SYMLINK)
                self.assertEqual(report.get("unsafe_path"), str(candidate))
                self.assertEqual(report["failures"], [f"UNSAFE_SYMLINK:{candidate}"])
                self.assertFalse(report_file.exists())

                buf = io.StringIO()
                with mock.patch.dict(os.environ, self.env_on, clear=False):
                    with contextlib.redirect_stdout(buf):
                        rc = audit_probe.main(
                            [
                                "--config-gz",
                                str(cfg_gz),
                                "--modules",
                                str(modules),
                                "--version",
                                str(version),
                                "--pstore-dir",
                                str(pstore),
                                "--report-path",
                                str(report_file),
                                "--history-path",
                                str(candidate),
                                "--compact",
                            ]
                        )
                self.assertEqual(rc, 0, buf.getvalue())
                cli_payload = json.loads(buf.getvalue())
                self.assertEqual(cli_payload["status"], kernel_tier1.STATE_STANDBY)
                self.assertEqual(cli_payload["reason"], kernel_tier1.REASON_UNSAFE_SYMLINK)
                self.assertFalse(report_file.exists())

    def test_history_write_error_on_dir_unwritable_and_rotation_symlink_emits_stdout_json(
        self,
    ) -> None:
        cfg_gz, modules, version, pstore = self._create_passing_proc_tree()

        # Baseline passing run omits history_write_error
        ok_history = self.tmpdir / "ok_audit_history.jsonl"
        ok_report = audit_probe.run_audit(
            env=self.env_on,
            config_gz_path=cfg_gz,
            modules_path=modules,
            version_path=version,
            pstore_dir=pstore,
            history_path=ok_history,
        )
        self.assertEqual(ok_report["status"], kernel_tier1.STATE_PASS)
        self.assertNotIn("history_write_error", ok_report)
        self.assertTrue(ok_history.is_file())

        # Case 1: Directory history_path via Python and CLI
        dir_history = self.tmpdir / "dir_audit_history"
        dir_history.mkdir()
        dir_report = audit_probe.run_audit(
            env=self.env_on,
            config_gz_path=cfg_gz,
            modules_path=modules,
            version_path=version,
            pstore_dir=pstore,
            history_path=dir_history,
        )
        self.assertEqual(dir_report["status"], kernel_tier1.STATE_PASS)
        self.assertEqual(
            dir_report.get("history_write_error"),
            f"{runtime.EVENT_LOG_NON_REGULAR}:{dir_history}",
        )

        buf_dir = io.StringIO()
        with mock.patch.dict(os.environ, self.env_on, clear=False):
            with contextlib.redirect_stdout(buf_dir):
                rc_dir = audit_probe.main(
                    [
                        "--config-gz",
                        str(cfg_gz),
                        "--modules",
                        str(modules),
                        "--version",
                        str(version),
                        "--pstore-dir",
                        str(pstore),
                        "--history-path",
                        str(dir_history),
                        "--compact",
                    ]
                )
        self.assertEqual(rc_dir, 0, buf_dir.getvalue())
        payload_dir = json.loads(buf_dir.getvalue())
        self.assertEqual(payload_dir["status"], kernel_tier1.STATE_PASS)
        self.assertEqual(
            payload_dir.get("history_write_error"),
            f"{runtime.EVENT_LOG_NON_REGULAR}:{dir_history}",
        )

        # Case 2: Regular file blocking history parent directory creation
        blocking_file = self.tmpdir / "blocking_audit_history_parent"
        blocking_file.write_text("not a dir\n", encoding="utf-8")
        blocked_history = blocking_file / "audit_history.jsonl"
        buf_blocked = io.StringIO()
        with mock.patch.dict(os.environ, self.env_on, clear=False):
            with contextlib.redirect_stdout(buf_blocked):
                rc_blocked = audit_probe.main(
                    [
                        "--config-gz",
                        str(cfg_gz),
                        "--modules",
                        str(modules),
                        "--version",
                        str(version),
                        "--pstore-dir",
                        str(pstore),
                        "--history-path",
                        str(blocked_history),
                        "--compact",
                    ]
                )
        self.assertEqual(rc_blocked, 0, buf_blocked.getvalue())
        payload_blocked = json.loads(buf_blocked.getvalue())
        self.assertEqual(payload_blocked["status"], kernel_tier1.STATE_PASS)
        self.assertTrue(
            str(payload_blocked.get("history_write_error", "")).startswith(
                runtime.EVENT_LOG_IO_ERROR_PREFIX
            ),
            payload_blocked,
        )
        self.assertTrue(
            str(payload_blocked.get("history_write_error", "")).endswith(f":{blocked_history}"),
            payload_blocked,
        )

        # Case 3: Read-only 0o555 parent directory when running as non-root
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            ro_dir = self.tmpdir / "ro_audit_history_dir"
            ro_dir.mkdir()
            os.chmod(ro_dir, 0o555)
            try:
                ro_history = ro_dir / "audit_history.jsonl"
                buf_ro = io.StringIO()
                with mock.patch.dict(os.environ, self.env_on, clear=False):
                    with contextlib.redirect_stdout(buf_ro):
                        rc_ro = audit_probe.main(
                            [
                                "--config-gz",
                                str(cfg_gz),
                                "--modules",
                                str(modules),
                                "--version",
                                str(version),
                                "--pstore-dir",
                                str(pstore),
                                "--history-path",
                                str(ro_history),
                                "--compact",
                            ]
                        )
            finally:
                os.chmod(ro_dir, 0o700)
            self.assertEqual(rc_ro, 0, buf_ro.getvalue())
            payload_ro = json.loads(buf_ro.getvalue())
            self.assertEqual(payload_ro["status"], kernel_tier1.STATE_PASS)
            self.assertEqual(
                payload_ro.get("history_write_error"),
                f"{runtime.EVENT_LOG_IO_ERROR_PREFIX}{errno.EACCES}:{ro_history}",
            )

        # Case 4: Symlinked rotation backup (.1) caught cleanly by try_append
        rot_history = self.tmpdir / "rot_audit_history.jsonl"
        rot_history.write_text('{"pad":"' + ("x" * 400) + '"}\n', encoding="utf-8")
        backup_target = self.tmpdir / "rot_audit_target.jsonl"
        backup_target.write_text("do-not-overwrite\n", encoding="utf-8")
        os.symlink(backup_target, Path(f"{rot_history}.1"))
        rot_report = audit_probe.run_audit(
            env=self.env_on,
            config_gz_path=cfg_gz,
            modules_path=modules,
            version_path=version,
            pstore_dir=pstore,
            history_path=rot_history,
            max_history_bytes=1024,
        )
        self.assertEqual(rot_report["status"], kernel_tier1.STATE_PASS)
        self.assertEqual(
            rot_report.get("history_write_error"),
            f"{runtime.EVENT_LOG_UNSAFE_SYMLINK}:{rot_history}",
        )
        self.assertEqual(backup_target.read_text(encoding="utf-8"), "do-not-overwrite\n")



class TestPrimaMonitorProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="kt1_prima_mon_test_"))
        self.runtime_root = self.tmpdir / "lab_runtime"
        self.con_mode = self.tmpdir / "con_mode"
        self.con_mode.write_text("0\n", encoding="utf-8")
        self.usb_state = self.tmpdir / "usb_state"
        self.usb_state.write_text("CONFIGURED\n", encoding="utf-8")
        self.usb_functions = self.tmpdir / "usb_functions"
        self.usb_functions.write_text("adb\n", encoding="utf-8")
        self.env_on = {
            kernel_tier1.ENV_OPT_IN: "1",
            runtime.ENV_RUNTIME_ROOT: str(self.runtime_root),
        }

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_opt_in_disabled_returns_standby_without_touching_sysfs(self) -> None:
        report = prima_monitor_probe.run_probe(
            env={},
            execute=True,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
        )
        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], kernel_tier1.REASON_OPT_IN_DISABLED)
        self.assertIsNone(report["con_mode_during"])
        self.assertIsNone(report["radiotap_frames_observed"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

    def test_dry_run_default_returns_standby_and_does_not_mutate_con_mode(self) -> None:
        report = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=False,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
        )
        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], kernel_tier1.REASON_DRY_RUN)
        self.assertEqual(report["con_mode_before"], 0)
        self.assertIsNone(report["con_mode_during"])
        self.assertEqual(report["con_mode_after"], 0)
        self.assertTrue(report["preflight"]["con_mode_exists"])
        self.assertTrue(report["preflight"]["transport"]["safe"])
        self.assertTrue(report["preflight"]["capture_tools"]["tcpdump_available"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

    def test_missing_con_mode_sysfs_node_returns_standby(self) -> None:
        report = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            con_mode_path=self.tmpdir / "missing_con_mode",
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
        )
        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], kernel_tier1.REASON_CON_MODE_MISSING)
        self.assertFalse(report["preflight"]["con_mode_exists"])
        self.assertIsNone(report["con_mode_before"])

    def test_symlink_con_mode_returns_standby_unsafe_symlink(self) -> None:
        sym = self.tmpdir / "sym_con_mode"
        os.symlink(self.con_mode, sym)
        report = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            con_mode_path=sym,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
        )
        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], kernel_tier1.REASON_UNSAFE_SYMLINK)

    def test_wifi_ssh_transport_refusal_blocks_execute(self) -> None:
        ssh_env = dict(self.env_on)
        ssh_env["SSH_CONNECTION"] = "192.168.1.10 51234 192.168.1.50 22"
        report = prima_monitor_probe.run_probe(
            env=ssh_env,
            execute=True,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
        )
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], kernel_tier1.REASON_WIFI_TRANSPORT_REFUSED)
        self.assertTrue(report["preflight"]["transport"]["ssh_detected"])
        self.assertFalse(report["preflight"]["transport"]["safe"])
        self.assertIsNone(report["con_mode_during"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

    def test_unverified_usb_adb_refusal_blocks_execute(self) -> None:
        def fake_runner(cmd: list[str], timeout_s: float) -> prima_monitor_probe.CommandResult:
            if cmd[:2] == ["adb", "devices"]:
                # Wireless TCP ADB only -> must NOT count as USB ADB
                return prima_monitor_probe.CommandResult(
                    returncode=0,
                    stdout="List of devices attached\n192.168.1.50:5555 device product:tbx704\n",
                )
            return prima_monitor_probe.CommandResult(returncode=1, stderr="unavailable")

        report = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            con_mode_path=self.con_mode,
            usb_state_path=self.tmpdir / "missing_usb_state",
            usb_functions_path=self.tmpdir / "missing_usb_functions",
            command_runner=fake_runner,
        )
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], kernel_tier1.REASON_USB_ADB_UNVERIFIED)
        self.assertFalse(report["preflight"]["transport"]["usb_adb_verified"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

    @staticmethod
    def _patch_sta_type_transition(type_file: Path):
        """Patch write_con_mode so writing STA_CON_MODE transitions type_file to ARPHRD_ETHER (1)."""
        orig_write_con_mode = prima_monitor_probe.write_con_mode

        def _wrapped(path: Path, mode: int) -> str | None:
            err = orig_write_con_mode(path, mode)
            if err is None and mode == prima_monitor_probe.STA_CON_MODE:
                type_file.write_text("1\n", encoding="utf-8")
            return err

        return mock.patch.object(prima_monitor_probe, "write_con_mode", side_effect=_wrapped)

    def test_execute_successful_simulated_capture_and_restoration(self) -> None:
        commands_seen: list[list[str]] = []
        observed_mode_in_capture: list[str] = []
        sys_net = self.tmpdir / "sys_net_sim_ok"
        (sys_net / "wlan0").mkdir(parents=True)
        type_file = sys_net / "wlan0" / "type"
        type_file.write_text("803\n", encoding="utf-8")

        def fake_runner(cmd: list[str], timeout_s: float) -> prima_monitor_probe.CommandResult:
            commands_seen.append(list(cmd))
            if cmd[:3] == ["ip", "link", "set"]:
                return prima_monitor_probe.CommandResult(returncode=0)
            if cmd[0] == "/usr/sbin/tcpdump":
                observed_mode_in_capture.append(self.con_mode.read_text(encoding="utf-8").strip())
                return prima_monitor_probe.CommandResult(
                    returncode=0,
                    stdout="12:00:00.000001 Beacon (TestAP)\n12:00:00.000002 Probe Request\n",
                    stderr="7 packets captured\n7 packets received by filter\n",
                    timed_out=True,
                )
            return prima_monitor_probe.CommandResult(returncode=1)

        with self._patch_sta_type_transition(type_file):
            report = prima_monitor_probe.run_probe(
                env=self.env_on,
                execute=True,
                duration_s=120.0,  # should be capped at 30.0
                con_mode_path=self.con_mode,
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                sys_net_root=sys_net,
                command_runner=fake_runner,
                which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
            )

        self.assertEqual(report["status"], "PASS", report)
        self.assertEqual(report["reason"], "OK")
        self.assertEqual(report["duration_s"], prima_monitor_probe.MAX_DURATION_S)
        self.assertEqual(report["con_mode_before"], 0)
        self.assertEqual(report["con_mode_during"], 4)
        self.assertEqual(report["con_mode_after"], 0)
        self.assertEqual(report["radiotap_frames_observed"], 7)
        self.assertTrue(report["wifi_recovered"])
        self.assertEqual(observed_mode_in_capture, ["4"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")
        self.assertGreaterEqual(
            commands_seen.count(["ip", "link", "set", "dev", "wlan0", "up"]),
            2,
        )

        latest = self.runtime_root / "kernel_tier1" / "latest_prima_monitor_probe.json"
        history = self.runtime_root / "kernel_tier1" / "prima_monitor_probe_history.jsonl"
        self.assertTrue(latest.is_file())
        self.assertTrue(history.is_file())

    def test_forced_con_mode_zero_restoration_on_capture_error(self) -> None:
        restore_calls: list[list[str]] = []

        def fake_runner(cmd: list[str], timeout_s: float) -> prima_monitor_probe.CommandResult:
            restore_calls.append(list(cmd))
            if cmd[:3] == ["ip", "link", "set"]:
                return prima_monitor_probe.CommandResult(returncode=0)
            return prima_monitor_probe.CommandResult(returncode=0)

        def exploding_capture(iface: str, duration_s: float, max_frames: int) -> tuple[int | None, str | None]:
            # Confirm con_mode is 4 when capture begins, then crash
            self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "4")
            raise RuntimeError("simulated capture crash")

        report = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            duration_s=2.0,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=fake_runner,
            capture_fn=exploding_capture,
        )

        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["con_mode_before"], 0)
        self.assertEqual(report["con_mode_during"], 4)
        self.assertEqual(report["con_mode_after"], 0)
        self.assertIsNone(report["radiotap_frames_observed"])
        self.assertTrue(report["wifi_recovered"])
        self.assertTrue(any("CAPTURE_EXCEPTION" in f for f in report["failures"]))
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")
        self.assertGreaterEqual(
            restore_calls.count(["ip", "link", "set", "dev", "wlan0", "up"]),
            2,
        )

    def test_missing_or_empty_usb_functions_fails_closed(self) -> None:
        def unavailable_runner(
            cmd: list[str], timeout_s: float
        ) -> prima_monitor_probe.CommandResult:
            return prima_monitor_probe.CommandResult(returncode=1, stderr="unavailable")

        # Case 1: usb_functions file is missing while usb_state is CONFIGURED
        report_missing = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.tmpdir / "missing_usb_functions",
            command_runner=unavailable_runner,
        )
        self.assertEqual(report_missing["status"], "FAIL")
        self.assertEqual(report_missing["reason"], kernel_tier1.REASON_USB_ADB_UNVERIFIED)
        self.assertFalse(report_missing["preflight"]["transport"]["usb_adb_verified"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

        # Case 2: usb_functions file is empty while usb_state is CONFIGURED
        empty_functions = self.tmpdir / "empty_usb_functions"
        empty_functions.write_text("\n", encoding="utf-8")
        report_empty = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=empty_functions,
            command_runner=unavailable_runner,
        )
        self.assertEqual(report_empty["status"], "FAIL")
        self.assertEqual(report_empty["reason"], kernel_tier1.REASON_USB_ADB_UNVERIFIED)
        self.assertFalse(report_empty["preflight"]["transport"]["usb_adb_verified"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

        # Case 3: usb_functions does not include adb (e.g. mtp only)
        mtp_functions = self.tmpdir / "mtp_usb_functions"
        mtp_functions.write_text("mtp\n", encoding="utf-8")
        report_mtp = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=mtp_functions,
            command_runner=unavailable_runner,
        )
        self.assertEqual(report_mtp["status"], "FAIL")
        self.assertEqual(report_mtp["reason"], kernel_tier1.REASON_USB_ADB_UNVERIFIED)
        self.assertFalse(report_mtp["preflight"]["transport"]["usb_adb_verified"])

    def test_wireless_tcp_adb_rejected_via_android_serial_and_tcp_port(self) -> None:
        # Case 1: ANDROID_SERIAL points to a TCP/IP wireless ADB endpoint
        tcp_env = dict(self.env_on)
        tcp_env["ANDROID_SERIAL"] = "192.168.1.50:5555"
        report_serial = prima_monitor_probe.run_probe(
            env=tcp_env,
            execute=True,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
        )
        self.assertEqual(report_serial["status"], "FAIL")
        self.assertEqual(report_serial["reason"], kernel_tier1.REASON_WIFI_TRANSPORT_REFUSED)
        self.assertFalse(report_serial["preflight"]["transport"]["safe"])
        self.assertTrue(report_serial["preflight"]["transport"].get("tcp_adb_detected"))
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

        # Case 2: getprop service.adb.tcp.port reports an active positive port
        def tcp_port_enabled_runner(
            cmd: list[str], timeout_s: float
        ) -> prima_monitor_probe.CommandResult:
            if cmd == ["getprop", "service.adb.tcp.port"]:
                return prima_monitor_probe.CommandResult(returncode=0, stdout="5555\n")
            return prima_monitor_probe.CommandResult(returncode=1)

        report_port = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=tcp_port_enabled_runner,
        )
        self.assertEqual(report_port["status"], "FAIL")
        self.assertEqual(report_port["reason"], kernel_tier1.REASON_WIFI_TRANSPORT_REFUSED)
        self.assertFalse(report_port["preflight"]["transport"]["safe"])
        self.assertTrue(report_port["preflight"]["transport"].get("tcp_adb_detected"))
        self.assertEqual(report_port["preflight"]["transport"].get("adb_tcp_port"), 5555)
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

        # Case 3: service.adb.tcp.port / service.adb.tls.port of -1 or 0 is treated as disabled (USB ADB passes)
        for disabled_val in ("-1\n", "0\n", ""):
            def tcp_port_disabled_runner(
                cmd: list[str], timeout_s: float, val: str = disabled_val
            ) -> prima_monitor_probe.CommandResult:
                if cmd in (
                    ["getprop", "service.adb.tcp.port"],
                    ["getprop", "service.adb.tls.port"],
                ):
                    return prima_monitor_probe.CommandResult(returncode=0, stdout=val)
                return prima_monitor_probe.CommandResult(returncode=1)

            transport = prima_monitor_probe.check_transport_safety(
                env=self.env_on,
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                command_runner=tcp_port_disabled_runner,
            )
            self.assertTrue(transport["safe"], f"Expected safe=True for port={disabled_val!r}")
            self.assertTrue(transport["usb_adb_verified"])

        # Case 4: Android 11 TLS getprop service.adb.tls.port reports an active positive port
        def tls_port_enabled_runner(
            cmd: list[str], timeout_s: float
        ) -> prima_monitor_probe.CommandResult:
            if list(cmd) == ["getprop", "service.adb.tls.port"]:
                return prima_monitor_probe.CommandResult(returncode=0, stdout="39421\n")
            return prima_monitor_probe.CommandResult(returncode=1)

        report_tls_port = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=tls_port_enabled_runner,
        )
        self.assertEqual(report_tls_port["status"], "FAIL")
        self.assertEqual(report_tls_port["reason"], kernel_tier1.REASON_WIFI_TRANSPORT_REFUSED)
        self.assertFalse(report_tls_port["preflight"]["transport"]["safe"])
        self.assertTrue(report_tls_port["preflight"]["transport"].get("tcp_adb_detected"))
        self.assertEqual(
            report_tls_port["preflight"]["transport"].get("tcp_adb_source"),
            "service.adb.tls.port",
        )
        self.assertEqual(report_tls_port["preflight"]["transport"].get("adb_tcp_port"), 39421)
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

    def test_af_packet_rejects_non_radiotap_and_missing_interface_type(self) -> None:
        sys_net = self.tmpdir / "sys_net"
        wlan0_dir = sys_net / "wlan0"
        wlan0_dir.mkdir(parents=True)

        # Missing type file
        frames, err = prima_monitor_probe._capture_with_af_packet(
            "wlan0", 0.2, 4, sys_net_root=sys_net
        )
        self.assertIsNone(frames)
        self.assertIsNotNone(err)
        self.assertIn("AF_PACKET_IFACE_TYPE_ERROR:MISSING_FILE:", err)

        # Symlinked type file is rejected fail-closed
        target_type = self.tmpdir / "fake_type"
        target_type.write_text("803\n", encoding="utf-8")
        type_file = wlan0_dir / "type"
        os.symlink(target_type, type_file)
        frames, err = prima_monitor_probe._capture_with_af_packet(
            "wlan0", 0.2, 4, sys_net_root=sys_net
        )
        self.assertIsNone(frames)
        self.assertIsNotNone(err)
        self.assertIn("AF_PACKET_IFACE_TYPE_ERROR:UNSAFE_SYMLINK:", err)
        type_file.unlink()

        # Non-radiotap ARPHRD_ETHER (1)
        type_file.write_text("1\n", encoding="utf-8")
        frames, err = prima_monitor_probe._capture_with_af_packet(
            "wlan0", 0.2, 4, sys_net_root=sys_net
        )
        self.assertIsNone(frames)
        self.assertEqual(err, "AF_PACKET_NOT_RADIOTAP:type=1:expected=803")

        # End-to-end run_probe over AF_PACKET fallback fails and restores con_mode=0
        def ok_ip_runner(
            cmd: list[str], timeout_s: float
        ) -> prima_monitor_probe.CommandResult:
            if cmd[:3] == ["ip", "link", "set"]:
                return prima_monitor_probe.CommandResult(returncode=0)
            return prima_monitor_probe.CommandResult(returncode=1)

        report = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            duration_s=0.2,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            sys_net_root=sys_net,
            command_runner=ok_ip_runner,
            which_fn=lambda _name: None,
        )
        self.assertEqual(report["status"], "FAIL")
        self.assertTrue(
            any("AF_PACKET_NOT_RADIOTAP" in f for f in report["failures"]),
            report["failures"],
        )
        self.assertEqual(report["con_mode_during"], 4)
        self.assertEqual(report["con_mode_after"], 0)
        self.assertTrue(report["wifi_recovered"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

    def test_is_plausible_radiotap_frame_rejects_ethernet_and_malformed_headers(self) -> None:
        # Ethernet frame with dst MAC 00:11:18:00:aa:bb (it_pad=0x11 != 0)
        eth_frame = bytes.fromhex("00111800aabb" + "ccddeeff0011" + "0800") + b"\x00" * 46
        self.assertFalse(prima_monitor_probe._is_plausible_radiotap_frame(eth_frame))

        # Valid it_version=0, it_pad=0, it_len=8, but extended it_present bit 31 overflows it_len
        overflow_present = bytes([0, 0, 8, 0, 0x00, 0x00, 0x00, 0x80]) + b"\x00" * 24
        self.assertFalse(prima_monitor_probe._is_plausible_radiotap_frame(overflow_present))

        # Valid 8-byte radiotap header, but payload < 10 bytes (9 bytes)
        short_payload = bytes([0, 0, 8, 0, 0x00, 0x00, 0x00, 0x00]) + b"\xd4" * 9
        self.assertFalse(prima_monitor_probe._is_plausible_radiotap_frame(short_payload))

        # Valid minimal 8-byte radiotap header + 10-byte 802.11 ACK payload
        valid_minimal = bytes([0, 0, 8, 0, 0x00, 0x00, 0x00, 0x00]) + b"\xd4" * 10
        self.assertTrue(prima_monitor_probe._is_plausible_radiotap_frame(valid_minimal))

        # Valid extended it_present chain (2 presence words inside it_len=12) + 10-byte payload
        valid_extended = (
            bytes([0, 0, 12, 0, 0x2E, 0x00, 0x00, 0x80, 0x01, 0x00, 0x00, 0x00])
            + b"\x80" * 10
        )
        self.assertTrue(prima_monitor_probe._is_plausible_radiotap_frame(valid_extended))

    def test_zero_frames_returns_fail_with_con_mode_restoration_and_exit_code_1(self) -> None:
        def ok_ip_runner(
            cmd: list[str], timeout_s: float
        ) -> prima_monitor_probe.CommandResult:
            if cmd[:3] == ["ip", "link", "set"]:
                return prima_monitor_probe.CommandResult(returncode=0)
            return prima_monitor_probe.CommandResult(returncode=1)

        report = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            duration_s=0.2,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=ok_ip_runner,
            capture_fn=lambda _iface, _dur, _max: (0, None),
        )
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "NO_RADIOTAP_FRAMES_OBSERVED")
        self.assertIn("NO_RADIOTAP_FRAMES_OBSERVED", report["failures"])
        self.assertEqual(report["radiotap_frames_observed"], 0)
        self.assertEqual(report["con_mode_before"], 0)
        self.assertEqual(report["con_mode_during"], 4)
        self.assertEqual(report["con_mode_after"], 0)
        self.assertTrue(report["wifi_recovered"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

        # Verify main() exits with code 1 when probe returns FAIL
        with (
            mock.patch.object(prima_monitor_probe, "run_probe", return_value=report),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = prima_monitor_probe.main(["--execute", "--compact"])
        self.assertEqual(rc, 1)

    def test_strict_usb_functions_and_wireless_tcp_adb_refusal(self) -> None:
        fail_runner = lambda cmd, timeout_s=5.0: prima_monitor_probe.CommandResult(returncode=1)

        # Missing, empty, and non-adb usb_functions must all fail closed
        for label, content in (
            ("missing", None),
            ("empty", "\n"),
            ("non_adb", "mtp,mass_storage\n"),
        ):
            with self.subTest(case=label):
                func_path = self.tmpdir / f"usb_functions_{label}"
                if content is not None:
                    func_path.write_text(content, encoding="utf-8")
                report = prima_monitor_probe.run_probe(
                    env=self.env_on,
                    execute=True,
                    con_mode_path=self.con_mode,
                    usb_state_path=self.usb_state,
                    usb_functions_path=func_path,
                    command_runner=fail_runner,
                )
                self.assertEqual(report["status"], "FAIL")
                self.assertEqual(report["reason"], kernel_tier1.REASON_USB_ADB_UNVERIFIED)
                self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

        # ANDROID_SERIAL TCP endpoint must refuse execute
        tcp_env = dict(self.env_on)
        tcp_env["ANDROID_SERIAL"] = "192.168.1.50:5555"
        report_serial = prima_monitor_probe.run_probe(
            env=tcp_env,
            execute=True,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=fail_runner,
        )
        self.assertEqual(report_serial["status"], "FAIL")
        self.assertEqual(report_serial["reason"], kernel_tier1.REASON_WIFI_TRANSPORT_REFUSED)
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

        # getprop service.adb.tcp.port > 0 must refuse execute
        def tcp_prop_runner(cmd: list[str], timeout_s: float) -> prima_monitor_probe.CommandResult:
            if list(cmd) == ["getprop", "service.adb.tcp.port"]:
                return prima_monitor_probe.CommandResult(returncode=0, stdout="5555\n")
            return prima_monitor_probe.CommandResult(returncode=1)

        report_prop = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=tcp_prop_runner,
        )
        self.assertEqual(report_prop["status"], "FAIL")
        self.assertEqual(report_prop["reason"], kernel_tier1.REASON_WIFI_TRANSPORT_REFUSED)
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

    def test_usb_sysfs_fails_closed_despite_getprop_and_rejects_persist_tcp_port(self) -> None:
        def getprop_mtp_adb_runner(cmd: list[str], timeout_s: float) -> prima_monitor_probe.CommandResult:
            cmd_list = list(cmd)
            if cmd_list == ["getprop", "sys.usb.state"]:
                return prima_monitor_probe.CommandResult(returncode=0, stdout="mtp,adb\n")
            if cmd_list[:3] == ["ip", "link", "set"]:
                return prima_monitor_probe.CommandResult(returncode=0)
            return prima_monitor_probe.CommandResult(returncode=1)

        # DISCONNECTED USB state with getprop sys.usb.state=mtp,adb must fail closed
        disc_state = self.tmpdir / "usb_state_disconnected"
        disc_state.write_text("DISCONNECTED\n", encoding="utf-8")
        report_disc = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            con_mode_path=self.con_mode,
            usb_state_path=disc_state,
            usb_functions_path=self.usb_functions,
            command_runner=getprop_mtp_adb_runner,
        )
        self.assertEqual(report_disc["status"], "FAIL")
        self.assertEqual(report_disc["reason"], kernel_tier1.REASON_USB_ADB_UNVERIFIED)
        self.assertEqual(report_disc["preflight"]["transport"]["usb_state"], "DISCONNECTED")
        self.assertEqual(report_disc["preflight"]["transport"]["usb_functions"], ["adb"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

        # CONFIGURED USB state with mtp-only functions and getprop sys.usb.state=mtp,adb must fail closed
        mtp_funcs = self.tmpdir / "usb_functions_mtp_only"
        mtp_funcs.write_text("mtp\n", encoding="utf-8")
        report_mtp = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=mtp_funcs,
            command_runner=getprop_mtp_adb_runner,
        )
        self.assertEqual(report_mtp["status"], "FAIL")
        self.assertEqual(report_mtp["reason"], kernel_tier1.REASON_USB_ADB_UNVERIFIED)
        self.assertEqual(report_mtp["preflight"]["transport"]["usb_state"], "CONFIGURED")
        self.assertEqual(report_mtp["preflight"]["transport"]["usb_functions"], ["mtp"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

        # getprop persist.adb.tcp.port=5555 must refuse execute
        def persist_tcp_runner(cmd: list[str], timeout_s: float) -> prima_monitor_probe.CommandResult:
            if list(cmd) == ["getprop", "persist.adb.tcp.port"]:
                return prima_monitor_probe.CommandResult(returncode=0, stdout="5555\n")
            return prima_monitor_probe.CommandResult(returncode=1)

        report_persist = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=persist_tcp_runner,
        )
        self.assertEqual(report_persist["status"], "FAIL")
        self.assertEqual(report_persist["reason"], kernel_tier1.REASON_WIFI_TRANSPORT_REFUSED)
        self.assertEqual(report_persist["preflight"]["transport"]["tcp_adb_source"], "persist.adb.tcp.port")
        self.assertEqual(report_persist["preflight"]["transport"]["adb_tcp_port"], 5555)
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

        # getprop persist.adb.tls_server.enable=1 must refuse execute
        def persist_tls_runner(cmd: list[str], timeout_s: float) -> prima_monitor_probe.CommandResult:
            if list(cmd) == ["getprop", "persist.adb.tls_server.enable"]:
                return prima_monitor_probe.CommandResult(returncode=0, stdout="1\n")
            return prima_monitor_probe.CommandResult(returncode=1)

        report_persist_tls = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=persist_tls_runner,
        )
        self.assertEqual(report_persist_tls["status"], "FAIL")
        self.assertEqual(report_persist_tls["reason"], kernel_tier1.REASON_WIFI_TRANSPORT_REFUSED)
        self.assertEqual(
            report_persist_tls["preflight"]["transport"]["tcp_adb_source"],
            "persist.adb.tls_server.enable",
        )
        self.assertTrue(report_persist_tls["preflight"]["transport"]["adb_tls_enabled"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

    def test_second_sigterm_during_cleanup_still_restores_con_mode_and_handlers(self) -> None:
        orig_sigint = signal.getsignal(signal.SIGINT)
        orig_sigterm = signal.getsignal(signal.SIGTERM)
        ip_up_calls = 0

        def runner_with_cleanup_sigterm(
            cmd: list[str], timeout_s: float
        ) -> prima_monitor_probe.CommandResult:
            nonlocal ip_up_calls
            if list(cmd)[:3] == ["ip", "link", "set"]:
                ip_up_calls += 1
                if ip_up_calls == 2:
                    # Simulate a second SIGTERM arriving during finally restoration
                    os.kill(os.getpid(), signal.SIGTERM)
                return prima_monitor_probe.CommandResult(returncode=0)
            return prima_monitor_probe.CommandResult(returncode=1)

        def interrupt_during_capture(iface: str, dur: float, max_f: int) -> tuple[int, None]:
            os.kill(os.getpid(), signal.SIGTERM)
            return 1, None

        report = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            duration_s=0.5,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=runner_with_cleanup_sigterm,
            capture_fn=interrupt_during_capture,
        )

        self.assertEqual(report["status"], "FAIL")
        self.assertIn(f"SIGNAL_INTERRUPTED:{int(signal.SIGTERM)}", report["failures"])
        self.assertEqual(report["con_mode_before"], 0)
        self.assertEqual(report["con_mode_during"], 4)
        self.assertEqual(report["con_mode_after"], 0)
        self.assertTrue(report["wifi_recovered"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")
        self.assertEqual(ip_up_calls, 2)
        self.assertEqual(signal.getsignal(signal.SIGINT), orig_sigint)
        self.assertEqual(signal.getsignal(signal.SIGTERM), orig_sigterm)

    def test_radiotap_validation_and_zero_frame_fail_verdict(self) -> None:
        # Ethernet frame (non-zero pad / too short) must be rejected
        eth_frame = bytes.fromhex("00111800aabbccddeeff00112233445566778899")
        self.assertFalse(prima_monitor_probe._is_plausible_radiotap_frame(eth_frame))

        # Valid 8-byte radiotap header + 10-byte 802.11 ACK payload passes
        valid_rt = struct.pack("<BBHI", 0, 0, 8, 0) + b"\xd4\x00\x00\x00" + b"\xaa" * 6
        self.assertTrue(prima_monitor_probe._is_plausible_radiotap_frame(valid_rt))

        # Non-radiotap sysfs interface type fails closed in _capture_with_af_packet
        sys_net = self.tmpdir / "sys_class_net"
        (sys_net / "wlan0").mkdir(parents=True)
        (sys_net / "wlan0" / "type").write_text("1\n", encoding="utf-8")
        frames, cap_err = prima_monitor_probe._capture_with_af_packet(
            "wlan0", 0.1, 4, sys_net_root=sys_net
        )
        self.assertIsNone(frames)
        self.assertIn("AF_PACKET_NOT_RADIOTAP", cap_err or "")

        # Zero observed frames returns FAIL and still restores con_mode=0
        def ok_ip_runner(cmd: list[str], timeout_s: float) -> prima_monitor_probe.CommandResult:
            if list(cmd)[:3] == ["ip", "link", "set"]:
                return prima_monitor_probe.CommandResult(returncode=0)
            return prima_monitor_probe.CommandResult(returncode=1)

        report = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            duration_s=0.5,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=ok_ip_runner,
            capture_fn=lambda iface, dur, max_f: (0, None),
        )
        self.assertEqual(report["status"], "FAIL")
        self.assertIn("NO_RADIOTAP_FRAMES_OBSERVED", report["failures"])
        self.assertTrue(report["wifi_recovered"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

    def test_shared_con_mode_lockfile_blocks_wifi_monitor_probe(self) -> None:
        shared_lock = prima_con_mode.default_con_mode_lockfile(env=self.env_on)
        self.assertEqual(
            prima_con_mode.DEFAULT_CON_MODE_LOCKFILE,
            wifi_monitor_probe.DEFAULT_LOCKFILE,
        )
        with runtime.LabInstanceLock(shared_lock):
            report = prima_monitor_probe.run_probe(
                env=self.env_on,
                execute=True,
                con_mode_path=self.con_mode,
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
            )
            self.assertEqual(report["status"], "STANDBY")
            self.assertEqual(report["reason"], runtime.STANDBY_LOCK_CONTENDED)
            self.assertEqual(report["lock"]["lock_path"], str(shared_lock))
            self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

    def test_af_packet_settle_waits_for_delayed_radiotap_transition(self) -> None:
        sys_net = self.tmpdir / "sys_net_delayed"
        iface_dir = sys_net / "wlan0"
        iface_dir.mkdir(parents=True)
        type_file = iface_dir / "type"
        type_file.write_text("1\n", encoding="utf-8")

        valid_rt = struct.pack("<BBHI", 0, 0, 8, 0) + b"\xd4\x00\x00\x00" + b"\xaa" * 6

        class FakeSocket:
            def __init__(self) -> None:
                self.closed = False

            def bind(self, addr: object) -> None:
                self.addr = addr

            def setblocking(self, flag: bool) -> None:
                self.blocking = flag

            def recvfrom(self, bufsize: int) -> tuple[bytes, tuple[str, int, int, int, bytes]]:
                return valid_rt, ("wlan0", 0x0003, 0, 803, b"")

            def close(self) -> None:
                self.closed = True

        fake_sock = FakeSocket()

        def flip_to_radiotap() -> None:
            time.sleep(0.04)
            type_file.write_text("803\n", encoding="utf-8")

        writer = threading.Thread(target=flip_to_radiotap, daemon=True)
        writer.start()
        try:
            with (
                mock.patch.object(prima_monitor_probe.socket, "socket", return_value=fake_sock),
                mock.patch.object(
                    prima_monitor_probe.select,
                    "select",
                    return_value=([fake_sock], [], []),
                ),
            ):
                frames, cap_err = prima_monitor_probe._capture_with_af_packet(
                    "wlan0",
                    0.5,
                    1,
                    sys_net_root=sys_net,
                    settle_timeout_s=1.0,
                    settle_poll_s=0.01,
                )
        finally:
            writer.join(timeout=1.0)

        self.assertIsNone(cap_err)
        self.assertEqual(frames, 1)
        self.assertTrue(fake_sock.closed)

    def test_af_packet_settle_retries_transient_missing_and_preserves_timeout_prefixes(self) -> None:
        sys_net = self.tmpdir / "sys_net_transient"
        type_path = sys_net / "wlan0" / "type"

        transient_seq = iter(
            [
                (None, f"MISSING_FILE:{type_path}"),
                (None, f"OPEN_ERROR:{errno.ENOENT}:{type_path}"),
                (None, f"OPEN_ERROR:{errno.ENODEV}:{type_path}"),
                (None, f"READ_ERROR:{errno.EAGAIN}:{type_path}"),
                ("not_an_int\n", None),
                ("1\n", None),
                ("803\n", None),
            ]
        )
        with mock.patch.object(
            prima_monitor_probe,
            "_read_text_no_symlink",
            side_effect=lambda _p: next(transient_seq),
        ):
            err = prima_monitor_probe._wait_for_radiotap_iface(
                type_path,
                settle_timeout_s=0.5,
                settle_poll_s=0.005,
            )
        self.assertIsNone(err)

        # Missing file timeout preserves AF_PACKET_IFACE_TYPE_ERROR prefix
        frames, cap_err = prima_monitor_probe._capture_with_af_packet(
            "wlan0",
            0.1,
            1,
            sys_net_root=sys_net,
            settle_timeout_s=0.02,
            settle_poll_s=0.005,
        )
        self.assertIsNone(frames)
        self.assertTrue((cap_err or "").startswith("AF_PACKET_IFACE_TYPE_ERROR:MISSING_FILE:"))

        # Invalid type text timeout preserves AF_PACKET_IFACE_TYPE_INVALID prefix
        (sys_net / "wlan0").mkdir(parents=True, exist_ok=True)
        type_path.write_text("bogus\n", encoding="utf-8")
        frames, cap_err = prima_monitor_probe._capture_with_af_packet(
            "wlan0",
            0.1,
            1,
            sys_net_root=sys_net,
            settle_timeout_s=0.02,
            settle_poll_s=0.005,
        )
        self.assertIsNone(frames)
        self.assertTrue((cap_err or "").startswith("AF_PACKET_IFACE_TYPE_INVALID:"))

    def test_af_packet_settle_rejects_symlink_and_eloop_immediately(self) -> None:
        sys_net = self.tmpdir / "sys_net_symlink"
        iface_dir = sys_net / "wlan0"
        iface_dir.mkdir(parents=True)
        real_target = self.tmpdir / "real_type"
        real_target.write_text("803\n", encoding="utf-8")
        symlink_type = iface_dir / "type"
        symlink_type.symlink_to(real_target)

        t0 = time.monotonic()
        frames, cap_err = prima_monitor_probe._capture_with_af_packet(
            "wlan0",
            0.1,
            1,
            sys_net_root=sys_net,
            settle_timeout_s=5.0,
            settle_poll_s=0.05,
        )
        elapsed = time.monotonic() - t0
        self.assertIsNone(frames)
        self.assertTrue((cap_err or "").startswith("AF_PACKET_IFACE_TYPE_ERROR:UNSAFE_SYMLINK:"))
        self.assertLess(elapsed, 0.5)

        # errno.ELOOP from OPEN_ERROR must also fail closed immediately without sleeping
        call_count = 0

        def eloop_reader(p: Path) -> tuple[str | None, str | None]:
            nonlocal call_count
            call_count += 1
            return None, f"OPEN_ERROR:{errno.ELOOP}:{p}"

        with mock.patch.object(prima_monitor_probe, "_read_text_no_symlink", side_effect=eloop_reader):
            err = prima_monitor_probe._wait_for_radiotap_iface(
                symlink_type,
                settle_timeout_s=5.0,
                settle_poll_s=0.05,
            )
        self.assertEqual(call_count, 1)
        self.assertIn(f"OPEN_ERROR:{errno.ELOOP}:", err or "")

    def test_af_packet_capture_retries_blocking_io_and_interrupted_errors(self) -> None:
        sys_net = self.tmpdir / "sys_net_retry"
        (sys_net / "wlan0").mkdir(parents=True)
        (sys_net / "wlan0" / "type").write_text("803\n", encoding="utf-8")

        valid_rt = struct.pack("<BBHI", 0, 0, 8, 0) + b"\xd4\x00\x00\x00" + b"\xaa" * 6

        class FlakySocket:
            def __init__(self, outcomes: list[object]) -> None:
                self._outcomes = list(outcomes)
                self.closed = False

            def bind(self, addr: object) -> None:
                self.addr = addr

            def setblocking(self, flag: bool) -> None:
                self.blocking = flag

            def recvfrom(self, bufsize: int) -> tuple[bytes, tuple[str, int, int, int, bytes]]:
                outcome = self._outcomes.pop(0)
                if isinstance(outcome, BaseException):
                    raise outcome
                assert isinstance(outcome, bytes)
                return outcome, ("wlan0", 0x0003, 0, 803, b"")

            def close(self) -> None:
                self.closed = True

        # Transient EINTR on select + EAGAIN/EINTR on recv recover and capture frame
        flaky_sock = FlakySocket(
            [
                BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"),
                InterruptedError(errno.EINTR, "Interrupted system call"),
                valid_rt,
            ]
        )
        select_outcomes: list[object] = [
            InterruptedError(errno.EINTR, "Interrupted system call"),
            ([flaky_sock], [], []),
            ([flaky_sock], [], []),
            ([flaky_sock], [], []),
        ]

        def fake_select(rlist: object, wlist: object, xlist: object, timeout: float) -> object:
            outcome = select_outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        with (
            mock.patch.object(prima_monitor_probe.socket, "socket", return_value=flaky_sock),
            mock.patch.object(prima_monitor_probe.select, "select", side_effect=fake_select),
        ):
            frames, cap_err = prima_monitor_probe._capture_with_af_packet(
                "wlan0",
                0.5,
                1,
                sys_net_root=sys_net,
                settle_timeout_s=0.1,
                settle_poll_s=0.01,
            )

        self.assertIsNone(cap_err)
        self.assertEqual(frames, 1)
        self.assertTrue(flaky_sock.closed)

        # Non-transient OSError still aborts with AF_PACKET_ERROR
        failing_sock = FlakySocket([OSError(errno.ENETDOWN, "Network is down")])
        with (
            mock.patch.object(prima_monitor_probe.socket, "socket", return_value=failing_sock),
            mock.patch.object(
                prima_monitor_probe.select,
                "select",
                return_value=([failing_sock], [], []),
            ),
        ):
            frames, cap_err = prima_monitor_probe._capture_with_af_packet(
                "wlan0",
                0.5,
                1,
                sys_net_root=sys_net,
                settle_timeout_s=0.1,
                settle_poll_s=0.01,
            )
        self.assertIsNone(frames)
        self.assertIn(f"AF_PACKET_ERROR:{errno.ENETDOWN}:", cap_err or "")
        self.assertTrue(failing_sock.closed)

        # _ProbeInterrupted (BaseException) propagates uncaught for signal cleanup
        signal_sock = FlakySocket([])
        with (
            mock.patch.object(prima_monitor_probe.socket, "socket", return_value=signal_sock),
            mock.patch.object(
                prima_monitor_probe.select,
                "select",
                side_effect=prima_monitor_probe._ProbeInterrupted(15),
            ),
        ):
            with self.assertRaises(prima_monitor_probe._ProbeInterrupted):
                prima_monitor_probe._capture_with_af_packet(
                    "wlan0",
                    0.5,
                    1,
                    sys_net_root=sys_net,
                    settle_timeout_s=0.1,
                    settle_poll_s=0.01,
                )
        self.assertTrue(signal_sock.closed)

    def test_af_packet_capture_filters_non_radiotap_sll_hatype_and_malformed_addrs(self) -> None:
        sys_net = self.tmpdir / "sys_net_sll_hatype"
        (sys_net / "wlan0").mkdir(parents=True)
        (sys_net / "wlan0" / "type").write_text("803\n", encoding="utf-8")

        # Ethernet II frames with 00:00:xx:00 dst MACs that pass _is_plausible_radiotap_frame
        # VRRP/IANA (00:00:5e:00:01:01 -> it_len=94, 114 bytes total -> 20 trailing bytes >= 10)
        vrrp_eth = (
            bytes.fromhex("00005e000101" + "001122334455" + "0800") + b"\x00" * 100
        )
        # Cisco (00:00:0c:00:01:02 -> it_len=12, 60 bytes total -> 48 trailing bytes >= 10)
        cisco_eth = (
            bytes.fromhex("00000c000102" + "001122334455" + "0800") + b"\x00" * 46
        )
        valid_rt = struct.pack("<BBHI", 0, 0, 8, 0) + b"\xd4\x00\x00\x00" + b"\xaa" * 6

        self.assertTrue(prima_monitor_probe._is_plausible_radiotap_frame(vrrp_eth))
        self.assertTrue(prima_monitor_probe._is_plausible_radiotap_frame(cisco_eth))
        self.assertTrue(prima_monitor_probe._is_plausible_radiotap_frame(valid_rt))

        class QueueSocket:
            def __init__(self, items: list[tuple[bytes, object]]) -> None:
                self._items = list(items)
                self.closed = False

            def bind(self, addr: object) -> None:
                self.addr = addr

            def setblocking(self, flag: bool) -> None:
                self.blocking = flag

            def recvfrom(self, bufsize: int) -> tuple[bytes, object]:
                return self._items.pop(0)

            def close(self) -> None:
                self.closed = True

        # 1. Only ARPHRD_ETHER (1) frames, empty payloads, and malformed addrs -> 0 observed
        bad_only_items: list[tuple[bytes, object]] = [
            (vrrp_eth, ("wlan0", 0x0003, 0, prima_monitor_probe.ARPHRD_ETHER, b"")),
            (cisco_eth, ("wlan0", 0x0003, 0, prima_monitor_probe.ARPHRD_ETHER, b"")),
            (b"", ("wlan0", 0x0003, 0, prima_monitor_probe.ARPHRD_IEEE80211_RADIOTAP, b"")),
            (valid_rt, None),
            (valid_rt, "wlan0"),
            (valid_rt, ("wlan0", 0x0003, 0)),
        ]
        bad_sock = QueueSocket(bad_only_items)

        def select_until_empty(
            rlist: object, wlist: object, xlist: object, timeout: float
        ) -> tuple[list[object], list[object], list[object]]:
            if bad_sock._items:
                return ([bad_sock], [], [])
            time.sleep(min(timeout, 0.01))
            return ([], [], [])

        with (
            mock.patch.object(prima_monitor_probe.socket, "socket", return_value=bad_sock),
            mock.patch.object(
                prima_monitor_probe.select, "select", side_effect=select_until_empty
            ),
        ):
            frames, cap_err = prima_monitor_probe._capture_with_af_packet(
                "wlan0",
                0.05,
                2,
                sys_net_root=sys_net,
                settle_timeout_s=0.1,
                settle_poll_s=0.01,
            )
        self.assertIsNone(cap_err)
        self.assertEqual(frames, 0)
        self.assertEqual(bad_sock._items, [])
        self.assertTrue(bad_sock.closed)

        # 2. Rejected Ethernet/malformed/empty frames do not abort capture before valid radiotap frame
        mixed_items: list[tuple[bytes, object]] = [
            (vrrp_eth, ("wlan0", 0x0003, 0, prima_monitor_probe.ARPHRD_ETHER, b"")),
            (cisco_eth, ("wlan0", 0x0003, 0, prima_monitor_probe.ARPHRD_ETHER, b"")),
            (b"", ("wlan0", 0x0003, 0, prima_monitor_probe.ARPHRD_IEEE80211_RADIOTAP, b"")),
            (valid_rt, ("wlan0", 0x0003, 0)),
            (valid_rt, ("wlan0", 0x0003, 0, prima_monitor_probe.ARPHRD_IEEE80211_RADIOTAP, b"")),
        ]
        mixed_sock = QueueSocket(mixed_items)
        with (
            mock.patch.object(prima_monitor_probe.socket, "socket", return_value=mixed_sock),
            mock.patch.object(
                prima_monitor_probe.select,
                "select",
                return_value=([mixed_sock], [], []),
            ),
        ):
            frames, cap_err = prima_monitor_probe._capture_with_af_packet(
                "wlan0",
                0.5,
                1,
                sys_net_root=sys_net,
                settle_timeout_s=0.1,
                settle_poll_s=0.01,
            )
        self.assertIsNone(cap_err)
        self.assertEqual(frames, 1)
        self.assertEqual(mixed_sock._items, [])
        self.assertTrue(mixed_sock.closed)

    def test_bring_interface_up_retry_and_immediate_failure_modes(self) -> None:
        # Invalid interface fails immediately without invoking runner or sleeping
        runner_calls = 0

        def counting_runner(cmd: list[str], timeout_s: float) -> prima_con_mode.CommandResult:
            nonlocal runner_calls
            runner_calls += 1
            return prima_con_mode.CommandResult(returncode=1, stderr="ENODEV")

        t0 = time.monotonic()
        ok, err = prima_con_mode.bring_interface_up(
            "bad iface",
            command_runner=counting_runner,
            retry_timeout_s=5.0,
            retry_poll_s=0.05,
        )
        self.assertFalse(ok)
        self.assertTrue((err or "").startswith("invalid_interface:"))
        self.assertEqual(runner_calls, 0)
        self.assertLess(time.monotonic() - t0, 0.5)

        # Default retry_timeout_s=0.0 remains single-shot
        ok, err = prima_con_mode.bring_interface_up(
            "wlan0",
            command_runner=counting_runner,
        )
        self.assertFalse(ok)
        self.assertEqual(err, "iface_up_failed:rc=1")
        self.assertEqual(runner_calls, 1)

        # Transient non-zero exit codes retry until success within retry_timeout_s
        attempts = 0

        def flaky_up_runner(cmd: list[str], timeout_s: float) -> prima_con_mode.CommandResult:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                return prima_con_mode.CommandResult(
                    returncode=1, stderr='Cannot find device "wlan0"'
                )
            return prima_con_mode.CommandResult(returncode=0)

        ok, err = prima_con_mode.bring_interface_up(
            "wlan0",
            command_runner=flaky_up_runner,
            retry_timeout_s=0.5,
            retry_poll_s=0.005,
        )
        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(attempts, 3)

        # Persistent failure returns iface_up_failed once retry_timeout_s expires
        fail_attempts = 0

        def always_fail_runner(cmd: list[str], timeout_s: float) -> prima_con_mode.CommandResult:
            nonlocal fail_attempts
            fail_attempts += 1
            return prima_con_mode.CommandResult(returncode=2, stderr="ENODEV")

        ok, err = prima_con_mode.bring_interface_up(
            "wlan0",
            command_runner=always_fail_runner,
            retry_timeout_s=0.03,
            retry_poll_s=0.005,
        )
        self.assertFalse(ok)
        self.assertEqual(err, "iface_up_failed:rc=2")
        self.assertGreaterEqual(fail_attempts, 2)

        # Command timeout fails immediately without retrying
        timeout_attempts = 0

        def timeout_runner(cmd: list[str], timeout_s: float) -> prima_con_mode.CommandResult:
            nonlocal timeout_attempts
            timeout_attempts += 1
            return prima_con_mode.CommandResult(returncode=124, timed_out=True)

        ok, err = prima_con_mode.bring_interface_up(
            "wlan0",
            command_runner=timeout_runner,
            retry_timeout_s=0.5,
            retry_poll_s=0.005,
        )
        self.assertFalse(ok)
        self.assertEqual(err, "iface_up_timeout:wlan0")
        self.assertEqual(timeout_attempts, 1)

    def test_run_probe_settles_radiotap_before_link_up_and_tcpdump(self) -> None:
        sys_net = self.tmpdir / "sys_net_run_probe_delayed"
        iface_dir = sys_net / "wlan0"
        iface_dir.mkdir(parents=True)
        type_file = iface_dir / "type"
        type_file.write_text("1\n", encoding="utf-8")

        events: list[tuple[str, str]] = []

        def fake_runner(cmd: list[str], timeout_s: float) -> prima_monitor_probe.CommandResult:
            if cmd[:3] == ["ip", "link", "set"]:
                cur_type = type_file.read_text(encoding="utf-8").strip()
                cur_mode = self.con_mode.read_text(encoding="utf-8").strip()
                events.append((f"ip_up:mode={cur_mode}", cur_type))
                return prima_monitor_probe.CommandResult(returncode=0)
            if cmd[0] == "/usr/sbin/tcpdump":
                cur_type = type_file.read_text(encoding="utf-8").strip()
                events.append(("tcpdump", cur_type))
                return prima_monitor_probe.CommandResult(
                    returncode=0,
                    stdout="12:00:00.000001 Beacon (TestAP)\n",
                    stderr="3 packets captured\n",
                    timed_out=True,
                )
            return prima_monitor_probe.CommandResult(returncode=1)

        def flip_to_radiotap_after_con_mode_4() -> None:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if self.con_mode.read_text(encoding="utf-8").strip() == "4":
                    time.sleep(0.04)
                    type_file.write_text("803\n", encoding="utf-8")
                    return
                time.sleep(0.005)

        flipper = threading.Thread(target=flip_to_radiotap_after_con_mode_4, daemon=True)
        flipper.start()
        try:
            with self._patch_sta_type_transition(type_file):
                report = prima_monitor_probe.run_probe(
                    env=self.env_on,
                    execute=True,
                    duration_s=0.5,
                    con_mode_path=self.con_mode,
                    usb_state_path=self.usb_state,
                    usb_functions_path=self.usb_functions,
                    sys_net_root=sys_net,
                    settle_timeout_s=1.0,
                    settle_poll_s=0.01,
                    command_runner=fake_runner,
                    which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
                )
        finally:
            flipper.join(timeout=1.0)

        self.assertEqual(report["status"], "PASS", report)
        self.assertEqual(report["radiotap_frames_observed"], 3)
        self.assertTrue(report["wifi_recovered"])
        self.assertEqual(report["con_mode_after"], 0)
        # Monitor link-up and tcpdump must both observe radiotap type 803
        self.assertGreaterEqual(len(events), 3)
        self.assertEqual(events[0], ("ip_up:mode=4", "803"))
        self.assertEqual(events[1], ("tcpdump", "803"))
        self.assertEqual(events[2], ("ip_up:mode=0", "1"))

    def test_run_probe_settle_failure_skips_monitor_link_up_and_restores_sta(self) -> None:
        # 1. Timeout when interface never transitions to type 803
        sys_net = self.tmpdir / "sys_net_settle_timeout"
        (sys_net / "wlan0").mkdir(parents=True)
        (sys_net / "wlan0" / "type").write_text("1\n", encoding="utf-8")

        seen_cmds: list[tuple[list[str], str]] = []

        def fake_runner(cmd: list[str], timeout_s: float) -> prima_monitor_probe.CommandResult:
            seen_cmds.append((list(cmd), self.con_mode.read_text(encoding="utf-8").strip()))
            if cmd[:3] == ["ip", "link", "set"]:
                return prima_monitor_probe.CommandResult(returncode=0)
            return prima_monitor_probe.CommandResult(returncode=1)

        report = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            duration_s=0.5,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            sys_net_root=sys_net,
            settle_timeout_s=0.03,
            settle_poll_s=0.005,
            command_runner=fake_runner,
            which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
        )

        self.assertEqual(report["status"], "FAIL")
        self.assertTrue(
            any("MONITOR_SETTLE_FAILED:AF_PACKET_NOT_RADIOTAP" in f for f in report["failures"]),
            report["failures"],
        )
        self.assertEqual(report["con_mode_during"], 4)
        self.assertEqual(report["con_mode_after"], 0)
        self.assertIsNone(report["radiotap_frames_observed"])
        self.assertTrue(report["wifi_recovered"])
        # No monitor-mode ip link set up or tcpdump should have run; only STA restore ip link set up
        ip_calls = [(cmd, mode) for cmd, mode in seen_cmds if cmd[:3] == ["ip", "link", "set"]]
        tcpdump_calls = [cmd for cmd, _ in seen_cmds if cmd[0] == "/usr/sbin/tcpdump"]
        self.assertEqual(tcpdump_calls, [])
        self.assertEqual(ip_calls, [(["ip", "link", "set", "dev", "wlan0", "up"], "0")])

        # 2. Symlinked interface type fails closed immediately without waiting for settle_timeout_s
        sys_net_sym = self.tmpdir / "sys_net_run_probe_sym"
        (sys_net_sym / "wlan0").mkdir(parents=True)
        real_type = self.tmpdir / "real_type_803"
        real_type.write_text("803\n", encoding="utf-8")
        (sys_net_sym / "wlan0" / "type").symlink_to(real_type)

        seen_cmds.clear()
        t0 = time.monotonic()
        sym_report = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            duration_s=0.5,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            sys_net_root=sys_net_sym,
            settle_timeout_s=5.0,
            settle_poll_s=0.05,
            command_runner=fake_runner,
            which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(sym_report["status"], "FAIL")
        self.assertLess(elapsed, 0.5)
        self.assertTrue(
            any("MONITOR_SETTLE_FAILED:AF_PACKET_IFACE_TYPE_ERROR:UNSAFE_SYMLINK:" in f for f in sym_report["failures"]),
            sym_report["failures"],
        )
        self.assertTrue(
            any("RESTORE_IFACE_TYPE_ERROR:UNSAFE_SYMLINK:" in f for f in sym_report["failures"]),
            sym_report["failures"],
        )
        self.assertEqual(sym_report["con_mode_after"], 0)
        self.assertFalse(sym_report["wifi_recovered"])
        ip_calls_sym = [(cmd, mode) for cmd, mode in seen_cmds if cmd[:3] == ["ip", "link", "set"]]
        self.assertEqual(ip_calls_sym, [])

    def test_run_probe_retries_transient_enodev_on_monitor_entry_and_sta_restore(self) -> None:
        sys_net = self.tmpdir / "sys_net_enodev_retry"
        (sys_net / "wlan0").mkdir(parents=True)
        type_file = sys_net / "wlan0" / "type"
        type_file.write_text("803\n", encoding="utf-8")

        monitor_up_attempts = 0
        restore_up_attempts = 0

        def transient_enodev_runner(
            cmd: list[str], timeout_s: float
        ) -> prima_monitor_probe.CommandResult:
            nonlocal monitor_up_attempts, restore_up_attempts
            if cmd[:3] == ["ip", "link", "set"]:
                cur_mode = self.con_mode.read_text(encoding="utf-8").strip()
                if cur_mode == "4":
                    monitor_up_attempts += 1
                    if monitor_up_attempts == 1:
                        return prima_monitor_probe.CommandResult(
                            returncode=1, stderr='Cannot find device "wlan0"'
                        )
                    return prima_monitor_probe.CommandResult(returncode=0)
                restore_up_attempts += 1
                if restore_up_attempts <= 2:
                    return prima_monitor_probe.CommandResult(
                        returncode=1, stderr='Cannot find device "wlan0"'
                    )
                return prima_monitor_probe.CommandResult(returncode=0)
            if cmd[0] == "/usr/sbin/tcpdump":
                return prima_monitor_probe.CommandResult(
                    returncode=0,
                    stdout="12:00:00.000001 Beacon (TestAP)\n",
                    stderr="5 packets captured\n",
                    timed_out=True,
                )
            return prima_monitor_probe.CommandResult(returncode=1)

        with self._patch_sta_type_transition(type_file):
            report = prima_monitor_probe.run_probe(
                env=self.env_on,
                execute=True,
                duration_s=0.5,
                con_mode_path=self.con_mode,
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                sys_net_root=sys_net,
                settle_timeout_s=0.5,
                settle_poll_s=0.005,
                command_runner=transient_enodev_runner,
                which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
            )

        self.assertEqual(report["status"], "PASS", report)
        self.assertEqual(report["radiotap_frames_observed"], 5)
        self.assertEqual(report["con_mode_after"], 0)
        self.assertTrue(report["wifi_recovered"])
        self.assertEqual(monitor_up_attempts, 2)
        self.assertEqual(restore_up_attempts, 3)

        # Persistent ENODEV during STA restore must still report wifi_recovered=False
        type_file.write_text("803\n", encoding="utf-8")

        def persistent_restore_fail_runner(
            cmd: list[str], timeout_s: float
        ) -> prima_monitor_probe.CommandResult:
            if cmd[:3] == ["ip", "link", "set"]:
                cur_mode = self.con_mode.read_text(encoding="utf-8").strip()
                if cur_mode == "4":
                    return prima_monitor_probe.CommandResult(returncode=0)
                return prima_monitor_probe.CommandResult(
                    returncode=1, stderr='Cannot find device "wlan0"'
                )
            if cmd[0] == "/usr/sbin/tcpdump":
                return prima_monitor_probe.CommandResult(
                    returncode=0,
                    stdout="12:00:00.000001 Beacon (TestAP)\n",
                    stderr="2 packets captured\n",
                    timed_out=True,
                )
            return prima_monitor_probe.CommandResult(returncode=1)

        with self._patch_sta_type_transition(type_file):
            fail_report = prima_monitor_probe.run_probe(
                env=self.env_on,
                execute=True,
                duration_s=0.5,
                con_mode_path=self.con_mode,
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                sys_net_root=sys_net,
                settle_timeout_s=0.03,
                settle_poll_s=0.005,
                command_runner=persistent_restore_fail_runner,
                which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
            )
        self.assertEqual(fail_report["status"], "FAIL")
        self.assertEqual(fail_report["con_mode_after"], 0)
        self.assertFalse(fail_report["wifi_recovered"])
        self.assertIn("RESTORE_IFACE_UP_FAILED:iface_up_failed:rc=1", fail_report["failures"])

    def test_tcpdump_settle_waits_for_delayed_radiotap_transition(self) -> None:
        sys_net = self.tmpdir / "sys_net_tcpdump_delayed"
        iface_dir = sys_net / "wlan0"
        iface_dir.mkdir(parents=True)
        type_file = iface_dir / "type"
        type_file.write_text("1\n", encoding="utf-8")

        observed_types: list[str] = []

        def fake_runner(cmd: list[str], timeout_s: float) -> prima_monitor_probe.CommandResult:
            if cmd[:3] == ["ip", "link", "set"]:
                return prima_monitor_probe.CommandResult(returncode=0)
            if cmd[0] == "/usr/sbin/tcpdump":
                observed_types.append(type_file.read_text(encoding="utf-8").strip())
                return prima_monitor_probe.CommandResult(
                    returncode=0,
                    stderr="3 packets captured\n",
                    timed_out=True,
                )
            return prima_monitor_probe.CommandResult(returncode=1)

        def flip_to_radiotap() -> None:
            time.sleep(0.04)
            type_file.write_text("803\n", encoding="utf-8")

        writer = threading.Thread(target=flip_to_radiotap, daemon=True)
        writer.start()
        try:
            frames, cap_err = prima_monitor_probe._capture_with_tcpdump(
                "wlan0",
                0.5,
                5,
                tcpdump_path="/usr/sbin/tcpdump",
                command_runner=fake_runner,
                sys_net_root=sys_net,
                settle_timeout_s=1.0,
                settle_poll_s=0.01,
            )
        finally:
            writer.join(timeout=1.0)

        self.assertIsNone(cap_err)
        self.assertEqual(frames, 3)
        self.assertEqual(observed_types, ["803"])

        # End-to-end through run_probe with delayed 1 -> 803 transition
        type_file.write_text("1\n", encoding="utf-8")
        observed_types.clear()
        writer2 = threading.Thread(target=flip_to_radiotap, daemon=True)
        writer2.start()
        try:
            with self._patch_sta_type_transition(type_file):
                report = prima_monitor_probe.run_probe(
                    env=self.env_on,
                    execute=True,
                    duration_s=1.0,
                    con_mode_path=self.con_mode,
                    usb_state_path=self.usb_state,
                    usb_functions_path=self.usb_functions,
                    sys_net_root=sys_net,
                    command_runner=fake_runner,
                    which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
                )
        finally:
            writer2.join(timeout=1.0)

        self.assertEqual(report["status"], "PASS", report)
        self.assertEqual(report["radiotap_frames_observed"], 3)
        self.assertEqual(observed_types, ["803"])
        self.assertTrue(report["wifi_recovered"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

    def test_tcpdump_settle_timeout_skips_tcpdump_and_restores_con_mode(self) -> None:
        tcpdump_calls: list[list[str]] = []

        def fake_runner(cmd: list[str], timeout_s: float) -> prima_monitor_probe.CommandResult:
            if cmd[:3] == ["ip", "link", "set"]:
                return prima_monitor_probe.CommandResult(returncode=0)
            if cmd[0] == "/usr/sbin/tcpdump":
                tcpdump_calls.append(list(cmd))
                return prima_monitor_probe.CommandResult(returncode=0, stderr="1 packets captured\n")
            return prima_monitor_probe.CommandResult(returncode=1)

        # Stuck at ARPHRD_ETHER (1) -> TCPDUMP_NOT_RADIOTAP
        sys_net = self.tmpdir / "sys_net_tcpdump_stuck"
        iface_dir = sys_net / "wlan0"
        iface_dir.mkdir(parents=True)
        (iface_dir / "type").write_text("1\n", encoding="utf-8")

        frames, cap_err = prima_monitor_probe._capture_with_tcpdump(
            "wlan0",
            0.2,
            5,
            tcpdump_path="/usr/sbin/tcpdump",
            command_runner=fake_runner,
            sys_net_root=sys_net,
            settle_timeout_s=0.02,
            settle_poll_s=0.005,
        )
        self.assertIsNone(frames)
        self.assertEqual(cap_err, "TCPDUMP_NOT_RADIOTAP:type=1:expected=803")
        self.assertEqual(tcpdump_calls, [])

        # Missing file -> TCPDUMP_IFACE_TYPE_ERROR:MISSING_FILE:
        sys_net_missing = self.tmpdir / "sys_net_tcpdump_missing"
        frames, cap_err = prima_monitor_probe._capture_with_tcpdump(
            "wlan0",
            0.2,
            5,
            tcpdump_path="/usr/sbin/tcpdump",
            command_runner=fake_runner,
            sys_net_root=sys_net_missing,
            settle_timeout_s=0.02,
            settle_poll_s=0.005,
        )
        self.assertIsNone(frames)
        self.assertTrue((cap_err or "").startswith("TCPDUMP_IFACE_TYPE_ERROR:MISSING_FILE:"))
        self.assertEqual(tcpdump_calls, [])

        # Invalid text -> TCPDUMP_IFACE_TYPE_INVALID:
        (iface_dir / "type").write_text("bogus\n", encoding="utf-8")
        frames, cap_err = prima_monitor_probe._capture_with_tcpdump(
            "wlan0",
            0.2,
            5,
            tcpdump_path="/usr/sbin/tcpdump",
            command_runner=fake_runner,
            sys_net_root=sys_net,
            settle_timeout_s=0.02,
            settle_poll_s=0.005,
        )
        self.assertIsNone(frames)
        self.assertTrue((cap_err or "").startswith("TCPDUMP_IFACE_TYPE_INVALID:"))
        self.assertEqual(tcpdump_calls, [])

        # End-to-end through run_probe: records MONITOR_SETTLE_FAILED before link-up, skips tcpdump, restores con_mode=0
        (iface_dir / "type").write_text("1\n", encoding="utf-8")
        report = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            duration_s=1.0,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            sys_net_root=sys_net,
            settle_timeout_s=0.02,
            settle_poll_s=0.005,
            command_runner=fake_runner,
            which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
        )

        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(
            report["reason"],
            "MONITOR_SETTLE_FAILED:AF_PACKET_NOT_RADIOTAP:type=1:expected=803",
        )
        self.assertEqual(tcpdump_calls, [])
        self.assertEqual(report["con_mode_before"], 0)
        self.assertEqual(report["con_mode_during"], 4)
        self.assertEqual(report["con_mode_after"], 0)
        self.assertTrue(report["wifi_recovered"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

    def test_tcpdump_settle_rejects_symlink_and_eloop_immediately(self) -> None:
        sys_net = self.tmpdir / "sys_net_tcpdump_symlink"
        iface_dir = sys_net / "wlan0"
        iface_dir.mkdir(parents=True)
        real_target = self.tmpdir / "real_type_tcpdump"
        real_target.write_text("803\n", encoding="utf-8")
        symlink_type = iface_dir / "type"
        symlink_type.symlink_to(real_target)

        runner_calls: list[list[str]] = []

        def fake_runner(cmd: list[str], timeout_s: float) -> prima_monitor_probe.CommandResult:
            runner_calls.append(list(cmd))
            return prima_monitor_probe.CommandResult(returncode=0, stderr="1 packets captured\n")

        t0 = time.monotonic()
        frames, cap_err = prima_monitor_probe._capture_with_tcpdump(
            "wlan0",
            0.2,
            5,
            tcpdump_path="/usr/sbin/tcpdump",
            command_runner=fake_runner,
            sys_net_root=sys_net,
            settle_timeout_s=5.0,
            settle_poll_s=0.05,
        )
        elapsed = time.monotonic() - t0
        self.assertIsNone(frames)
        self.assertTrue((cap_err or "").startswith("TCPDUMP_IFACE_TYPE_ERROR:UNSAFE_SYMLINK:"))
        self.assertLess(elapsed, 0.5)
        self.assertEqual(runner_calls, [])

        # errno.ELOOP must also fail closed immediately with TCPDUMP_IFACE_TYPE_ERROR without launching tcpdump
        call_count = 0

        def eloop_reader(p: Path) -> tuple[str | None, str | None]:
            nonlocal call_count
            call_count += 1
            return None, f"OPEN_ERROR:{errno.ELOOP}:{p}"

        t1 = time.monotonic()
        with mock.patch.object(prima_monitor_probe, "_read_text_no_symlink", side_effect=eloop_reader):
            frames, cap_err = prima_monitor_probe._capture_with_tcpdump(
                "wlan0",
                0.2,
                5,
                tcpdump_path="/usr/sbin/tcpdump",
                command_runner=fake_runner,
                sys_net_root=sys_net,
                settle_timeout_s=5.0,
                settle_poll_s=0.05,
            )
        elapsed_eloop = time.monotonic() - t1
        self.assertIsNone(frames)
        self.assertEqual(call_count, 1)
        self.assertTrue(
            (cap_err or "").startswith(f"TCPDUMP_IFACE_TYPE_ERROR:OPEN_ERROR:{errno.ELOOP}:")
        )
        self.assertLess(elapsed_eloop, 0.5)
        self.assertEqual(runner_calls, [])

    def test_bring_interface_up_retries_transient_errors_and_fails_fast_on_fatal(self) -> None:
        # Default retry_timeout_s=0.0 remains single-shot
        single_calls = 0

        def always_fail(cmd: list[str], timeout_s: float) -> prima_con_mode.CommandResult:
            nonlocal single_calls
            single_calls += 1
            return prima_con_mode.CommandResult(returncode=1)

        ok, err = prima_con_mode.bring_interface_up("wlan0", command_runner=always_fail)
        self.assertFalse(ok)
        self.assertEqual(err, "iface_up_failed:rc=1")
        self.assertEqual(single_calls, 1)

        # Transient rc=1 failures recover within retry_timeout_s
        attempts = 0

        def flaky_up(cmd: list[str], timeout_s: float) -> prima_con_mode.CommandResult:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                return prima_con_mode.CommandResult(returncode=1, stderr="Cannot find device")
            return prima_con_mode.CommandResult(returncode=0)

        ok, err = prima_con_mode.bring_interface_up(
            "wlan0",
            command_runner=flaky_up,
            retry_timeout_s=0.5,
            retry_poll_s=0.005,
        )
        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(attempts, 3)

        # Persistent rc=1 expires after retry_timeout_s
        expire_calls = 0

        def persistent_fail(cmd: list[str], timeout_s: float) -> prima_con_mode.CommandResult:
            nonlocal expire_calls
            expire_calls += 1
            return prima_con_mode.CommandResult(returncode=2)

        ok, err = prima_con_mode.bring_interface_up(
            "wlan0",
            command_runner=persistent_fail,
            retry_timeout_s=0.03,
            retry_poll_s=0.005,
        )
        self.assertFalse(ok)
        self.assertEqual(err, "iface_up_failed:rc=2")
        self.assertGreaterEqual(expire_calls, 2)

        # Immediate return (no retry) on timeout, rc=127 (NOT_FOUND), and invalid interface
        for label, result, expected_err in (
            (
                "timeout",
                prima_con_mode.CommandResult(returncode=124, timed_out=True),
                "iface_up_timeout:wlan0",
            ),
            (
                "not_found",
                prima_con_mode.CommandResult(returncode=127, stderr="NOT_FOUND:ip"),
                "iface_up_failed:rc=127",
            ),
        ):
            with self.subTest(fatal=label):
                calls = 0

                def fatal_runner(
                    cmd: list[str], timeout_s: float, _res: prima_con_mode.CommandResult = result
                ) -> prima_con_mode.CommandResult:
                    nonlocal calls
                    calls += 1
                    return _res

                t0 = time.monotonic()
                ok, err = prima_con_mode.bring_interface_up(
                    "wlan0",
                    command_runner=fatal_runner,
                    retry_timeout_s=5.0,
                    retry_poll_s=0.05,
                )
                elapsed = time.monotonic() - t0
                self.assertFalse(ok)
                self.assertEqual(err, expected_err)
                self.assertEqual(calls, 1)
                self.assertLess(elapsed, 0.5)

        invalid_calls = 0

        def never_called(cmd: list[str], timeout_s: float) -> prima_con_mode.CommandResult:
            nonlocal invalid_calls
            invalid_calls += 1
            return prima_con_mode.CommandResult(returncode=0)

        ok, err = prima_con_mode.bring_interface_up(
            "bad iface",
            command_runner=never_called,
            retry_timeout_s=5.0,
            retry_poll_s=0.05,
        )
        self.assertFalse(ok)
        self.assertTrue((err or "").startswith("invalid_interface:"))
        self.assertEqual(invalid_calls, 0)

    def test_monitor_entry_settles_radiotap_before_bring_interface_up(self) -> None:
        sys_net = self.tmpdir / "sys_net_monitor_order"
        iface_dir = sys_net / "wlan0"
        iface_dir.mkdir(parents=True)
        type_file = iface_dir / "type"
        type_file.write_text("1\n", encoding="utf-8")

        events: list[tuple[str, str]] = []

        def fake_runner(cmd: list[str], timeout_s: float) -> prima_monitor_probe.CommandResult:
            cur_type = type_file.read_text(encoding="utf-8").strip()
            cur_mode = self.con_mode.read_text(encoding="utf-8").strip()
            if cmd[:3] == ["ip", "link", "set"]:
                events.append((f"ip_up:mode={cur_mode}", cur_type))
                if cur_mode == "4" and cur_type != "803":
                    return prima_monitor_probe.CommandResult(returncode=1, stderr="ENODEV")
                return prima_monitor_probe.CommandResult(returncode=0)
            if cmd[0] == "/usr/sbin/tcpdump":
                events.append((f"tcpdump:mode={cur_mode}", cur_type))
                return prima_monitor_probe.CommandResult(
                    returncode=0,
                    stderr="4 packets captured\n",
                    timed_out=True,
                )
            return prima_monitor_probe.CommandResult(returncode=1)

        def flip_to_radiotap() -> None:
            time.sleep(0.04)
            type_file.write_text("803\n", encoding="utf-8")

        writer = threading.Thread(target=flip_to_radiotap, daemon=True)
        writer.start()
        try:
            with self._patch_sta_type_transition(type_file):
                report = prima_monitor_probe.run_probe(
                    env=self.env_on,
                    execute=True,
                    duration_s=0.5,
                    con_mode_path=self.con_mode,
                    usb_state_path=self.usb_state,
                    usb_functions_path=self.usb_functions,
                    sys_net_root=sys_net,
                    settle_timeout_s=0.5,
                    settle_poll_s=0.01,
                    command_runner=fake_runner,
                    which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
                )
        finally:
            writer.join(timeout=1.0)

        self.assertEqual(report["status"], "PASS", report)
        self.assertEqual(report["radiotap_frames_observed"], 4)
        self.assertTrue(report["wifi_recovered"])
        # Monitor ip link set up must only run AFTER wlan0/type settled to 803
        self.assertEqual(events[:2], [("ip_up:mode=4", "803"), ("tcpdump:mode=4", "803")])

        # When type stays stuck at 1, settle fails and skips monitor bring_interface_up & capture
        type_file.write_text("1\n", encoding="utf-8")
        events.clear()
        report_stuck = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            duration_s=0.5,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            sys_net_root=sys_net,
            settle_timeout_s=0.03,
            settle_poll_s=0.005,
            command_runner=fake_runner,
            which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
        )
        self.assertEqual(report_stuck["status"], "FAIL")
        self.assertEqual(
            report_stuck["reason"],
            "MONITOR_SETTLE_FAILED:AF_PACKET_NOT_RADIOTAP:type=1:expected=803",
        )
        # Only STA restore ip link set (mode=0) should have run; no mode=4 ip_up or tcpdump
        self.assertEqual(events, [("ip_up:mode=0", "1")])
        self.assertTrue(report_stuck["wifi_recovered"])

        # Same settle failure when tcpdump is absent
        events.clear()
        report_af = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            duration_s=0.5,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            sys_net_root=sys_net,
            settle_timeout_s=0.03,
            settle_poll_s=0.005,
            command_runner=fake_runner,
            which_fn=lambda _name: None,
        )
        self.assertEqual(report_af["status"], "FAIL")
        self.assertEqual(
            report_af["reason"],
            "MONITOR_SETTLE_FAILED:AF_PACKET_NOT_RADIOTAP:type=1:expected=803",
        )
        self.assertEqual(events, [("ip_up:mode=0", "1")])

    def test_transient_link_up_retries_during_monitor_entry_and_sta_teardown(self) -> None:
        sys_net = self.tmpdir / "sys_net_retry_up"
        iface_dir = sys_net / "wlan0"
        iface_dir.mkdir(parents=True)
        type_file = iface_dir / "type"
        type_file.write_text("803\n", encoding="utf-8")

        monitor_up_attempts = 0
        restore_up_attempts = 0

        def flaky_runner(cmd: list[str], timeout_s: float) -> prima_monitor_probe.CommandResult:
            nonlocal monitor_up_attempts, restore_up_attempts
            cur_mode = self.con_mode.read_text(encoding="utf-8").strip()
            if cmd[:3] == ["ip", "link", "set"]:
                if cur_mode == "4":
                    monitor_up_attempts += 1
                    if monitor_up_attempts < 3:
                        return prima_monitor_probe.CommandResult(returncode=1, stderr="ENODEV")
                    return prima_monitor_probe.CommandResult(returncode=0)
                restore_up_attempts += 1
                if restore_up_attempts < 3:
                    return prima_monitor_probe.CommandResult(returncode=1, stderr="ENODEV")
                return prima_monitor_probe.CommandResult(returncode=0)
            if cmd[0] == "/usr/sbin/tcpdump":
                return prima_monitor_probe.CommandResult(
                    returncode=0,
                    stderr="5 packets captured\n",
                    timed_out=True,
                )
            return prima_monitor_probe.CommandResult(returncode=1)

        with self._patch_sta_type_transition(type_file):
            report = prima_monitor_probe.run_probe(
                env=self.env_on,
                execute=True,
                duration_s=0.5,
                con_mode_path=self.con_mode,
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                sys_net_root=sys_net,
                settle_timeout_s=0.2,
                settle_poll_s=0.005,
                command_runner=flaky_runner,
                which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
            )

        self.assertEqual(report["status"], "PASS", report)
        self.assertEqual(report["radiotap_frames_observed"], 5)
        self.assertTrue(report["wifi_recovered"])
        self.assertEqual(monitor_up_attempts, 3)
        self.assertEqual(restore_up_attempts, 3)

    def test_sta_recovery_waits_for_arphrd_ether_and_fails_closed_on_symlink(self) -> None:
        sys_net = self.tmpdir / "sys_net_sta_recovery"
        iface_dir = sys_net / "wlan0"
        iface_dir.mkdir(parents=True)
        type_file = iface_dir / "type"
        type_file.write_text("803\n", encoding="utf-8")

        restore_ip_observed_types: list[str] = []
        orig_write_con_mode = prima_monitor_probe.write_con_mode
        sta_transition_thread: list[threading.Thread] = []

        def tracked_write_con_mode(path: Path, mode: int) -> str | None:
            err = orig_write_con_mode(path, mode)
            if err is None and mode == prima_monitor_probe.STA_CON_MODE:
                def delayed_sta_re_register() -> None:
                    # Simulate prima netdev teardown gap before ARPHRD_ETHER (1) returns
                    time.sleep(0.02)
                    type_file.unlink()
                    time.sleep(0.02)
                    type_file.write_text("1\n", encoding="utf-8")

                t = threading.Thread(target=delayed_sta_re_register, daemon=True)
                sta_transition_thread.append(t)
                t.start()
            return err

        def fake_runner(cmd: list[str], timeout_s: float) -> prima_monitor_probe.CommandResult:
            cur_mode = self.con_mode.read_text(encoding="utf-8").strip()
            if cmd[:3] == ["ip", "link", "set"]:
                if cur_mode == "0":
                    restore_ip_observed_types.append(type_file.read_text(encoding="utf-8").strip())
                return prima_monitor_probe.CommandResult(returncode=0)
            if cmd[0] == "/usr/sbin/tcpdump":
                return prima_monitor_probe.CommandResult(
                    returncode=0,
                    stderr="2 packets captured\n",
                    timed_out=True,
                )
            return prima_monitor_probe.CommandResult(returncode=1)

        with mock.patch.object(
            prima_monitor_probe, "write_con_mode", side_effect=tracked_write_con_mode
        ):
            report = prima_monitor_probe.run_probe(
                env=self.env_on,
                execute=True,
                duration_s=0.5,
                con_mode_path=self.con_mode,
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                sys_net_root=sys_net,
                settle_timeout_s=0.5,
                settle_poll_s=0.005,
                command_runner=fake_runner,
                which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
            )

        for t in sta_transition_thread:
            t.join(timeout=1.0)

        self.assertEqual(report["status"], "PASS", report)
        self.assertTrue(report["wifi_recovered"])
        self.assertEqual(restore_ip_observed_types, ["1"])

        # UNSAFE_SYMLINK during STA settle must fail closed immediately without sleeping
        real_target = self.tmpdir / "real_sta_type"
        real_target.write_text("1\n", encoding="utf-8")
        type_file.write_text("803\n", encoding="utf-8")

        def symlink_on_sta_write(path: Path, mode: int) -> str | None:
            err = orig_write_con_mode(path, mode)
            if err is None and mode == prima_monitor_probe.STA_CON_MODE:
                type_file.unlink()
                type_file.symlink_to(real_target)
            return err

        sta_ip_calls_sym: list[list[str]] = []

        def sym_runner(cmd: list[str], _t: float) -> prima_monitor_probe.CommandResult:
            if cmd[:3] == ["ip", "link", "set"]:
                if self.con_mode.read_text(encoding="utf-8").strip() == "0":
                    sta_ip_calls_sym.append(list(cmd))
                return prima_monitor_probe.CommandResult(returncode=0)
            if cmd[0] == "/usr/sbin/tcpdump":
                return prima_monitor_probe.CommandResult(
                    returncode=0,
                    stderr="2 packets captured\n",
                    timed_out=True,
                )
            return prima_monitor_probe.CommandResult(returncode=1)

        t0 = time.monotonic()
        with mock.patch.object(
            prima_monitor_probe, "write_con_mode", side_effect=symlink_on_sta_write
        ):
            report_sym = prima_monitor_probe.run_probe(
                env=self.env_on,
                execute=True,
                duration_s=0.5,
                con_mode_path=self.con_mode,
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                sys_net_root=sys_net,
                settle_timeout_s=5.0,
                settle_poll_s=0.05,
                command_runner=sym_runner,
                which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
            )
        elapsed = time.monotonic() - t0
        self.assertEqual(report_sym["status"], "FAIL")
        self.assertTrue(
            any("RESTORE_IFACE_TYPE_ERROR:UNSAFE_SYMLINK:" in f for f in report_sym["failures"]),
            report_sym["failures"],
        )
        self.assertFalse(report_sym["wifi_recovered"])
        self.assertEqual(report_sym["con_mode_after"], 0)
        self.assertEqual(sta_ip_calls_sym, [])
        self.assertLess(elapsed, 0.5)

    def test_sta_settle_stuck_at_radiotap_fails_closed_and_skips_link_up(self) -> None:
        sys_net = self.tmpdir / "sys_net_sta_stuck_803"
        iface_dir = sys_net / "wlan0"
        iface_dir.mkdir(parents=True)
        (iface_dir / "type").write_text("803\n", encoding="utf-8")

        ip_calls: list[tuple[list[str], str]] = []

        def fake_runner(cmd: list[str], _t: float) -> prima_monitor_probe.CommandResult:
            if cmd[:3] == ["ip", "link", "set"]:
                ip_calls.append((list(cmd), self.con_mode.read_text(encoding="utf-8").strip()))
                return prima_monitor_probe.CommandResult(returncode=0)
            if cmd[0] == "/usr/sbin/tcpdump":
                return prima_monitor_probe.CommandResult(
                    returncode=0,
                    stderr="2 packets captured\n",
                    timed_out=True,
                )
            return prima_monitor_probe.CommandResult(returncode=1)

        report = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            duration_s=0.5,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            sys_net_root=sys_net,
            settle_timeout_s=0.03,
            settle_poll_s=0.005,
            command_runner=fake_runner,
            which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
        )

        self.assertEqual(report["status"], "FAIL")
        self.assertIn("RESTORE_IFACE_TYPE_MISMATCH:type=803:expected=1", report["failures"])
        self.assertFalse(report["wifi_recovered"])
        self.assertEqual(report["con_mode_after"], 0)
        sta_ip_calls = [cmd for cmd, mode in ip_calls if mode == "0"]
        self.assertEqual(sta_ip_calls, [])

    def test_sta_settle_eloop_and_io_open_error_fail_closed_immediately(self) -> None:
        sys_net = self.tmpdir / "sys_net_sta_os_err"
        iface_dir = sys_net / "wlan0"
        iface_dir.mkdir(parents=True)
        (iface_dir / "type").write_text("803\n", encoding="utf-8")

        orig_reader = prima_monitor_probe._read_text_no_symlink

        for err_no in (errno.ELOOP, errno.EIO):
            sta_ip_calls: list[list[str]] = []

            def fake_runner(cmd: list[str], _t: float) -> prima_monitor_probe.CommandResult:
                if cmd[:3] == ["ip", "link", "set"]:
                    if self.con_mode.read_text(encoding="utf-8").strip() == "0":
                        sta_ip_calls.append(list(cmd))
                    return prima_monitor_probe.CommandResult(returncode=0)
                if cmd[0] == "/usr/sbin/tcpdump":
                    return prima_monitor_probe.CommandResult(
                        returncode=0,
                        stderr="2 packets captured\n",
                        timed_out=True,
                    )
                return prima_monitor_probe.CommandResult(returncode=1)

            def err_on_sta_reader(path: Path) -> tuple[str | None, str | None]:
                if path == iface_dir / "type" and self.con_mode.read_text(encoding="utf-8").strip() == "0":
                    return None, f"OPEN_ERROR:{err_no}:{path}"
                return orig_reader(path)

            t0 = time.monotonic()
            with mock.patch.object(
                prima_monitor_probe, "_read_text_no_symlink", side_effect=err_on_sta_reader
            ):
                report = prima_monitor_probe.run_probe(
                    env=self.env_on,
                    execute=True,
                    duration_s=0.5,
                    con_mode_path=self.con_mode,
                    usb_state_path=self.usb_state,
                    usb_functions_path=self.usb_functions,
                    sys_net_root=sys_net,
                    settle_timeout_s=5.0,
                    settle_poll_s=0.05,
                    command_runner=fake_runner,
                    which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
                )
            elapsed = time.monotonic() - t0
            self.assertEqual(report["status"], "FAIL")
            self.assertLess(elapsed, 0.5)
            self.assertTrue(
                any(f"RESTORE_IFACE_TYPE_ERROR:OPEN_ERROR:{err_no}:" in f for f in report["failures"]),
                report["failures"],
            )
            self.assertFalse(report["wifi_recovered"])
            self.assertEqual(report["con_mode_after"], 0)
            self.assertEqual(sta_ip_calls, [])

    def test_sta_settle_invalid_type_text_fails_closed_and_skips_link_up(self) -> None:
        sys_net = self.tmpdir / "sys_net_sta_invalid"
        iface_dir = sys_net / "wlan0"
        iface_dir.mkdir(parents=True)
        type_file = iface_dir / "type"
        type_file.write_text("803\n", encoding="utf-8")

        orig_write_con_mode = prima_monitor_probe.write_con_mode
        sta_ip_calls: list[list[str]] = []

        def corrupt_on_sta_write(path: Path, mode: int) -> str | None:
            err = orig_write_con_mode(path, mode)
            if err is None and mode == prima_monitor_probe.STA_CON_MODE:
                type_file.write_text("bogus\n", encoding="utf-8")
            return err

        def fake_runner(cmd: list[str], _t: float) -> prima_monitor_probe.CommandResult:
            if cmd[:3] == ["ip", "link", "set"]:
                if self.con_mode.read_text(encoding="utf-8").strip() == "0":
                    sta_ip_calls.append(list(cmd))
                return prima_monitor_probe.CommandResult(returncode=0)
            if cmd[0] == "/usr/sbin/tcpdump":
                return prima_monitor_probe.CommandResult(
                    returncode=0,
                    stderr="2 packets captured\n",
                    timed_out=True,
                )
            return prima_monitor_probe.CommandResult(returncode=1)

        with mock.patch.object(
            prima_monitor_probe, "write_con_mode", side_effect=corrupt_on_sta_write
        ):
            report = prima_monitor_probe.run_probe(
                env=self.env_on,
                execute=True,
                duration_s=0.5,
                con_mode_path=self.con_mode,
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                sys_net_root=sys_net,
                settle_timeout_s=0.03,
                settle_poll_s=0.005,
                command_runner=fake_runner,
                which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
            )

        self.assertEqual(report["status"], "FAIL")
        self.assertIn("RESTORE_IFACE_TYPE_INVALID:'bogus'", report["failures"])
        self.assertFalse(report["wifi_recovered"])
        self.assertEqual(report["con_mode_after"], 0)
        self.assertEqual(sta_ip_calls, [])

    def test_sta_settle_observed_then_missing_fails_closed(self) -> None:
        sys_net = self.tmpdir / "sys_net_sta_vanished"
        iface_dir = sys_net / "wlan0"
        iface_dir.mkdir(parents=True)
        type_file = iface_dir / "type"
        type_file.write_text("803\n", encoding="utf-8")

        orig_reader = prima_monitor_probe._read_text_no_symlink
        sta_polls = 0
        sta_ip_calls: list[list[str]] = []

        def vanish_after_first_sta_poll(path: Path) -> tuple[str | None, str | None]:
            nonlocal sta_polls
            if path == type_file and self.con_mode.read_text(encoding="utf-8").strip() == "0":
                sta_polls += 1
                if sta_polls == 1:
                    return "803\n", None
                return None, f"MISSING_FILE:{path}"
            return orig_reader(path)

        def fake_runner(cmd: list[str], _t: float) -> prima_monitor_probe.CommandResult:
            if cmd[:3] == ["ip", "link", "set"]:
                if self.con_mode.read_text(encoding="utf-8").strip() == "0":
                    sta_ip_calls.append(list(cmd))
                return prima_monitor_probe.CommandResult(returncode=0)
            if cmd[0] == "/usr/sbin/tcpdump":
                return prima_monitor_probe.CommandResult(
                    returncode=0,
                    stderr="2 packets captured\n",
                    timed_out=True,
                )
            return prima_monitor_probe.CommandResult(returncode=1)

        with mock.patch.object(
            prima_monitor_probe, "_read_text_no_symlink", side_effect=vanish_after_first_sta_poll
        ):
            report = prima_monitor_probe.run_probe(
                env=self.env_on,
                execute=True,
                duration_s=0.5,
                con_mode_path=self.con_mode,
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                sys_net_root=sys_net,
                settle_timeout_s=0.03,
                settle_poll_s=0.005,
                command_runner=fake_runner,
                which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
            )

        self.assertEqual(report["status"], "FAIL")
        self.assertTrue(
            any("RESTORE_IFACE_TYPE_ERROR:MISSING_FILE:" in f for f in report["failures"]),
            report["failures"],
        )
        self.assertFalse(report["wifi_recovered"])
        self.assertEqual(sta_ip_calls, [])

    def test_sta_settle_allows_unobserved_missing_sysfs_in_offline_harness(self) -> None:
        sys_net_absent = self.tmpdir / "sys_net_offline_absent"
        missing_type = sys_net_absent / "wlan0" / "type"

        # Direct helper check: strict mode fails, allow_unobserved_missing=True succeeds
        strict_err = prima_monitor_probe._wait_for_iface_type(
            missing_type,
            prima_monitor_probe.ARPHRD_ETHER,
            settle_timeout_s=0.02,
            settle_poll_s=0.005,
            error_prefix="RESTORE",
            allow_unobserved_missing=False,
        )
        self.assertIsNotNone(strict_err)
        self.assertTrue((strict_err or "").startswith("RESTORE_IFACE_TYPE_ERROR:MISSING_FILE:"))

        offline_err = prima_monitor_probe._wait_for_iface_type(
            missing_type,
            prima_monitor_probe.ARPHRD_ETHER,
            settle_timeout_s=0.02,
            settle_poll_s=0.005,
            error_prefix="RESTORE",
            allow_unobserved_missing=True,
        )
        self.assertIsNone(offline_err)

        # End-to-end run_probe with absent sysfs: monitor settle fails on missing sysfs,
        # but STA teardown still completes bring_interface_up and reports wifi_recovered=True.
        ip_calls: list[tuple[list[str], str]] = []

        def fake_runner(cmd: list[str], _t: float) -> prima_monitor_probe.CommandResult:
            if cmd[:3] == ["ip", "link", "set"]:
                ip_calls.append((list(cmd), self.con_mode.read_text(encoding="utf-8").strip()))
                return prima_monitor_probe.CommandResult(returncode=0)
            return prima_monitor_probe.CommandResult(returncode=1)

        report = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=True,
            duration_s=0.5,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            sys_net_root=sys_net_absent,
            settle_timeout_s=0.02,
            settle_poll_s=0.005,
            command_runner=fake_runner,
            which_fn=lambda name: "/usr/sbin/tcpdump" if name == "tcpdump" else None,
        )

        self.assertEqual(report["status"], "FAIL")
        self.assertTrue(
            any("MONITOR_SETTLE_FAILED:AF_PACKET_IFACE_TYPE_ERROR:MISSING_FILE:" in f for f in report["failures"]),
            report["failures"],
        )
        self.assertFalse(
            any(f.startswith("RESTORE_IFACE_TYPE") for f in report["failures"]),
            report["failures"],
        )
        self.assertTrue(report["wifi_recovered"])
        self.assertEqual(report["con_mode_after"], 0)
        self.assertEqual(ip_calls, [(["ip", "link", "set", "dev", "wlan0", "up"], "0")])

    def test_report_write_error_on_readonly_dir_and_file_parent_emits_stdout_json(self) -> None:
        # Case 1: PermissionError during tempfile.mkstemp (works even under UID 0)
        ro_dir = self.tmpdir / "ro_prima_dir"
        ro_dir.mkdir()
        ro_report = ro_dir / "latest_prima_monitor_probe.json"
        with mock.patch.object(
            prima_monitor_probe.tempfile,
            "mkstemp",
            side_effect=PermissionError(errno.EACCES, "Permission denied", str(ro_dir)),
        ):
            buf = io.StringIO()
            with mock.patch.dict(os.environ, self.env_on, clear=False):
                with contextlib.redirect_stdout(buf):
                    rc = prima_monitor_probe.main(
                        [
                            "--con-mode-path",
                            str(self.con_mode),
                            "--usb-state-path",
                            str(self.usb_state),
                            "--usb-functions-path",
                            str(self.usb_functions),
                            "--report-path",
                            str(ro_report),
                            "--compact",
                        ]
                    )
        self.assertEqual(rc, 0, buf.getvalue())
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "STANDBY")
        self.assertEqual(payload["reason"], kernel_tier1.REASON_DRY_RUN)
        self.assertEqual(
            payload.get("report_write_error"),
            f"WRITE_ERROR:{errno.EACCES}:{ro_report}",
        )

        # Case 2: Actual 0o555 read-only directory when running as non-root
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            real_ro_dir = self.tmpdir / "real_ro_prima_dir"
            real_ro_dir.mkdir()
            os.chmod(real_ro_dir, 0o555)
            try:
                real_ro_report = real_ro_dir / "latest_prima_monitor_probe.json"
                buf_ro = io.StringIO()
                with mock.patch.dict(os.environ, self.env_on, clear=False):
                    with contextlib.redirect_stdout(buf_ro):
                        rc_ro = prima_monitor_probe.main(
                            [
                                "--con-mode-path",
                                str(self.con_mode),
                                "--usb-state-path",
                                str(self.usb_state),
                                "--usb-functions-path",
                                str(self.usb_functions),
                                "--report-path",
                                str(real_ro_report),
                                "--compact",
                            ]
                        )
            finally:
                os.chmod(real_ro_dir, 0o700)
            self.assertEqual(rc_ro, 0, buf_ro.getvalue())
            payload_ro = json.loads(buf_ro.getvalue())
            self.assertEqual(payload_ro["status"], "STANDBY")
            self.assertEqual(
                payload_ro.get("report_write_error"),
                f"WRITE_ERROR:{errno.EACCES}:{real_ro_report}",
            )

        # Case 3: Regular file blocking report parent directory creation
        blocking_file = self.tmpdir / "blocking_prima_parent_file"
        blocking_file.write_text("not a dir\n", encoding="utf-8")
        blocked_report = blocking_file / "latest_prima_monitor_probe.json"
        buf_blocked = io.StringIO()
        with mock.patch.dict(os.environ, self.env_on, clear=False):
            with contextlib.redirect_stdout(buf_blocked):
                rc_blocked = prima_monitor_probe.main(
                    [
                        "--con-mode-path",
                        str(self.con_mode),
                        "--usb-state-path",
                        str(self.usb_state),
                        "--usb-functions-path",
                        str(self.usb_functions),
                        "--report-path",
                        str(blocked_report),
                        "--compact",
                    ]
                )
        self.assertEqual(rc_blocked, 0, buf_blocked.getvalue())
        payload_blocked = json.loads(buf_blocked.getvalue())
        self.assertEqual(payload_blocked["status"], "STANDBY")
        self.assertTrue(
            str(payload_blocked.get("report_write_error", "")).startswith("WRITE_ERROR:"),
            payload_blocked,
        )
        self.assertTrue(
            str(payload_blocked.get("report_write_error", "")).endswith(f":{blocked_report}"),
            payload_blocked,
        )

    def test_atomic_write_json_closes_fd_and_unlinks_tmp_on_fdopen_failure(self) -> None:
        out_dir = self.tmpdir / "fdopen_fail_prima"
        out_dir.mkdir()
        target = out_dir / "latest_prima_monitor_probe.json"
        created_tmp: list[str] = []
        closed_fds: list[int] = []
        real_mkstemp = tempfile.mkstemp
        real_close = os.close

        def spy_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
            fd, path = real_mkstemp(*args, **kwargs)
            created_tmp.append(path)
            return fd, path

        def spy_close(fd: int) -> None:
            closed_fds.append(fd)
            real_close(fd)

        with (
            mock.patch.object(prima_monitor_probe.tempfile, "mkstemp", side_effect=spy_mkstemp),
            mock.patch.object(
                prima_monitor_probe.os,
                "fdopen",
                side_effect=OSError(errno.EMFILE, "Too many open files"),
            ),
            mock.patch.object(prima_monitor_probe.os, "close", side_effect=spy_close),
        ):
            err = prima_monitor_probe._atomic_write_json(target, {"ok": True})

        self.assertEqual(err, f"WRITE_ERROR:{errno.EMFILE}:{target}")
        self.assertEqual(len(created_tmp), 1)
        self.assertEqual(len(closed_fds), 1)
        self.assertFalse(Path(created_tmp[0]).exists())

    def test_clamp_duration_rejects_invalid_and_clamps_positive_finite(self) -> None:
        for bad_duration in (
            float("nan"),
            float("inf"),
            float("-inf"),
            0,
            0.0,
            -0.0,
            -1.0,
            True,
            False,
        ):
            with self.subTest(duration_s=bad_duration):
                with self.assertRaises(ValueError):
                    prima_monitor_probe._clamp_duration(bad_duration)

        self.assertEqual(
            prima_monitor_probe._clamp_duration(0.05),
            prima_monitor_probe.MIN_DURATION_S,
        )
        self.assertEqual(prima_monitor_probe._clamp_duration(5.0), 5.0)
        self.assertEqual(
            prima_monitor_probe._clamp_duration(120.0),
            prima_monitor_probe.MAX_DURATION_S,
        )

    def test_run_probe_rejects_invalid_duration_and_max_frames_before_mutating_con_mode(
        self,
    ) -> None:
        lock_file = self.tmpdir / "validation_lock.lock"

        invalid_durations: tuple[object, ...] = (
            float("nan"),
            float("inf"),
            float("-inf"),
            0,
            0.0,
            -2.5,
            True,
            False,
        )
        for bad_duration in invalid_durations:
            with self.subTest(kind="duration_s", value=bad_duration):
                with mock.patch.object(
                    prima_monitor_probe, "write_con_mode"
                ) as mock_write:
                    with self.assertRaises(ValueError):
                        prima_monitor_probe.run_probe(
                            env=self.env_on,
                            execute=True,
                            duration_s=bad_duration,  # type: ignore[arg-type]
                            con_mode_path=self.con_mode,
                            usb_state_path=self.usb_state,
                            usb_functions_path=self.usb_functions,
                            lock_path=lock_file,
                        )
                mock_write.assert_not_called()
                self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")
                self.assertFalse(lock_file.exists())

        invalid_max_frames: tuple[object, ...] = (
            0,
            -1,
            -5,
            True,
            False,
            1.5,
            float("nan"),
            float("inf"),
        )
        for bad_max_frames in invalid_max_frames:
            with self.subTest(kind="max_frames", value=bad_max_frames):
                with mock.patch.object(
                    prima_monitor_probe, "write_con_mode"
                ) as mock_write:
                    with self.assertRaises(ValueError):
                        prima_monitor_probe.run_probe(
                            env=self.env_on,
                            execute=True,
                            duration_s=1.0,
                            max_frames=bad_max_frames,  # type: ignore[arg-type]
                            con_mode_path=self.con_mode,
                            usb_state_path=self.usb_state,
                            usb_functions_path=self.usb_functions,
                            lock_path=lock_file,
                        )
                mock_write.assert_not_called()
                self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")
                self.assertFalse(lock_file.exists())

    def test_build_arg_parser_rejects_invalid_duration_and_max_frames(self) -> None:
        parser = prima_monitor_probe.build_arg_parser()

        for bad_argv in (
            ["--duration-s", "nan"],
            ["--duration-s", "inf"],
            ["--duration-s", "-inf"],
            ["--duration-s", "0"],
            ["--duration-s", "-1"],
            ["--max-frames", "0"],
            ["--max-frames", "-5"],
            ["--max-frames", "1.5"],
            ["--max-frames", "nan"],
            ["--max-frames", "true"],
        ):
            with self.subTest(argv=bad_argv):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        parser.parse_args(bad_argv)
                self.assertNotEqual(ctx.exception.code, 0)

        parsed = parser.parse_args(["--duration-s", "120.0", "--max-frames", "1"])
        self.assertEqual(parsed.duration_s, 120.0)
        self.assertEqual(parsed.max_frames, 1)

        parsed_small = parser.parse_args(["--duration-s", "0.05", "--max-frames", "64"])
        self.assertEqual(parsed_small.duration_s, 0.05)
        self.assertEqual(parsed_small.max_frames, 64)

    def test_capture_helpers_reject_non_positive_or_boolean_max_frames(self) -> None:
        sys_net = self.tmpdir / "sys_net_invalid_max_frames"
        (sys_net / "wlan0").mkdir(parents=True)
        (sys_net / "wlan0" / "type").write_text("803\n", encoding="utf-8")

        runner_called = False

        def unexpected_runner(
            cmd: list[str], timeout_s: float
        ) -> prima_monitor_probe.CommandResult:
            nonlocal runner_called
            runner_called = True
            return prima_monitor_probe.CommandResult(returncode=0)

        for bad_max_frames in (0, -3, True, False, 1.5):
            with self.subTest(helper="tcpdump", max_frames=bad_max_frames):
                with self.assertRaises(ValueError):
                    prima_monitor_probe._capture_with_tcpdump(
                        "wlan0",
                        1.0,
                        bad_max_frames,  # type: ignore[arg-type]
                        tcpdump_path="/usr/sbin/tcpdump",
                        command_runner=unexpected_runner,
                        sys_net_root=sys_net,
                    )
                self.assertFalse(runner_called)

            with self.subTest(helper="af_packet", max_frames=bad_max_frames):
                with mock.patch.object(
                    prima_monitor_probe.socket, "socket"
                ) as mock_socket:
                    with self.assertRaises(ValueError):
                        prima_monitor_probe._capture_with_af_packet(
                            "wlan0",
                            1.0,
                            bad_max_frames,  # type: ignore[arg-type]
                            sys_net_root=sys_net,
                        )
                mock_socket.assert_not_called()

    def test_run_probe_and_capture_helpers_reject_invalid_interfaces_before_con_mode_write(
        self,
    ) -> None:
        lock_file = self.tmpdir / "iface_validation.lock"
        sys_net = self.tmpdir / "sys_net_iface_validation"
        sys_net.mkdir()
        # Plant an external type file that ../evil would reach if traversal were allowed
        evil_dir = self.tmpdir / "evil"
        evil_dir.mkdir()
        (evil_dir / "type").write_text("803\n", encoding="utf-8")

        invalid_interfaces: tuple[object, ...] = (
            "",
            " ",
            "bad iface",
            ".",
            "..",
            "../evil",
            "/tmp/evil",
            "a/b",
            "a\\b",
            "wlan0\x00x",
            "wlan0\n",
            "wlan0\x1b",
            "-V",
            "a" * 16,
            "é" * 8,
            None,
        )

        for bad_iface in invalid_interfaces:
            with self.subTest(entry="run_probe", interface=bad_iface):
                with (
                    mock.patch.object(prima_monitor_probe, "write_con_mode") as mock_write,
                    mock.patch.object(
                        prima_monitor_probe, "_read_text_no_symlink"
                    ) as mock_read,
                ):
                    with self.assertRaises(ValueError):
                        prima_monitor_probe.run_probe(
                            env=self.env_on,
                            execute=True,
                            duration_s=1.0,
                            interface=bad_iface,  # type: ignore[arg-type]
                            con_mode_path=self.con_mode,
                            usb_state_path=self.usb_state,
                            usb_functions_path=self.usb_functions,
                            sys_net_root=sys_net,
                            lock_path=lock_file,
                        )
                mock_write.assert_not_called()
                mock_read.assert_not_called()
                self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")
                self.assertFalse(lock_file.exists())

            with self.subTest(entry="tcpdump", interface=bad_iface):
                runner_called = False

                def unexpected_runner(
                    cmd: list[str], timeout_s: float
                ) -> prima_monitor_probe.CommandResult:
                    nonlocal runner_called
                    runner_called = True
                    return prima_monitor_probe.CommandResult(returncode=0)

                with mock.patch.object(
                    prima_monitor_probe, "_read_text_no_symlink"
                ) as mock_read:
                    with self.assertRaises(ValueError):
                        prima_monitor_probe._capture_with_tcpdump(
                            bad_iface,  # type: ignore[arg-type]
                            1.0,
                            4,
                            tcpdump_path="/usr/sbin/tcpdump",
                            command_runner=unexpected_runner,
                            sys_net_root=sys_net,
                        )
                mock_read.assert_not_called()
                self.assertFalse(runner_called)

            with self.subTest(entry="af_packet", interface=bad_iface):
                with (
                    mock.patch.object(
                        prima_monitor_probe, "_read_text_no_symlink"
                    ) as mock_read,
                    mock.patch.object(
                        prima_monitor_probe.socket, "socket"
                    ) as mock_socket,
                ):
                    with self.assertRaises(ValueError):
                        prima_monitor_probe._capture_with_af_packet(
                            bad_iface,  # type: ignore[arg-type]
                            1.0,
                            4,
                            sys_net_root=sys_net,
                        )
                mock_read.assert_not_called()
                mock_socket.assert_not_called()

    def test_build_arg_parser_validates_interface_argument(self) -> None:
        parser = prima_monitor_probe.build_arg_parser()

        for bad_iface in (
            "",
            "bad iface",
            ".",
            "..",
            "../evil",
            "/tmp/evil",
            "a/b",
            "a\\b",
            "wlan0\x00x",
            "wlan0\n",
            "-V",
            "a" * 16,
        ):
            with self.subTest(bad_iface=bad_iface):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        parser.parse_args([f"--interface={bad_iface}"])
                self.assertNotEqual(ctx.exception.code, 0)

        for valid_iface in ("wlan0", "wlan0.1", "p2p-dev-wlan0", "mon_0"):
            with self.subTest(valid_iface=valid_iface):
                parsed = parser.parse_args(["--interface", valid_iface])
                self.assertEqual(parsed.interface, valid_iface)

    def test_parse_tcpdump_frame_count_requires_verified_summary(self) -> None:
        self.assertIsNone(
            prima_monitor_probe._parse_tcpdump_frame_count(
                "Warning: diagnostic banner line 1\nInterface initialized\n",
                "",
            )
        )
        self.assertIsNone(
            prima_monitor_probe._parse_tcpdump_frame_count(
                "12:00:00.000001 Beacon (TestAP)\n12:00:00.000002 Probe Request\n",
                "tcpdump: listening on wlan0, link-type IEEE802_11_RADIO\n",
            )
        )
        self.assertIsNone(prima_monitor_probe._parse_tcpdump_frame_count("", ""))
        self.assertEqual(
            prima_monitor_probe._parse_tcpdump_frame_count(
                "diagnostic line\n",
                "0 packets captured\n0 packets received by filter\n",
            ),
            0,
        )
        self.assertEqual(
            prima_monitor_probe._parse_tcpdump_frame_count(
                "",
                "1 packet captured\n1 packet received by filter\n",
            ),
            1,
        )
        self.assertEqual(
            prima_monitor_probe._parse_tcpdump_frame_count(
                "12 packets captured\n",
                "",
            ),
            12,
        )

    def test_capture_with_tcpdump_fails_closed_when_summary_missing(self) -> None:
        sys_net = self.tmpdir / "sys_net_tcpdump_summary"
        (sys_net / "wlan0").mkdir(parents=True)
        (sys_net / "wlan0" / "type").write_text("803\n", encoding="utf-8")

        cases = [
            (
                "timeout_diagnostic_stdout",
                prima_monitor_probe.CommandResult(
                    returncode=124,
                    stdout="diagnostic banner 1\ndiagnostic banner 2\n",
                    stderr="",
                    timed_out=True,
                ),
                None,
                "TCPDUMP_TIMEOUT_NO_SUMMARY",
            ),
            (
                "timeout_multiline_without_summary",
                prima_monitor_probe.CommandResult(
                    returncode=124,
                    stdout="12:00:00.000001 Beacon (TestAP)\n12:00:00.000002 Probe Request\n",
                    stderr="tcpdump: listening on wlan0\n",
                    timed_out=True,
                ),
                None,
                "TCPDUMP_TIMEOUT_NO_SUMMARY",
            ),
            (
                "zero_exit_without_summary",
                prima_monitor_probe.CommandResult(
                    returncode=0,
                    stdout="diagnostic banner 1\ndiagnostic banner 2\n",
                    stderr="",
                    timed_out=False,
                ),
                None,
                "TCPDUMP_SUMMARY_MISSING",
            ),
            (
                "timeout_zero_packets_summary",
                prima_monitor_probe.CommandResult(
                    returncode=0,
                    stdout="diagnostic banner\n",
                    stderr="0 packets captured\n0 packets received by filter\n",
                    timed_out=True,
                ),
                0,
                None,
            ),
            (
                "timeout_valid_summary",
                prima_monitor_probe.CommandResult(
                    returncode=0,
                    stdout="12:00:00.000001 Beacon (TestAP)\n",
                    stderr="9 packets captured\n9 packets received by filter\n",
                    timed_out=True,
                ),
                9,
                None,
            ),
            (
                "zero_exit_valid_summary",
                prima_monitor_probe.CommandResult(
                    returncode=0,
                    stdout="",
                    stderr="3 packets captured\n3 packets received by filter\n",
                    timed_out=False,
                ),
                3,
                None,
            ),
        ]

        for name, result, expected_frames, expected_err in cases:
            with self.subTest(case=name):
                frames, cap_err = prima_monitor_probe._capture_with_tcpdump(
                    "wlan0",
                    0.5,
                    10,
                    tcpdump_path="/usr/sbin/tcpdump",
                    command_runner=lambda _cmd, _t, r=result: r,
                    sys_net_root=sys_net,
                    settle_timeout_s=0.2,
                    settle_poll_s=0.01,
                )
                self.assertEqual(frames, expected_frames)
                self.assertEqual(cap_err, expected_err)

    def test_run_probe_fails_closed_on_missing_tcpdump_summary_and_zero_packets(self) -> None:
        sys_net = self.tmpdir / "sys_net_probe_summary"
        (sys_net / "wlan0").mkdir(parents=True)
        type_file = sys_net / "wlan0" / "type"

        scenarios = [
            (
                "timeout_no_summary",
                prima_monitor_probe.CommandResult(
                    returncode=124,
                    stdout="banner line 1\nbanner line 2\n",
                    stderr="",
                    timed_out=True,
                ),
                "CAPTURE_ERROR:TCPDUMP_TIMEOUT_NO_SUMMARY",
                None,
            ),
            (
                "exit_zero_no_summary",
                prima_monitor_probe.CommandResult(
                    returncode=0,
                    stdout="12:00:00.000001 Beacon (Fake)\n12:00:00.000002 Beacon (Fake2)\n",
                    stderr="",
                    timed_out=False,
                ),
                "CAPTURE_ERROR:TCPDUMP_SUMMARY_MISSING",
                None,
            ),
            (
                "zero_packets_captured",
                prima_monitor_probe.CommandResult(
                    returncode=0,
                    stdout="banner line 1\n",
                    stderr="0 packets captured\n0 packets received by filter\n",
                    timed_out=True,
                ),
                "NO_RADIOTAP_FRAMES_OBSERVED",
                0,
            ),
        ]

        for name, tcpdump_result, expected_reason, expected_frames in scenarios:
            with self.subTest(scenario=name):
                type_file.write_text("803\n", encoding="utf-8")

                def fake_runner(
                    cmd: list[str],
                    _t: float,
                    res: prima_monitor_probe.CommandResult = tcpdump_result,
                ) -> prima_monitor_probe.CommandResult:
                    if cmd[:3] == ["ip", "link", "set"]:
                        return prima_monitor_probe.CommandResult(returncode=0)
                    if cmd[0] == "/usr/sbin/tcpdump":
                        return res
                    return prima_monitor_probe.CommandResult(returncode=1)

                with self._patch_sta_type_transition(type_file):
                    report = prima_monitor_probe.run_probe(
                        env=self.env_on,
                        execute=True,
                        duration_s=0.5,
                        con_mode_path=self.con_mode,
                        usb_state_path=self.usb_state,
                        usb_functions_path=self.usb_functions,
                        sys_net_root=sys_net,
                        command_runner=fake_runner,
                        which_fn=lambda tool: "/usr/sbin/tcpdump" if tool == "tcpdump" else None,
                    )

                self.assertEqual(report["status"], "FAIL", report)
                self.assertEqual(report["reason"], expected_reason, report)
                self.assertEqual(report["radiotap_frames_observed"], expected_frames)
                self.assertEqual(report["con_mode_after"], 0)
                self.assertTrue(report["wifi_recovered"])

    def test_capture_with_tcpdump_live_sigint_flushes_summary_and_sigkill_fallback(self) -> None:
        sys_net = self.tmpdir / "sys_net_live_sigint"
        (sys_net / "wlan0").mkdir(parents=True)
        (sys_net / "wlan0" / "type").write_text("803\n", encoding="utf-8")

        sigint_script = self.tmpdir / "fake_tcpdump_sigint.py"
        sigint_script.write_text(
            f"#!{sys.executable}\n"
            "import signal, sys, time\n"
            "def _on_sigint(_signum, _frame):\n"
            "    sys.stderr.write('4 packets captured\\n4 packets received by filter\\n')\n"
            "    sys.stderr.flush()\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGINT, _on_sigint)\n"
            "sys.stdout.write('diagnostic banner\\n')\n"
            "sys.stdout.flush()\n"
            "while True:\n"
            "    time.sleep(0.05)\n",
            encoding="utf-8",
        )
        os.chmod(sigint_script, 0o755)

        frames, cap_err = prima_monitor_probe._capture_with_tcpdump(
            "wlan0",
            0.25,
            64,
            tcpdump_path=str(sigint_script),
            command_runner=prima_monitor_probe.default_command_runner,
            sys_net_root=sys_net,
            settle_timeout_s=0.2,
            settle_poll_s=0.01,
            sigint_grace_s=1.0,
        )
        self.assertIsNone(cap_err)
        self.assertEqual(frames, 4)

        pid_file = self.tmpdir / "ignore_sigint.pid"
        ignore_script = self.tmpdir / "fake_tcpdump_ignore_sigint.py"
        ignore_script.write_text(
            f"#!{sys.executable}\n"
            "import os, signal, sys, time\n"
            "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
            f"with open({str(pid_file)!r}, 'w', encoding='utf-8') as fh:\n"
            "    fh.write(str(os.getpid()))\n"
            "sys.stdout.write('diagnostic banner 1\\ndiagnostic banner 2\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        os.chmod(ignore_script, 0o755)

        frames_ignored, err_ignored = prima_monitor_probe._capture_with_tcpdump(
            "wlan0",
            0.2,
            64,
            tcpdump_path=str(ignore_script),
            command_runner=prima_monitor_probe.default_command_runner,
            sys_net_root=sys_net,
            settle_timeout_s=0.2,
            settle_poll_s=0.01,
            sigint_grace_s=0.15,
        )
        self.assertIsNone(frames_ignored)
        self.assertEqual(err_ignored, "TCPDUMP_TIMEOUT_NO_SUMMARY")
        self.assertTrue(pid_file.is_file())
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)

    def test_run_tcpdump_with_graceful_sigint_reaps_child_on_probe_interrupted(self) -> None:
        pid_file = self.tmpdir / "interrupt_child.pid"
        sleeper = self.tmpdir / "fake_tcpdump_sleeper.py"
        sleeper.write_text(
            f"#!{sys.executable}\n"
            "import os, time\n"
            f"with open({str(pid_file)!r}, 'w', encoding='utf-8') as fh:\n"
            "    fh.write(str(os.getpid()))\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        os.chmod(sleeper, 0o755)

        def interrupt_on_communicate(self_proc: subprocess.Popen[str], timeout: float | None = None):
            deadline = time.monotonic() + 2.0
            while not pid_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.01)
            raise prima_monitor_probe._ProbeInterrupted(signal.SIGTERM)

        with mock.patch.object(
            subprocess.Popen,
            "communicate",
            new=interrupt_on_communicate,
        ):
            with self.assertRaises(prima_monitor_probe._ProbeInterrupted):
                prima_monitor_probe._run_tcpdump_with_graceful_sigint(
                    [str(sleeper)],
                    timeout_s=2.0,
                    sigint_grace_s=0.2,
                )

        self.assertTrue(pid_file.is_file())
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)

    def test_run_probe_rejects_invalid_max_history_bytes_before_lock_and_side_effects(
        self,
    ) -> None:
        lock_file = self.tmpdir / "invalid_prima_budget.lock"
        report_file = self.tmpdir / "invalid_prima_budget_report.json"
        history_file = self.tmpdir / "invalid_prima_budget_history.jsonl"

        for bad_budget in (100, 0, -1, 511, True, False, 512.5):
            with self.subTest(max_history_bytes=bad_budget):
                with self.assertRaises(ValueError):
                    prima_monitor_probe.run_probe(
                        env=self.env_on,
                        execute=True,
                        con_mode_path=self.con_mode,
                        usb_state_path=self.usb_state,
                        usb_functions_path=self.usb_functions,
                        lock_path=lock_file,
                        report_path=report_file,
                        history_path=history_file,
                        max_history_bytes=bad_budget,  # type: ignore[arg-type]
                    )
                self.assertFalse(lock_file.exists())
                self.assertFalse(report_file.exists())
                self.assertFalse(history_file.exists())
                self.assertEqual(self.con_mode.read_text(encoding="utf-8"), "0\n")

    def test_symlink_history_path_returns_standby_unsafe_symlink_without_writes(self) -> None:
        target = self.tmpdir / "real_prima_history.jsonl"
        target.write_text("", encoding="utf-8")
        sym_history = self.tmpdir / "symlink_prima_history.jsonl"
        os.symlink(target, sym_history)
        dangling_sym = self.tmpdir / "dangling_prima_history.jsonl"
        os.symlink(self.tmpdir / "missing_prima_history.jsonl", dangling_sym)

        for candidate in (sym_history, dangling_sym):
            report_file = self.tmpdir / f"prima_report_{candidate.stem}.json"
            with self.subTest(history_path=candidate):
                report = prima_monitor_probe.run_probe(
                    env=self.env_on,
                    execute=True,
                    con_mode_path=self.con_mode,
                    usb_state_path=self.usb_state,
                    usb_functions_path=self.usb_functions,
                    report_path=report_file,
                    history_path=candidate,
                )
                self.assertEqual(report["status"], kernel_tier1.STATE_STANDBY)
                self.assertEqual(report["reason"], kernel_tier1.REASON_UNSAFE_SYMLINK)
                self.assertEqual(report["failures"], [f"UNSAFE_SYMLINK:{candidate}"])
                self.assertFalse(report_file.exists())
                self.assertEqual(self.con_mode.read_text(encoding="utf-8"), "0\n")

                buf = io.StringIO()
                with mock.patch.dict(os.environ, self.env_on, clear=False):
                    with contextlib.redirect_stdout(buf):
                        rc = prima_monitor_probe.main(
                            [
                                "--con-mode-path",
                                str(self.con_mode),
                                "--usb-state-path",
                                str(self.usb_state),
                                "--usb-functions-path",
                                str(self.usb_functions),
                                "--report-path",
                                str(report_file),
                                "--history-path",
                                str(candidate),
                                "--compact",
                            ]
                        )
                self.assertEqual(rc, 0, buf.getvalue())
                cli_payload = json.loads(buf.getvalue())
                self.assertEqual(cli_payload["status"], kernel_tier1.STATE_STANDBY)
                self.assertEqual(cli_payload["reason"], kernel_tier1.REASON_UNSAFE_SYMLINK)
                self.assertFalse(report_file.exists())

    def test_history_write_error_on_dir_unwritable_and_rotation_symlink_emits_stdout_json(
        self,
    ) -> None:
        # Baseline dry-run omits history_write_error
        ok_history = self.tmpdir / "ok_prima_history.jsonl"
        ok_report = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=False,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            history_path=ok_history,
        )
        self.assertEqual(ok_report["status"], kernel_tier1.STATE_STANDBY)
        self.assertNotIn("history_write_error", ok_report)
        self.assertTrue(ok_history.is_file())

        # Case 1: Directory history_path via Python and CLI
        dir_history = self.tmpdir / "dir_prima_history"
        dir_history.mkdir()
        dir_report = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=False,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            history_path=dir_history,
        )
        self.assertEqual(dir_report["status"], kernel_tier1.STATE_STANDBY)
        self.assertEqual(dir_report["reason"], kernel_tier1.REASON_DRY_RUN)
        self.assertEqual(
            dir_report.get("history_write_error"),
            f"{runtime.EVENT_LOG_NON_REGULAR}:{dir_history}",
        )

        buf_dir = io.StringIO()
        with mock.patch.dict(os.environ, self.env_on, clear=False):
            with contextlib.redirect_stdout(buf_dir):
                rc_dir = prima_monitor_probe.main(
                    [
                        "--con-mode-path",
                        str(self.con_mode),
                        "--usb-state-path",
                        str(self.usb_state),
                        "--usb-functions-path",
                        str(self.usb_functions),
                        "--history-path",
                        str(dir_history),
                        "--compact",
                    ]
                )
        self.assertEqual(rc_dir, 0, buf_dir.getvalue())
        payload_dir = json.loads(buf_dir.getvalue())
        self.assertEqual(payload_dir["status"], kernel_tier1.STATE_STANDBY)
        self.assertEqual(
            payload_dir.get("history_write_error"),
            f"{runtime.EVENT_LOG_NON_REGULAR}:{dir_history}",
        )

        # Case 2: Regular file blocking history parent directory creation
        blocking_file = self.tmpdir / "blocking_prima_history_parent"
        blocking_file.write_text("not a dir\n", encoding="utf-8")
        blocked_history = blocking_file / "prima_history.jsonl"
        buf_blocked = io.StringIO()
        with mock.patch.dict(os.environ, self.env_on, clear=False):
            with contextlib.redirect_stdout(buf_blocked):
                rc_blocked = prima_monitor_probe.main(
                    [
                        "--con-mode-path",
                        str(self.con_mode),
                        "--usb-state-path",
                        str(self.usb_state),
                        "--usb-functions-path",
                        str(self.usb_functions),
                        "--history-path",
                        str(blocked_history),
                        "--compact",
                    ]
                )
        self.assertEqual(rc_blocked, 0, buf_blocked.getvalue())
        payload_blocked = json.loads(buf_blocked.getvalue())
        self.assertEqual(payload_blocked["status"], kernel_tier1.STATE_STANDBY)
        self.assertTrue(
            str(payload_blocked.get("history_write_error", "")).startswith(
                runtime.EVENT_LOG_IO_ERROR_PREFIX
            ),
            payload_blocked,
        )
        self.assertTrue(
            str(payload_blocked.get("history_write_error", "")).endswith(f":{blocked_history}"),
            payload_blocked,
        )

        # Case 3: Read-only 0o555 parent directory when running as non-root
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            ro_dir = self.tmpdir / "ro_prima_history_dir"
            ro_dir.mkdir()
            os.chmod(ro_dir, 0o555)
            try:
                ro_history = ro_dir / "prima_history.jsonl"
                buf_ro = io.StringIO()
                with mock.patch.dict(os.environ, self.env_on, clear=False):
                    with contextlib.redirect_stdout(buf_ro):
                        rc_ro = prima_monitor_probe.main(
                            [
                                "--con-mode-path",
                                str(self.con_mode),
                                "--usb-state-path",
                                str(self.usb_state),
                                "--usb-functions-path",
                                str(self.usb_functions),
                                "--history-path",
                                str(ro_history),
                                "--compact",
                            ]
                        )
            finally:
                os.chmod(ro_dir, 0o700)
            self.assertEqual(rc_ro, 0, buf_ro.getvalue())
            payload_ro = json.loads(buf_ro.getvalue())
            self.assertEqual(payload_ro["status"], kernel_tier1.STATE_STANDBY)
            self.assertEqual(
                payload_ro.get("history_write_error"),
                f"{runtime.EVENT_LOG_IO_ERROR_PREFIX}{errno.EACCES}:{ro_history}",
            )

        # Case 4: Symlinked rotation backup (.1) caught cleanly by try_append
        rot_history = self.tmpdir / "rot_prima_history.jsonl"
        rot_history.write_text('{"pad":"' + ("x" * 400) + '"}\n', encoding="utf-8")
        backup_target = self.tmpdir / "rot_prima_target.jsonl"
        backup_target.write_text("do-not-overwrite\n", encoding="utf-8")
        os.symlink(backup_target, Path(f"{rot_history}.1"))
        rot_report = prima_monitor_probe.run_probe(
            env=self.env_on,
            execute=False,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            history_path=rot_history,
            max_history_bytes=1024,
        )
        self.assertEqual(rot_report["status"], kernel_tier1.STATE_STANDBY)
        self.assertEqual(
            rot_report.get("history_write_error"),
            f"{runtime.EVENT_LOG_UNSAFE_SYMLINK}:{rot_history}",
        )
        self.assertEqual(backup_target.read_text(encoding="utf-8"), "do-not-overwrite\n")


if __name__ == "__main__":
    unittest.main()
