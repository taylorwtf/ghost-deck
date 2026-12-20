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


from http.server import BaseHTTPRequestHandler, HTTPServer
import threading


class _SilentOkHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"OK\n")

    def log_message(self, format: str, *args: object) -> None:
        return


class TestAuditProbeAndIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="kt1_audit_test_"))
        self.runtime_root = self.tmpdir / "lab_runtime"
        self.env_on = {
            kernel_tier1.ENV_OPT_IN: "1",
            runtime.ENV_RUNTIME_ROOT: str(self.runtime_root),
        }
        self._httpd: HTTPServer | None = None
        self._http_thread: threading.Thread | None = None

    def tearDown(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._http_thread is not None:
            self._http_thread.join(timeout=2.0)
            self._http_thread = None
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _start_loopback_http(self) -> int:
        if self._httpd is None:
            self._httpd = HTTPServer(("127.0.0.1", 0), _SilentOkHandler)
            self._http_thread = threading.Thread(
                target=self._httpd.serve_forever, daemon=True
            )
            self._http_thread.start()
        return int(self._httpd.server_address[1])

    def _create_passing_env(self) -> dict[str, object]:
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
        pstore.mkdir(exist_ok=True)

        tracefs = self.tmpdir / "tracing"
        (tracefs / "events").mkdir(parents=True, exist_ok=True)
        (tracefs / "available_tracers").write_text(
            "function_graph function nop\n", encoding="utf-8"
        )

        debugfs_tracing = self.tmpdir / "debugfs_tracing"

        configfs = self.tmpdir / "configfs"
        (configfs / "usb_gadget").mkdir(parents=True, exist_ok=True)

        proc_mounts = self.tmpdir / "proc_mounts"
        proc_mounts.write_text(
            f"pstore {pstore} pstore ro,relatime 0 0\n"
            f"tracefs {tracefs} tracefs ro,relatime 0 0\n"
            f"configfs {configfs} configfs ro,relatime 0 0\n",
            encoding="utf-8",
        )

        pil_status = self.tmpdir / "pil_status"
        pil_status.write_text(
            "status=OK_HEALTHY detail=/firmware/image\n", encoding="utf-8"
        )

        bcb_misc = self.tmpdir / "misc_bcb.bin"
        bcb_misc.write_bytes(b"\x00" * 2048)

        proc_root = self.tmpdir / "proc_root"
        (proc_root / "4321").mkdir(parents=True, exist_ok=True)
        (proc_root / "4321" / "cmdline").write_bytes(
            b"/bin/sh\x00/root/deck/deck_watchdog.sh\x00"
        )

        dev_diag = self.tmpdir / "dev_diag"
        dev_diag.write_bytes(b"")

        sys_mod_nft = self.tmpdir / "sys_module_nf_tables"
        sys_mod_nft.mkdir(exist_ok=True)
        proc_net_nf = self.tmpdir / "proc_net_netfilter"
        proc_net_nf.mkdir(exist_ok=True)

        port = self._start_loopback_http()

        return {
            "config_gz_path": cfg_gz,
            "modules_path": modules,
            "version_path": version,
            "proc_mounts_path": proc_mounts,
            "pstore_dir": pstore,
            "pil_status_path": pil_status,
            "bcb_misc_path": bcb_misc,
            "proc_root": proc_root,
            "dev_diag_path": dev_diag,
            "deck_http_host": "127.0.0.1",
            "deck_http_port": port,
            "tracefs_dir": tracefs,
            "debugfs_tracing_dir": debugfs_tracing,
            "configfs_dir": configfs,
            "sys_module_nf_tables_path": sys_mod_nft,
            "proc_net_netfilter_path": proc_net_nf,
        }

    def test_opt_in_disabled_returns_standby(self) -> None:
        report = audit_probe.run_audit(env={})
        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], kernel_tier1.REASON_OPT_IN_DISABLED)
        self.assertTrue(len(report["unverified_hardware_assumptions"]) >= 4)

    def test_missing_config_gz_returns_standby_zero_mock(self) -> None:
        kwargs = self._create_passing_env()
        kwargs["config_gz_path"] = self.tmpdir / "missing_config.gz"
        report = audit_probe.run_audit(env=self.env_on, **kwargs)
        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], kernel_tier1.REASON_CONFIG_GZ_MISSING)
        self.assertFalse(report["kconfig"]["present"])
        self.assertEqual(report["kconfig"]["required_flags"], {})

    def test_missing_proc_modules_returns_standby_zero_mock(self) -> None:
        kwargs = self._create_passing_env()
        kwargs["modules_path"] = self.tmpdir / "missing_modules"
        report = audit_probe.run_audit(env=self.env_on, **kwargs)
        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], kernel_tier1.REASON_PROC_MODULES_MISSING)
        self.assertFalse(report["modules"]["present"])
        self.assertEqual(report["modules"]["loaded_modules"], [])

    def test_full_passing_audit_writes_report_and_rotating_jsonl(self) -> None:
        kwargs = self._create_passing_env()
        report = audit_probe.run_audit(env=self.env_on, **kwargs)
        self.assertEqual(report["status"], "PASS", report)
        self.assertEqual(report["reason"], "OK")
        self.assertTrue(report["kconfig"]["ok"])
        self.assertEqual(report["modules"]["module_count"], 2)
        self.assertTrue(report["version"]["vermagic_match"])
        self.assertTrue(report["pstore"]["mounted"])
        self.assertTrue(report["pstore"]["clean"])
        for guard_name, guard in report["production_guards"].items():
            self.assertTrue(guard["ok"], f"{guard_name}: {guard}")
        for iface_name, iface in report["tier1_interfaces"].items():
            self.assertTrue(iface["ok"], f"{iface_name}: {iface}")

        latest = self.runtime_root / "kernel_tier1" / "latest_audit.json"
        history = self.runtime_root / "kernel_tier1" / "audit_history.jsonl"
        self.assertTrue(latest.is_file())
        self.assertTrue(history.is_file())
        lines = [json.loads(l) for l in history.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["status"], "PASS")
        self.assertTrue(lines[0]["production_guards_ok"])
        self.assertTrue(lines[0]["tier1_interfaces_ok"])

    def test_pstore_crash_artifact_and_vermagic_mismatch_fail(self) -> None:
        kwargs = self._create_passing_env()
        pstore: Path = kwargs["pstore_dir"]  # type: ignore[assignment]
        version: Path = kwargs["version_path"]  # type: ignore[assignment]
        (pstore / "console-ramoops-0").write_text("Kernel panic - not syncing\n", encoding="utf-8")
        version.write_text("Linux version 4.9.337-other (gcc) #1 SMP\n", encoding="utf-8")

        report = audit_probe.run_audit(env=self.env_on, **kwargs)
        self.assertEqual(report["status"], "FAIL")
        self.assertIn("VERMAGIC_MISMATCH", report["failures"])
        self.assertIn("PSTORE_CRASH_ARTIFACTS:1", report["failures"])

    def test_unmounted_and_missing_pstore_fail_closed(self) -> None:
        kwargs = self._create_passing_env()
        proc_mounts: Path = kwargs["proc_mounts_path"]  # type: ignore[assignment]
        pstore: Path = kwargs["pstore_dir"]  # type: ignore[assignment]

        # 1. Directory exists, but /proc/mounts has no pstore entry
        empty_mounts = self.tmpdir / "empty_mounts"
        empty_mounts.write_text(
            f"tracefs {kwargs['tracefs_dir']} tracefs ro,relatime 0 0\n"
            f"configfs {kwargs['configfs_dir']} configfs ro,relatime 0 0\n",
            encoding="utf-8",
        )
        res = audit_probe.inspect_pstore(pstore, proc_mounts_path=empty_mounts)
        self.assertFalse(res["mounted"])
        self.assertFalse(res["clean"])
        self.assertEqual(res["error"], kernel_tier1.REASON_PSTORE_UNMOUNTED)

        kwargs["proc_mounts_path"] = empty_mounts
        report = audit_probe.run_audit(env=self.env_on, **kwargs)
        self.assertEqual(report["status"], "FAIL")
        self.assertIn(kernel_tier1.REASON_PSTORE_UNMOUNTED, report["failures"])

        # 2. Directory itself does not exist
        missing_pstore = self.tmpdir / "nonexistent_pstore"
        res_missing = audit_probe.inspect_pstore(
            missing_pstore, proc_mounts_path=proc_mounts
        )
        self.assertFalse(res_missing["present"])
        self.assertFalse(res_missing["mounted"])
        self.assertFalse(res_missing["clean"])
        self.assertEqual(res_missing["error"], kernel_tier1.REASON_PSTORE_UNMOUNTED)

    def test_pstore_consume_source_checks_host_archive(self) -> None:
        kwargs = self._create_passing_env()
        archive_dir = self.tmpdir / "pstore_archive"
        archive_dir.mkdir()
        (archive_dir / ".pstore_seq").write_text("1\n", encoding="utf-8")
        (archive_dir / "seq000001_20261220T120000Z_console-ramoops-0").write_text(
            "Kernel panic\n", encoding="utf-8"
        )
        env_consume = dict(self.env_on)
        env_consume["PSTORE_CONSUME_SOURCE"] = "1"
        env_consume["PSTORE_ARCHIVE_DIR"] = str(archive_dir)

        report = audit_probe.run_audit(env=env_consume, **kwargs)
        self.assertEqual(report["status"], "FAIL")
        self.assertFalse(report["pstore"]["clean"])
        self.assertTrue(report["pstore"]["archive_checked"])
        self.assertEqual(report["pstore"]["archive_artifact_count"], 1)
        self.assertIn("PSTORE_ARCHIVE_CRASH_ARTIFACTS:1", report["failures"])

    def test_stock_kernel_without_proc_modules_fails_with_kconfig_error(self) -> None:
        kwargs = self._create_passing_env()
        stock_cfg = self.tmpdir / "stock_config.gz"
        stock_cfg.write_bytes(
            gzip.compress(
                b"# CONFIG_MODULES is not set\n"
                b"# CONFIG_FUNCTION_TRACER is not set\n"
                b"# CONFIG_NF_TABLES is not set\n"
                b"# CONFIG_VETH is not set\n"
                b"# CONFIG_VXLAN is not set\n"
                b"# CONFIG_USB_CONFIGFS is not set\n"
            )
        )
        kwargs["config_gz_path"] = stock_cfg
        kwargs["modules_path"] = self.tmpdir / "missing_modules"

        report = audit_probe.run_audit(env=self.env_on, **kwargs)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "KCONFIG_TIER1_VALIDATION_FAILED")
        self.assertIn("KCONFIG_TIER1_VALIDATION_FAILED", report["failures"])
        self.assertIn("PROC_MODULES_MISSING", report["failures"])

    def test_gate_mode_cli_exit_codes(self) -> None:
        kwargs = self._create_passing_env()
        script = REPO_ROOT / "deck" / "lab" / "kernel_tier1" / "audit_probe.py"
        base_args = [
            sys.executable,
            str(script),
            "--config-gz", str(kwargs["config_gz_path"]),
            "--modules", str(kwargs["modules_path"]),
            "--version", str(kwargs["version_path"]),
            "--proc-mounts", str(kwargs["proc_mounts_path"]),
            "--pstore-dir", str(kwargs["pstore_dir"]),
            "--pil-status", str(kwargs["pil_status_path"]),
            "--bcb-misc", str(kwargs["bcb_misc_path"]),
            "--proc-root", str(kwargs["proc_root"]),
            "--dev-diag", str(kwargs["dev_diag_path"]),
            "--deck-http-host", str(kwargs["deck_http_host"]),
            "--deck-http-port", str(kwargs["deck_http_port"]),
            "--tracefs-dir", str(kwargs["tracefs_dir"]),
            "--debugfs-tracing-dir", str(kwargs["debugfs_tracing_dir"]),
            "--configfs-dir", str(kwargs["configfs_dir"]),
            "--sys-module-nf-tables", str(kwargs["sys_module_nf_tables_path"]),
            "--proc-net-netfilter", str(kwargs["proc_net_netfilter_path"]),
            "--compact",
        ]
        env = dict(os.environ)
        env.update(self.env_on)

        # 1. Full passing audit exits 0
        proc_ok = subprocess.run(
            base_args, capture_output=True, text=True, timeout=15, env=env, check=False
        )
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)

        # 2. Missing /proc/modules exits 1 in default gate mode
        missing_mod_args = list(base_args)
        idx = missing_mod_args.index("--modules") + 1
        missing_mod_args[idx] = str(self.tmpdir / "no_modules")
        proc_mod = subprocess.run(
            missing_mod_args, capture_output=True, text=True, timeout=15, env=env, check=False
        )
        self.assertEqual(proc_mod.returncode, 1, proc_mod.stdout)

        # 3. Missing /proc/modules exits 0 with --allow-standby
        proc_allow = subprocess.run(
            missing_mod_args + ["--allow-standby"],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
            check=False,
        )
        self.assertEqual(proc_allow.returncode, 0, proc_allow.stdout)

        # 4. Missing /proc/config.gz exits 1 in default gate mode
        missing_cfg_args = list(base_args)
        idx = missing_cfg_args.index("--config-gz") + 1
        missing_cfg_args[idx] = str(self.tmpdir / "no_config.gz")
        proc_cfg = subprocess.run(
            missing_cfg_args, capture_output=True, text=True, timeout=15, env=env, check=False
        )
        self.assertEqual(proc_cfg.returncode, 1, proc_cfg.stdout)

    def test_gate2_production_guards_fail_closed_individually(self) -> None:
        # 1. Unhealthy a506_zap PIL
        with self.subTest(guard="a506_zap_pil"):
            kwargs = self._create_passing_env()
            bad_pil = self.tmpdir / "bad_pil_status"
            bad_pil.write_text("status=FAIL_RESTORE detail=missing\n", encoding="utf-8")
            kwargs["pil_status_path"] = bad_pil
            report = audit_probe.run_audit(env=self.env_on, **kwargs)
            self.assertEqual(report["status"], "FAIL")
            self.assertFalse(report["production_guards"]["a506_zap_pil"]["ok"])
            self.assertIn("PIL_A506_ZAP_UNHEALTHY", report["failures"])

        # 2. Dirty misc BCB
        with self.subTest(guard="misc_bcb"):
            kwargs = self._create_passing_env()
            dirty_bcb = self.tmpdir / "dirty_bcb.bin"
            dirty_bcb.write_bytes(b"boot-recovery" + b"\x00" * (2048 - 13))
            kwargs["bcb_misc_path"] = dirty_bcb
            report = audit_probe.run_audit(env=self.env_on, **kwargs)
            self.assertEqual(report["status"], "FAIL")
            self.assertFalse(report["production_guards"]["misc_bcb"]["ok"])
            self.assertEqual(report["production_guards"]["misc_bcb"]["command"], "boot-recovery")
            self.assertIn("BCB_MISC_UNHEALTHY", report["failures"])

        # 3. Missing deck_watchdog.sh process
        with self.subTest(guard="deck_watchdog"):
            kwargs = self._create_passing_env()
            empty_proc = self.tmpdir / "empty_proc"
            empty_proc.mkdir()
            kwargs["proc_root"] = empty_proc
            report = audit_probe.run_audit(env=self.env_on, **kwargs)
            self.assertEqual(report["status"], "FAIL")
            self.assertFalse(report["production_guards"]["deck_watchdog"]["ok"])
            self.assertIn("DECK_WATCHDOG_NOT_RUNNING", report["failures"])

        # 4. Missing /dev/diag
        with self.subTest(guard="dev_diag"):
            kwargs = self._create_passing_env()
            kwargs["dev_diag_path"] = self.tmpdir / "missing_diag"
            report = audit_probe.run_audit(env=self.env_on, **kwargs)
            self.assertEqual(report["status"], "FAIL")
            self.assertFalse(report["production_guards"]["dev_diag"]["ok"])
            self.assertIn("DEV_DIAG_MISSING", report["failures"])

        # 5. Unresponsive :8400
        with self.subTest(guard="deck_http_8400"):
            kwargs = self._create_passing_env()
            kwargs["deck_http_port"] = 1
            kwargs["deck_http_timeout"] = 0.2
            report = audit_probe.run_audit(env=self.env_on, **kwargs)
            self.assertEqual(report["status"], "FAIL")
            self.assertFalse(report["production_guards"]["deck_http_8400"]["ok"])
            self.assertIn("DECK_HTTP_8400_UNRESPONSIVE", report["failures"])

    def test_live_tier1_interfaces_fail_closed_individually(self) -> None:
        # 1. ftrace missing
        with self.subTest(interface="ftrace"):
            kwargs = self._create_passing_env()
            kwargs["tracefs_dir"] = self.tmpdir / "missing_tracefs"
            kwargs["debugfs_tracing_dir"] = self.tmpdir / "missing_debugfs"
            report = audit_probe.run_audit(env=self.env_on, **kwargs)
            self.assertEqual(report["status"], "FAIL")
            self.assertFalse(report["tier1_interfaces"]["ftrace"]["ok"])
            self.assertIn("TIER1_FTRACE_UNAVAILABLE", report["failures"])

        # 2. nf_tables unavailable
        with self.subTest(interface="nf_tables"):
            kwargs = self._create_passing_env()
            kwargs["sys_module_nf_tables_path"] = self.tmpdir / "missing_sys_nft"
            kwargs["proc_net_netfilter_path"] = self.tmpdir / "missing_proc_nf"
            report = audit_probe.run_audit(env=self.env_on, **kwargs)
            self.assertEqual(report["status"], "FAIL")
            self.assertFalse(report["tier1_interfaces"]["nf_tables"]["ok"])
            self.assertIn("TIER1_NF_TABLES_UNAVAILABLE", report["failures"])

        # 3. configfs unmounted
        with self.subTest(interface="configfs"):
            kwargs = self._create_passing_env()
            no_cfgfs_mounts = self.tmpdir / "mounts_no_configfs"
            no_cfgfs_mounts.write_text(
                f"pstore {kwargs['pstore_dir']} pstore ro,relatime 0 0\n"
                f"tracefs {kwargs['tracefs_dir']} tracefs ro,relatime 0 0\n",
                encoding="utf-8",
            )
            kwargs["proc_mounts_path"] = no_cfgfs_mounts
            report = audit_probe.run_audit(env=self.env_on, **kwargs)
            self.assertEqual(report["status"], "FAIL")
            self.assertFalse(report["tier1_interfaces"]["configfs"]["ok"])
            self.assertIn("TIER1_CONFIGFS_UNMOUNTED", report["failures"])

    def test_non_loopback_http_host_is_refused(self) -> None:
        res = audit_probe.inspect_deck_http(host="8.8.8.8", port=8400)
        self.assertFalse(res["ok"])
        self.assertIn("NON_LOOPBACK_HOST_REFUSED", str(res["error"]))

    def test_lock_contention_returns_standby(self) -> None:
        kwargs = self._create_passing_env()
        lock_path = self.runtime_root / "kernel_tier1" / "audit_probe.lock"
        with runtime.LabInstanceLock(lock_path):
            report = audit_probe.run_audit(env=self.env_on, **kwargs)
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
