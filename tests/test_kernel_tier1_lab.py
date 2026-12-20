#!/usr/bin/env python3
"""Unit tests for deck/lab/kernel_tier1 (Kconfig validator, DTB verifier, audit probe)."""

from __future__ import annotations

import gzip
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab import kernel_tier1, runtime
from deck.lab.kernel_tier1 import audit_probe, dtb_verify, kconfig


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
        for flag in kernel_tier1.REQUIRED_TIER1_FLAGS:
            self.assertEqual(res["required_flags"][flag], "y")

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


if __name__ == "__main__":
    unittest.main()
