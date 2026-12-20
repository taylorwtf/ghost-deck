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
from deck.lab.kernel_tier1 import (
    audit_probe,
    dtb_verify,
    kconfig,
    modinfo,
    module_lifecycle,
)


def make_synthetic_elf64_ko(
    mod_name: str = "ftdi_sio",
    vermagic: str = f"{kernel_tier1.EXPECTED_KERNEL_RELEASE} SMP preempt mod_unload modversions aarch64",
) -> bytes:
    """Build a minimal valid 64-bit little-endian ELF object with a .modinfo section."""
    shstrtab = b"\x00.shstrtab\x00.modinfo\x00"
    modinfo_sec = (
        f"vermagic={vermagic}\x00name={mod_name}\x00license=GPL\x00".encode("utf-8")
    )
    ehdr_size = 64
    shstrtab_off = ehdr_size
    modinfo_off = shstrtab_off + len(shstrtab)
    shoff = modinfo_off + len(modinfo_sec)
    e_ident = b"\x7fELF\x02\x01\x01" + b"\x00" * 9
    ehdr = e_ident + struct.pack(
        "<HHIQQQIHHHHHH",
        1,  # ET_REL
        183,  # EM_AARCH64
        1,  # EV_CURRENT
        0,
        0,
        shoff,
        0,
        ehdr_size,
        0,
        0,
        64,
        3,  # e_shnum
        1,  # e_shstrndx
    )
    sh_null = struct.pack("<IIQQQQIIQQ", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    sh_str = struct.pack(
        "<IIQQQQIIQQ", 1, 3, 0, 0, shstrtab_off, len(shstrtab), 0, 0, 1, 0
    )
    sh_mod = struct.pack(
        "<IIQQQQIIQQ", 11, 1, 0, 0, modinfo_off, len(modinfo_sec), 0, 0, 1, 0
    )
    return ehdr + shstrtab + modinfo_sec + sh_null + sh_str + sh_mod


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
        self.assertEqual(res["missing_or_disabled_modules"], [])
        self.assertEqual(res["forbidden_enabled"], [])
        self.assertEqual(res["malformed_lines"], [])
        for flag in kernel_tier1.REQUIRED_TIER1_FLAGS:
            self.assertEqual(res["required_flags"][flag], "y")
        for flag in kernel_tier1.REQUIRED_TIER1_MODULE_FLAGS:
            self.assertEqual(res["required_module_flags"][flag], "m")

    def test_missing_or_wrong_module_flag_fails(self) -> None:
        base = kernel_tier1.DEFAULT_FRAGMENT_PATH.read_text(encoding="utf-8")
        # Built-in (=y) instead of loadable (=m) must fail
        frag_y = self.tmpdir / "wrong_builtin.fragment"
        frag_y.write_text(
            base.replace("CONFIG_USB_SERIAL_FTDI_SIO=m", "CONFIG_USB_SERIAL_FTDI_SIO=y"),
            encoding="utf-8",
        )
        res_y = kconfig.validate_kconfig_file(frag_y)
        self.assertFalse(res_y["ok"])
        self.assertIn("CONFIG_USB_SERIAL_FTDI_SIO=y", res_y["missing_or_disabled_modules"])

        # Disabled module driver must fail
        frag_n = self.tmpdir / "missing_rf.fragment"
        frag_n.write_text(
            base.replace("CONFIG_ATH9K_HTC=m", "# CONFIG_ATH9K_HTC is not set"),
            encoding="utf-8",
        )
        res_n = kconfig.validate_kconfig_file(frag_n)
        self.assertFalse(res_n["ok"])
        self.assertIn("CONFIG_ATH9K_HTC=n", res_n["missing_or_disabled_modules"])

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
            REPO_ROOT / "deck" / "lab" / "kernel_tier1" / "modinfo.py",
            REPO_ROOT / "deck" / "lab" / "kernel_tier1" / "module_lifecycle.py",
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


class TestModinfoAndModuleLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="kt1_modlife_test_"))
        self.runtime_root = self.tmpdir / "lab_runtime"
        self.env_on = {
            kernel_tier1.ENV_OPT_IN: "1",
            runtime.ENV_RUNTIME_ROOT: str(self.runtime_root),
        }
        self.stage_dir = self.tmpdir / "modules_stage"
        self.stage_dir.mkdir()
        self.ko_path = (
            self.stage_dir
            / "lib"
            / "modules"
            / kernel_tier1.EXPECTED_KERNEL_RELEASE
            / "kernel"
            / "drivers"
            / "usb"
            / "serial"
            / "ftdi_sio.ko"
        )
        self.ko_path.parent.mkdir(parents=True, exist_ok=True)
        self.ko_bytes = make_synthetic_elf64_ko("ftdi_sio")
        self.ko_path.write_bytes(self.ko_bytes)

        self.ko_info = modinfo.inspect_ko_file(
            self.ko_path, rel_base=self.stage_dir
        )
        self.sha256_manifest = self.stage_dir / "modules.sha256"
        self.sha256_manifest.write_text(
            f"{self.ko_info['sha256']}  {self.ko_info['rel_path']}\n",
            encoding="utf-8",
        )

        self.modules_file = self.tmpdir / "proc_modules"
        self.modules_file.write_text(
            "wlan 4194304 0 - Live 0xffffffbffc000000\n",
            encoding="utf-8",
        )
        self.version_file = self.tmpdir / "proc_version"
        self.version_file.write_text(
            f"Linux version {kernel_tier1.EXPECTED_KERNEL_RELEASE} "
            "(builder@deathstar) (gcc version 14.2.0) #1 SMP PREEMPT\n",
            encoding="utf-8",
        )
        self.pstore_dir = self.tmpdir / "pstore"
        self.pstore_dir.mkdir()

        # Simulated insmod/rmmod scripts that mutate self.modules_file
        self.mock_bin = self.tmpdir / "mock_bin"
        self.mock_bin.mkdir()
        self.calls_log = self.tmpdir / "mod_calls.log"
        self.insmod_bin = self.mock_bin / "mock_insmod"
        self.insmod_bin.write_text(
            "#!/bin/sh\n"
            f'printf "insmod %s\\n" "$*" >> "{self.calls_log}"\n'
            'if [ "${MOCK_INSMOD_RC:-0}" -ne 0 ]; then exit "${MOCK_INSMOD_RC}"; fi\n'
            f'printf "ftdi_sio 45056 0 - Live 0xffffffbffc400000\\n" >> "{self.modules_file}"\n'
            "exit 0\n",
            encoding="utf-8",
        )
        self.rmmod_bin = self.mock_bin / "mock_rmmod"
        self.rmmod_bin.write_text(
            "#!/bin/sh\n"
            f'printf "rmmod %s\\n" "$*" >> "{self.calls_log}"\n'
            'if [ "${MOCK_RMMOD_RC:-0}" -ne 0 ]; then exit "${MOCK_RMMOD_RC}"; fi\n'
            f'grep -v "^$1 " "{self.modules_file}" > "{self.modules_file}.tmp" || true\n'
            f'mv "{self.modules_file}.tmp" "{self.modules_file}"\n'
            "exit 0\n",
            encoding="utf-8",
        )
        os.chmod(self.insmod_bin, 0o755)
        os.chmod(self.rmmod_bin, 0o755)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_modinfo_valid_bad_vermagic_non_elf_and_symlink(self) -> None:
        self.assertTrue(self.ko_info["ok"])
        self.assertTrue(self.ko_info["vermagic_match"])
        self.assertEqual(
            self.ko_info["vermagic_release"], kernel_tier1.EXPECTED_KERNEL_RELEASE
        )
        self.assertEqual(self.ko_info["module_name"], "ftdi_sio")

        bad_ko = self.tmpdir / "bad_vermagic.ko"
        bad_ko.write_bytes(make_synthetic_elf64_ko("ftdi_sio", "4.9.337-other SMP"))
        res_bad = modinfo.inspect_ko_file(bad_ko)
        self.assertFalse(res_bad["ok"])
        self.assertFalse(res_bad["vermagic_match"])
        self.assertIn("VERMAGIC_MISMATCH", str(res_bad["error"]))

        non_elf = self.tmpdir / "garbage.ko"
        non_elf.write_bytes(b"NOT_AN_ELF_FILE")
        res_non_elf = modinfo.inspect_ko_file(non_elf)
        self.assertFalse(res_non_elf["ok"])
        self.assertEqual(res_non_elf["error"], "NOT_ELF")

        sym_ko = self.tmpdir / "sym.ko"
        os.symlink(self.ko_path, sym_ko)
        res_sym = modinfo.inspect_ko_file(sym_ko)
        self.assertFalse(res_sym["ok"])
        self.assertIn("UNSAFE_SYMLINK", str(res_sym["error"]))

    def test_lifecycle_standby_when_opt_in_disabled_or_inputs_missing(self) -> None:
        res_off = module_lifecycle.run_module_lifecycle(ko_path=self.ko_path, env={})
        self.assertEqual(res_off["status"], kernel_tier1.STATE_STANDBY)
        self.assertEqual(res_off["reason"], kernel_tier1.REASON_OPT_IN_DISABLED)

        res_no_ko = module_lifecycle.run_module_lifecycle(
            ko_path=self.tmpdir / "missing.ko",
            env=self.env_on,
            manifest_path=self.sha256_manifest,
            modules_path=self.modules_file,
            version_path=self.version_file,
            pstore_dir=self.pstore_dir,
        )
        self.assertEqual(res_no_ko["status"], kernel_tier1.STATE_STANDBY)
        self.assertEqual(res_no_ko["reason"], kernel_tier1.REASON_STAGED_MODULES_MISSING)

        res_no_proc = module_lifecycle.run_module_lifecycle(
            ko_path=self.ko_path,
            env=self.env_on,
            manifest_path=self.sha256_manifest,
            modules_path=self.tmpdir / "missing_proc_modules",
            version_path=self.version_file,
            pstore_dir=self.pstore_dir,
        )
        self.assertEqual(res_no_proc["status"], kernel_tier1.STATE_STANDBY)
        self.assertEqual(res_no_proc["reason"], kernel_tier1.REASON_PROC_MODULES_MISSING)

        res_no_tool = module_lifecycle.run_module_lifecycle(
            ko_path=self.ko_path,
            env=self.env_on,
            manifest_path=self.sha256_manifest,
            modules_path=self.modules_file,
            version_path=self.version_file,
            pstore_dir=self.pstore_dir,
            insmod_bin=str(self.tmpdir / "nonexistent_insmod"),
            rmmod_bin=str(self.rmmod_bin),
        )
        self.assertEqual(res_no_tool["status"], kernel_tier1.STATE_STANDBY)
        self.assertEqual(res_no_tool["reason"], kernel_tier1.REASON_TOOL_MISSING)

    def test_lifecycle_dry_run_verifies_without_invoking_insmod(self) -> None:
        report = module_lifecycle.run_module_lifecycle(
            ko_path=self.ko_path,
            env=self.env_on,
            manifest_path=self.sha256_manifest,
            dry_run=True,
            modules_path=self.modules_file,
            version_path=self.version_file,
            pstore_dir=self.pstore_dir,
            insmod_bin=str(self.insmod_bin),
            rmmod_bin=str(self.rmmod_bin),
        )
        self.assertEqual(report["status"], kernel_tier1.STATE_DRY_RUN_PASS, report)
        self.assertTrue(report["checksum"]["match"])
        self.assertTrue(report["modinfo"]["vermagic_match"])
        self.assertFalse(self.calls_log.exists())

    def test_lifecycle_checksum_mismatch_aborts_before_insmod(self) -> None:
        report = module_lifecycle.run_module_lifecycle(
            ko_path=self.ko_path,
            env=self.env_on,
            expected_sha256="0" * 64,
            modules_path=self.modules_file,
            version_path=self.version_file,
            pstore_dir=self.pstore_dir,
            insmod_bin=str(self.insmod_bin),
            rmmod_bin=str(self.rmmod_bin),
        )
        self.assertEqual(report["status"], kernel_tier1.STATE_FAIL)
        self.assertIn("CHECKSUM_MISMATCH", report["failures"])
        self.assertIsNone(report["insmod"])
        self.assertFalse(self.calls_log.exists())

    def test_lifecycle_vermagic_mismatch_aborts_before_insmod(self) -> None:
        bad_ko = self.tmpdir / "wrong_vermagic.ko"
        bad_ko.write_bytes(make_synthetic_elf64_ko("ftdi_sio", "4.9.337-other SMP"))
        bad_info = modinfo.inspect_ko_file(bad_ko)

        report = module_lifecycle.run_module_lifecycle(
            ko_path=bad_ko,
            env=self.env_on,
            expected_sha256=bad_info["sha256"],
            modules_path=self.modules_file,
            version_path=self.version_file,
            pstore_dir=self.pstore_dir,
            insmod_bin=str(self.insmod_bin),
            rmmod_bin=str(self.rmmod_bin),
        )
        self.assertEqual(report["status"], kernel_tier1.STATE_FAIL)
        self.assertTrue(any("VERMAGIC_MISMATCH" in f for f in report["failures"]))
        self.assertIsNone(report["insmod"])
        self.assertFalse(self.calls_log.exists())

    def test_lifecycle_simulated_insmod_rmmod_pass_and_writes_history(self) -> None:
        report = module_lifecycle.run_module_lifecycle(
            ko_path=self.ko_path,
            env=self.env_on,
            manifest_path=self.sha256_manifest,
            modules_path=self.modules_file,
            version_path=self.version_file,
            pstore_dir=self.pstore_dir,
            insmod_bin=str(self.insmod_bin),
            rmmod_bin=str(self.rmmod_bin),
        )
        self.assertEqual(report["status"], kernel_tier1.STATE_PASS, report)
        self.assertEqual(report["reason"], "OK")
        self.assertTrue(report["transitions"]["loaded_after_insmod"])
        self.assertTrue(report["transitions"]["unloaded_after_rmmod"])
        self.assertTrue(report["pstore"]["clean"])
        self.assertEqual(report["pstore"]["new_artifacts"], [])

        calls = self.calls_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0].startswith("insmod "))
        self.assertEqual(calls[1], "rmmod ftdi_sio")

        latest = self.runtime_root / "kernel_tier1" / "latest_module_lifecycle.json"
        history = (
            self.runtime_root / "kernel_tier1" / "module_lifecycle_history.jsonl"
        )
        self.assertTrue(latest.is_file())
        self.assertTrue(history.is_file())
        entries = [
            json.loads(line)
            for line in history.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["status"], "PASS")
        self.assertEqual(entries[0]["module_name"], "ftdi_sio")

    def test_lifecycle_symlink_refused(self) -> None:
        sym_ko = self.tmpdir / "sym_ftdi.ko"
        os.symlink(self.ko_path, sym_ko)
        report = module_lifecycle.run_module_lifecycle(
            ko_path=sym_ko,
            env=self.env_on,
            manifest_path=self.sha256_manifest,
            dry_run=True,
            modules_path=self.modules_file,
            version_path=self.version_file,
            pstore_dir=self.pstore_dir,
        )
        self.assertEqual(report["status"], kernel_tier1.STATE_STANDBY)
        self.assertEqual(report["reason"], kernel_tier1.REASON_UNSAFE_SYMLINK)


if __name__ == "__main__":
    unittest.main()
