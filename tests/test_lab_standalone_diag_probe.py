#!/usr/bin/env python3
"""Unit and integration tests for deck/lab/standalone_diag_probe.py."""

import fcntl
import importlib
import json
import os
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAB_DIR = os.path.join(REPO_ROOT, "deck", "lab")
sys.path.insert(0, LAB_DIR)

import standalone_diag_probe as probe_mod  # noqa: E402


def _make_dlf_record(log_code: int, payload: bytes, qc_ts: int = 0x123456789ABCDEF0) -> bytes:
    """Build a valid 12-byte-header Qualcomm DLF record."""
    length = 12 + len(payload)
    return struct.pack("<HHQ", length, log_code, qc_ts) + payload


def _make_phy_rssi_payload(rssi_dbm: int) -> bytes:
    """Build a 0xB112 payload with signed int8 RSSI at offset 17."""
    buf = bytearray(32)
    buf[probe_mod.PHY_RSSI_OFFSET] = rssi_dbm & 0xFF
    return bytes(buf)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class TestStandaloneDiagProbe(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_lab_test_")
        self.lockfile = os.path.join(self.tmpdir, "diag_lab.lock")
        self.report_path = os.path.join(self.tmpdir, "diag_lab_report.json")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.diag_path = os.path.join(self.tmpdir, "fake_diag")
        self.proc_root = os.path.join(self.tmpdir, "fake_proc")
        self.bridge_dst = os.path.join(self.tmpdir, "adb_bridge_lab")
        os.makedirs(self.proc_root, exist_ok=True)
        with open(self.diag_path, "wb") as fh:
            fh.write(b"")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _base_config(self, **overrides):
        kwargs = dict(
            diag_path=self.diag_path,
            lockfile=self.lockfile,
            report_path=self.report_path,
            bridge_dst=self.bridge_dst,
            ring_dir=self.ring_dir,
            ring_cap_bytes=probe_mod.DEFAULT_RING_CAP_BYTES,
            capture_seconds=1.0,
            bridge_ready_timeout=3.0,
            info_timeout=5.0,
            efs_timeout=5.0,
            enable_iptables_guard=False,
            proc_root=self.proc_root,
        )
        kwargs.update(overrides)
        return probe_mod.ProbeConfig(**kwargs)

    def test_opt_in_flag_required_returns_standby_zero_synthetic(self):
        cfg = self._base_config()
        for env in ({}, {probe_mod.ENV_OPT_IN: "0"}, {probe_mod.ENV_OPT_IN: "true"}):
            runner = probe_mod.StandaloneDiagProbe(cfg, env=env)
            code, report = runner.run()
            self.assertEqual(code, 0)
            self.assertEqual(report["status"], "STANDBY")
            self.assertEqual(report["reason"], "OPT_IN_REQUIRED")
            self.assertEqual(report["synthetic_frames"], 0)
            self.assertEqual(report["frames"]["rrc_mib_0xb0c0"], 0)
            self.assertEqual(report["frames"]["phy_rssi_0xb112"], 0)
            self.assertFalse(os.path.exists(self.bridge_dst))
            self.assertTrue(report["unverified_hardware_assumptions"])
            self.assertEqual(
                report["graduation_criteria"]["min_untethered_capture_minutes"], 30
            )
            self.assertEqual(report["graduation_criteria"]["max_rss_mb"], 350)
            self.assertTrue(
                report["graduation_criteria"]["require_loopback_bind_patch"]
            )
            self.assertTrue(
                report["graduation_criteria"]["require_cold_reboot_soak_test"]
            )

    def test_lockfile_contention_returns_standby_zero_synthetic(self):
        with open(self.lockfile, "wb") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                cfg = self._base_config()
                runner = probe_mod.StandaloneDiagProbe(
                    cfg, env={probe_mod.ENV_OPT_IN: "1"}
                )
                code, report = runner.run()
            finally:
                fcntl.flock(held.fileno(), fcntl.LOCK_UN)

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], "LOCKFILE_CONTENDED")
        self.assertEqual(report["synthetic_frames"], 0)
        self.assertEqual(report["frames"]["rrc_mib_0xb0c0"], 0)
        self.assertEqual(report["frames"]["phy_rssi_0xb112"], 0)
        self.assertFalse(os.path.exists(self.bridge_dst))

    def test_lte_watch_active_returns_standby_zero_synthetic(self):
        fake_pid_dir = os.path.join(self.proc_root, "99991")
        os.makedirs(fake_pid_dir, exist_ok=True)
        with open(os.path.join(fake_pid_dir, "cmdline"), "wb") as fh:
            fh.write(b"/usr/bin/python3\0-u\0/root/deck/lte/lte_watch.py\0")

        cfg = self._base_config()
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        code, report = runner.run()

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], "LTE_WATCH_ACTIVE")
        self.assertEqual(report["conflict_pids"], [99991])
        self.assertEqual(report["synthetic_frames"], 0)
        self.assertFalse(os.path.exists(self.bridge_dst))

    def test_diag_fd_holder_returns_standby_diag_busy(self):
        fake_fd_dir = os.path.join(self.proc_root, "99992", "fd")
        os.makedirs(fake_fd_dir, exist_ok=True)
        os.symlink(self.diag_path, os.path.join(fake_fd_dir, "3"))

        cfg = self._base_config()
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        code, report = runner.run()

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], "DIAG_BUSY")
        self.assertEqual(report["conflict_pids"], [99992])
        self.assertEqual(report["synthetic_frames"], 0)

    def test_missing_diag_device_returns_standby(self):
        missing_diag = os.path.join(self.tmpdir, "no_such_diag")
        cfg = self._base_config(diag_path=missing_diag)
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        code, report = runner.run()

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], "DIAG_MISSING")
        self.assertEqual(report["synthetic_frames"], 0)

    def test_stage_vendored_adb_bridge_sets_0700_and_rejects_symlink(self):
        vendored = probe_mod.DEFAULT_BRIDGE_SRC
        self.assertTrue(os.path.isfile(vendored), "Vendored adb_bridge binary must exist")

        staged = probe_mod.stage_adb_bridge(vendored, self.bridge_dst)
        self.assertEqual(staged, self.bridge_dst)
        mode = stat.S_IMODE(os.stat(staged).st_mode)
        self.assertEqual(mode, 0o700)
        with open(vendored, "rb") as src_fh, open(staged, "rb") as dst_fh:
            self.assertEqual(src_fh.read(), dst_fh.read())

        sym_dst = os.path.join(self.tmpdir, "sym_bridge")
        os.symlink(self.bridge_dst, sym_dst)
        with self.assertRaises(PermissionError):
            probe_mod.stage_adb_bridge(vendored, sym_dst)

    def test_default_bridge_dst_is_root_only_under_edge_core(self):
        dst = probe_mod.DEFAULT_BRIDGE_DST
        self.assertTrue(
            dst.startswith("/data/adb/edge-core/"),
            f"Expected DEFAULT_BRIDGE_DST under /data/adb/edge-core/, got {dst}",
        )
        self.assertFalse(dst.startswith("/data/local/tmp"))
        self.assertFalse(dst.startswith("/tmp"))

    def test_stage_adb_bridge_rejects_writable_and_symlink_directories(self):
        vendored = probe_mod.DEFAULT_BRIDGE_SRC

        for bad_mode in (0o770, 0o775, 0o777):
            bad_dir = os.path.join(self.tmpdir, f"bad_dir_{oct(bad_mode)}")
            os.mkdir(bad_dir, 0o700)
            os.chmod(bad_dir, bad_mode)
            with self.assertRaises(PermissionError, msg=f"mode={oct(bad_mode)}"):
                probe_mod.stage_adb_bridge(vendored, os.path.join(bad_dir, "adb_bridge_lab"))

        # World-writable ancestor containing a 0700 child must also be rejected.
        writable_parent = os.path.join(self.tmpdir, "writable_parent")
        os.mkdir(writable_parent, 0o700)
        os.chmod(writable_parent, 0o777)
        safe_child = os.path.join(writable_parent, "safe_child")
        os.mkdir(safe_child, 0o700)
        with self.assertRaises(PermissionError):
            probe_mod.stage_adb_bridge(vendored, os.path.join(safe_child, "adb_bridge_lab"))

        # Symlink staging directory and symlink ancestor must be rejected.
        real_dir = os.path.join(self.tmpdir, "real_dir")
        os.mkdir(real_dir, 0o700)
        sym_dir = os.path.join(self.tmpdir, "sym_dir")
        os.symlink(real_dir, sym_dir)
        with self.assertRaises(PermissionError):
            probe_mod.stage_adb_bridge(vendored, os.path.join(sym_dir, "adb_bridge_lab"))
        with self.assertRaises(PermissionError):
            probe_mod.stage_adb_bridge(
                vendored, os.path.join(sym_dir, "nested", "adb_bridge_lab")
            )

        # Staging directly into /tmp (1777) must be rejected.
        if os.path.isdir("/tmp"):
            with self.assertRaises(PermissionError):
                probe_mod.stage_adb_bridge(
                    vendored, "/tmp/adb_bridge_lab_should_not_exist"
                )

        # Missing nested directories under a trusted parent are created with 0700.
        nested_dir = os.path.join(self.tmpdir, "nested_a", "nested_b")
        nested_dst = os.path.join(nested_dir, "adb_bridge_lab")
        staged = probe_mod.stage_adb_bridge(vendored, nested_dst)
        self.assertEqual(staged, nested_dst)
        self.assertEqual(stat.S_IMODE(os.lstat(nested_dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.lstat(staged).st_mode), 0o700)

    def test_verify_staged_binary_checks_regular_file_owner_and_mode(self):
        staged = probe_mod.stage_adb_bridge(probe_mod.DEFAULT_BRIDGE_SRC, self.bridge_dst)
        probe_mod._verify_staged_binary(staged)

        # Reject non-0700 permissions.
        os.chmod(staged, 0o755)
        with self.assertRaises(PermissionError):
            probe_mod._verify_staged_binary(staged)
        os.chmod(staged, 0o700)

        # Reject symlink.
        sym_path = os.path.join(self.tmpdir, "sym_staged")
        os.symlink(staged, sym_path)
        with self.assertRaises(PermissionError):
            probe_mod._verify_staged_binary(sym_path)

        # Reject directory.
        with self.assertRaises(PermissionError):
            probe_mod._verify_staged_binary(self.tmpdir)

    def test_run_installs_iptables_guard_before_staging_and_rejects_untrusted_dir(self):
        canary_out = os.path.join(self.tmpdir, "canary.out")
        mock_bridge = os.path.join(self.tmpdir, "mock_bridge_untrusted.sh")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write(f"#!/bin/sh\necho EXECUTED > {canary_out}\n")
        os.chmod(mock_bridge, 0o700)

        bad_stage_dir = os.path.join(self.tmpdir, "world_writable_stage")
        os.mkdir(bad_stage_dir, 0o700)
        os.chmod(bad_stage_dir, 0o777)

        call_order = []
        orig_stage = probe_mod.stage_adb_bridge

        def _tracking_stage(src, dst):
            call_order.append("stage")
            return orig_stage(src, dst)

        cfg = self._base_config(
            bridge_src=mock_bridge,
            bridge_dst=os.path.join(bad_stage_dir, "adb_bridge_lab"),
            enable_iptables_guard=True,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        orig_install = runner._iptables_guard.install
        orig_remove = runner._iptables_guard.remove

        def _tracking_install():
            call_order.append("iptables_install")
            return True

        def _tracking_remove():
            call_order.append("iptables_remove")
            return orig_remove()

        runner._iptables_guard.install = _tracking_install
        runner._iptables_guard.remove = _tracking_remove
        probe_mod.stage_adb_bridge = _tracking_stage
        try:
            with self.assertRaises(PermissionError):
                runner.run()
        finally:
            probe_mod.stage_adb_bridge = orig_stage
            runner._iptables_guard.install = orig_install
            runner._iptables_guard.remove = orig_remove

        self.assertEqual(call_order, ["iptables_install", "stage", "iptables_remove"])
        self.assertFalse(os.path.exists(canary_out))

    def test_ring_size_capping_trims_oldest_files(self):
        self.assertEqual(probe_mod.DEFAULT_RING_CAP_BYTES, 50 * 1024 * 1024)
        os.makedirs(self.ring_dir, exist_ok=True)
        files = []
        base_time = time.time() - 100
        for idx in range(5):
            path = os.path.join(self.ring_dir, f"lab_cap_00{idx}.dlf")
            with open(path, "wb") as fh:
                fh.write(b"X" * 1024)
            os.utime(path, (base_time + idx, base_time + idx))
            files.append(path)

        removed = probe_mod.trim_ring(self.ring_dir, cap_bytes=2500)
        self.assertEqual(removed, 3)
        self.assertLessEqual(probe_mod.ring_size_bytes(self.ring_dir), 2500)
        remaining = sorted(os.listdir(self.ring_dir))
        self.assertEqual(remaining, ["lab_cap_003.dlf", "lab_cap_004.dlf"])

    def test_dms_info_and_dlf_real_signal_verification(self):
        ok = probe_mod.verify_dms_info_output(
            "Build ID: MSM8953 / MPSS.TA.2.3.c1-00263-8953_GEN_PACK"
        )
        self.assertTrue(ok["verified"])
        self.assertTrue(ok["msm8953_present"])
        self.assertTrue(ok["mpss_present"])

        missing_mpss = probe_mod.verify_dms_info_output("Build ID: MSM8953 only")
        self.assertFalse(missing_mpss["verified"])

        os.makedirs(self.ring_dir, exist_ok=True)
        dlf_path = os.path.join(self.ring_dir, "sample.dlf")
        with open(dlf_path, "wb") as fh:
            fh.write(_make_dlf_record(probe_mod.LOG_LTE_RRC_OTA, b"\x01\x02\x03\x04"))
            fh.write(_make_dlf_record(probe_mod.LOG_LTE_RRC_OTA, b"\x05\x06\x07\x08"))
            fh.write(
                _make_dlf_record(
                    probe_mod.LOG_PHY_SERVING_RSSI, _make_phy_rssi_payload(-87)
                )
            )
            fh.write(
                _make_dlf_record(
                    probe_mod.LOG_PHY_SERVING_RSSI, _make_phy_rssi_payload(-102)
                )
            )

        stats = probe_mod.inspect_ring_dlfs(self.ring_dir)
        self.assertEqual(stats["rrc_mib_0xb0c0"], 2)
        self.assertEqual(stats["phy_rssi_0xb112"], 2)
        self.assertEqual(stats["phy_rssi_dbm_min"], -102)
        self.assertEqual(stats["phy_rssi_dbm_max"], -87)

        # Empty DLF must report zero frames (never fabricated).
        empty_dir = os.path.join(self.tmpdir, "empty_ring")
        os.makedirs(empty_dir, exist_ok=True)
        with open(os.path.join(empty_dir, "zero.dlf"), "wb") as fh:
            fh.write(b"")
        empty_stats = probe_mod.inspect_ring_dlfs(empty_dir)
        self.assertEqual(empty_stats["rrc_mib_0xb0c0"], 0)
        self.assertEqual(empty_stats["phy_rssi_0xb112"], 0)

    def test_readonly_efs_command_guard_rejects_writes(self):
        allowed = probe_mod.validate_readonly_efs_commands(
            ["device_info", "ls /", "  stat   /nv/item  ", "cat /policyman/policy.xml", "", "   "]
        )
        self.assertEqual(
            allowed,
            ["device_info", "ls /", "stat /nv/item", "cat /policyman/policy.xml"],
        )

        for bad_cmd in (
            "put /tmp/a /nv/item",
            "rm /nv/item",
            "chmod 777 /",
            "mkdir /evil",
            "mv /a /b",
            "ln /a /b",
            "unknown_cmd",
            "ls /\nrm /efs/inert_canary",
            "ls /\rput /a /b",
            "device_info\r\nchmod 777 /",
            "\nls /",
            "ls /\n",
            "\n",
            "\r\n",
            "ls /\x00rm /efs/inert_canary",
            "ls /\x1b[31m",
            "ls /\x7f",
            "ls\t/",
            "ls /\u2028rm /efs/inert_canary",
            "ls /\u2029rm /efs/inert_canary",
            "ls /\u0085rm /efs/inert_canary",
            "ls /\u2028",
        ):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {bad_cmd!r}"):
                probe_mod.validate_readonly_efs_commands([bad_cmd])

    def test_cli_efs_probe_rejects_multiline_injection_before_launching_subprocesses(self):
        injected_cmd = "ls /\nrm /efs/inert_canary"
        bridge_marker = os.path.join(self.tmpdir, "bridge_started")
        qcsuper_stdin_log = os.path.join(self.tmpdir, "qcsuper_stdin.txt")

        mock_bridge = os.path.join(self.tmpdir, "inert_bridge.sh")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write(
                "#!/bin/sh\n"
                f"touch {bridge_marker!r}\n"
                "echo 'Connection to Diag established'\n"
                "sleep 30\n"
            )
        os.chmod(mock_bridge, 0o700)

        mock_qcsuper = os.path.join(self.tmpdir, "inert_qcsuper.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import sys\n"
                f"with open({qcsuper_stdin_log!r}, 'w', encoding='utf-8') as out:\n"
                "    out.write(sys.stdin.read())\n"
            )

        env = os.environ.copy()
        env[probe_mod.ENV_OPT_IN] = "1"
        cmd = [
            sys.executable,
            os.path.join(LAB_DIR, "standalone_diag_probe.py"),
            "--diag-path",
            self.diag_path,
            "--lockfile",
            self.lockfile,
            "--report-path",
            self.report_path,
            "--bridge-src",
            mock_bridge,
            "--bridge-dst",
            self.bridge_dst,
            "--qcsuper-script",
            mock_qcsuper,
            "--ring-dir",
            self.ring_dir,
            "--capture-seconds",
            "1",
            "--no-iptables-guard",
            "--efs-probe",
            "--efs-cmd",
            injected_cmd,
        ]
        res = subprocess.run(
            cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10.0,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ValueError", res.stderr)
        self.assertFalse(os.path.exists(bridge_marker), "adb_bridge stub must not be launched")
        self.assertFalse(os.path.exists(qcsuper_stdin_log), "qcsuper stub must not be launched")
        self.assertFalse(os.path.exists(self.bridge_dst), "adb_bridge must not be staged")

    def test_end_to_end_real_signal_pass_and_optional_efs_probe(self):
        mock_bridge = os.path.join(self.tmpdir, "mock_adb_bridge.sh")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write(
                "#!/bin/sh\n"
                "echo 'Connection to Diag established'\n"
                "sleep 30\n"
            )
        os.chmod(mock_bridge, 0o700)

        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import struct, sys\n"
                "args = sys.argv[1:]\n"
                "if '--info' in args:\n"
                "    print('Chipset: MSM8953 Firmware: MPSS.TA.2.3.c1')\n"
                "    sys.exit(0)\n"
                "if '--efs-shell' in args:\n"
                "    cmds = sys.stdin.read()\n"
                "    assert 'device_info' in cmds and 'ls /' in cmds\n"
                "    print('EFS2 device_info OK; /nv /policyman')\n"
                "    sys.exit(0)\n"
                "if '--dlf-dump' in args:\n"
                "    dlf = args[args.index('--dlf-dump') + 1]\n"
                "    pcap = args[args.index('--pcap-dump') + 1]\n"
                "    with open(pcap, 'wb') as pf:\n"
                "        pf.write(b'PCAP_BYTES')\n"
                "    phy = bytearray(32)\n"
                "    phy[17] = (-91) & 0xFF\n"
                "    with open(dlf, 'wb') as df:\n"
                "        df.write(struct.pack('<HHQ', 16, 0xB0C0, 1) + b'ABCD')\n"
                "        df.write(struct.pack('<HHQ', 12 + len(phy), 0xB112, 2) + bytes(phy))\n"
                "    sys.exit(0)\n"
            )

        cfg = self._base_config(
            bridge_src=mock_bridge,
            qcsuper_script=mock_qcsuper,
            capture_seconds=2.0,
            efs_probe=True,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        code, report = runner.run()

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["reason"], "REAL_SIGNAL_VERIFIED")
        self.assertEqual(report["synthetic_frames"], 0)
        self.assertTrue(report["dms_info"]["verified"])
        self.assertEqual(report["frames"]["rrc_mib_0xb0c0"], 1)
        self.assertEqual(report["frames"]["phy_rssi_0xb112"], 1)
        self.assertEqual(report["frames"]["phy_rssi_dbm_min"], -91)
        self.assertTrue(report["efs_probe"]["verified"])
        self.assertEqual(report["efs_probe"]["commands"], ["device_info", "ls /"])

    def test_clean_child_termination_on_sigterm(self):
        bridge_pid_file = os.path.join(self.tmpdir, "bridge.pid")
        qcsuper_pid_file = os.path.join(self.tmpdir, "qcsuper.pid")

        mock_bridge = os.path.join(self.tmpdir, "mock_sleep_bridge.py")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write(
                f"#!{sys.executable}\n"
                "import os, time\n"
                f"open({bridge_pid_file!r}, 'w').write(str(os.getpid()))\n"
                "print('Connection to Diag established', flush=True)\n"
                "time.sleep(60)\n"
            )
        os.chmod(mock_bridge, 0o700)

        mock_qcsuper = os.path.join(self.tmpdir, "mock_sleep_qcsuper.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import os, sys, time\n"
                "args = sys.argv[1:]\n"
                "if '--info' in args:\n"
                "    print('MSM8953 MPSS.TA.2.3')\n"
                "    sys.exit(0)\n"
                f"open({qcsuper_pid_file!r}, 'w').write(str(os.getpid()))\n"
                "time.sleep(60)\n"
            )

        env = os.environ.copy()
        env[probe_mod.ENV_OPT_IN] = "1"
        cmd = [
            sys.executable,
            os.path.join(LAB_DIR, "standalone_diag_probe.py"),
            "--diag-path",
            self.diag_path,
            "--lockfile",
            self.lockfile,
            "--report-path",
            self.report_path,
            "--bridge-src",
            mock_bridge,
            "--bridge-dst",
            self.bridge_dst,
            "--qcsuper-script",
            mock_qcsuper,
            "--ring-dir",
            self.ring_dir,
            "--capture-seconds",
            "30",
            "--no-iptables-guard",
        ]
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        # Wait until both child processes have started and recorded their PIDs.
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if os.path.exists(bridge_pid_file) and os.path.exists(qcsuper_pid_file):
                break
            time.sleep(0.05)

        self.assertTrue(os.path.exists(bridge_pid_file), "mock adb_bridge did not start")
        self.assertTrue(os.path.exists(qcsuper_pid_file), "mock qcsuper did not start")

        with open(bridge_pid_file, "r", encoding="utf-8") as fh:
            bridge_pid = int(fh.read().strip())
        with open(qcsuper_pid_file, "r", encoding="utf-8") as fh:
            qcsuper_pid = int(fh.read().strip())

        # Send SIGTERM to the probe runner.
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=10.0)
        self.assertEqual(proc.returncode, 0, f"stderr={err.decode('utf-8', 'replace')}")

        # Both child processes must be terminated cleanly.
        reap_deadline = time.monotonic() + 5.0
        while time.monotonic() < reap_deadline and (
            _pid_alive(bridge_pid) or _pid_alive(qcsuper_pid)
        ):
            time.sleep(0.05)
        self.assertFalse(_pid_alive(bridge_pid), "adb_bridge child leaked after SIGTERM")
        self.assertFalse(_pid_alive(qcsuper_pid), "qcsuper child leaked after SIGTERM")

        # Report must indicate STOPPED with zero synthetic frames.
        report = json.loads(out.decode("utf-8"))
        self.assertEqual(report["status"], "STOPPED")
        self.assertEqual(report["synthetic_frames"], 0)

        # Exclusive lockfile must be released.
        lock_fd = probe_mod.acquire_exclusive_lock(self.lockfile)
        self.assertIsNotNone(lock_fd, "Lockfile was not released after SIGTERM")
        probe_mod.release_exclusive_lock(lock_fd)

    def test_end_to_end_zero_signal_returns_fail_with_zero_synthetic_frames(self):
        mock_bridge = os.path.join(self.tmpdir, "mock_adb_bridge_zero.sh")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho 'Connection to Diag established'\nsleep 30\n")
        os.chmod(mock_bridge, 0o700)

        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_zero.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import sys\n"
                "args = sys.argv[1:]\n"
                "if '--info' in args:\n"
                "    print('Chipset: MSM8953 Firmware: MPSS.TA.2.3.c1')\n"
                "    sys.exit(0)\n"
                "if '--dlf-dump' in args:\n"
                "    open(args[args.index('--dlf-dump') + 1], 'wb').close()\n"
                "    open(args[args.index('--pcap-dump') + 1], 'wb').close()\n"
                "    sys.exit(0)\n"
            )

        cfg = self._base_config(
            bridge_src=mock_bridge,
            qcsuper_script=mock_qcsuper,
            capture_seconds=1.0,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        code, report = runner.run()

        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "MISSING_REAL_SIGNAL")
        self.assertEqual(report["synthetic_frames"], 0)
        self.assertEqual(report["frames"]["rrc_mib_0xb0c0"], 0)
        self.assertEqual(report["frames"]["phy_rssi_0xb112"], 0)

    def test_iptables_guard_failure_fails_closed_without_launching_bridge(self):
        fake_bin = os.path.join(self.tmpdir, "fake_bin")
        os.makedirs(fake_bin, exist_ok=True)
        fake_iptables = os.path.join(fake_bin, "iptables")
        with open(fake_iptables, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho 'iptables: permission denied' >&2\nexit 1\n")
        os.chmod(fake_iptables, 0o700)

        canary_file = os.path.join(self.tmpdir, "bridge_canary")
        inert_bridge = os.path.join(self.tmpdir, "inert_bridge.sh")
        with open(inert_bridge, "w", encoding="utf-8") as fh:
            fh.write(f"#!/bin/sh\ntouch {canary_file!r}\nexit 0\n")
        os.chmod(inert_bridge, 0o700)

        cfg = self._base_config(
            bridge_src=inert_bridge,
            enable_iptables_guard=True,
        )
        patched_path = f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"
        with mock.patch.dict(os.environ, {"PATH": patched_path}):
            runner = probe_mod.StandaloneDiagProbe(
                cfg, env={probe_mod.ENV_OPT_IN: "1"}
            )
            code, report = runner.run()

        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "IPTABLES_GUARD_FAILED")
        self.assertIs(report["exposure_guard"]["iptables_guard_active"], False)
        self.assertIn("exited with code 1", report["exposure_guard"]["iptables_guard_error"])
        self.assertIn("permission denied", report["exposure_guard"]["iptables_guard_error"])
        self.assertFalse(
            os.path.exists(canary_file),
            "adb_bridge must not be launched when iptables guard fails",
        )

        # Report must be persisted and exclusive lockfile must be released.
        with open(self.report_path, "r", encoding="utf-8") as fh:
            persisted = json.load(fh)
        self.assertEqual(persisted["reason"], "IPTABLES_GUARD_FAILED")
        lock_fd = probe_mod.acquire_exclusive_lock(self.lockfile)
        self.assertIsNotNone(lock_fd, "Lockfile was not released after guard failure")
        probe_mod.release_exclusive_lock(lock_fd)

    def test_iptables_guard_missing_binary_fails_closed_without_launching_bridge(self):
        canary_file = os.path.join(self.tmpdir, "bridge_canary_missing")
        inert_bridge = os.path.join(self.tmpdir, "inert_bridge_missing.sh")
        with open(inert_bridge, "w", encoding="utf-8") as fh:
            fh.write(f"#!/bin/sh\ntouch {canary_file!r}\nexit 0\n")
        os.chmod(inert_bridge, 0o700)

        cfg = self._base_config(
            bridge_src=inert_bridge,
            enable_iptables_guard=True,
        )
        with mock.patch.object(probe_mod.shutil, "which", return_value=None):
            runner = probe_mod.StandaloneDiagProbe(
                cfg, env={probe_mod.ENV_OPT_IN: "1"}
            )
            code, report = runner.run()

        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "IPTABLES_GUARD_FAILED")
        self.assertIs(report["exposure_guard"]["iptables_guard_active"], False)
        self.assertIn("not found", report["exposure_guard"]["iptables_guard_error"])
        self.assertFalse(
            os.path.exists(canary_file),
            "adb_bridge must not be launched when iptables binary is missing",
        )

    def test_iptables_guard_handles_timeout_and_oserror(self):
        guard = probe_mod._IptablesLoopbackGuard(port=43555, enabled=True)
        with (
            mock.patch.object(probe_mod.shutil, "which", return_value="/sbin/iptables"),
            mock.patch.object(
                probe_mod.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd=["iptables"], timeout=5),
            ),
        ):
            self.assertFalse(guard.install())
            self.assertFalse(guard.active)
            self.assertIn("timed out", guard.last_error or "")

        with (
            mock.patch.object(probe_mod.shutil, "which", return_value="/sbin/iptables"),
            mock.patch.object(
                probe_mod.subprocess,
                "run",
                side_effect=OSError("exec format error"),
            ),
        ):
            self.assertFalse(guard.install())
            self.assertFalse(guard.active)
            self.assertIn("exec format error", guard.last_error or "")

    def test_iptables_guard_succeeds_and_cleans_up_rule(self):
        fake_bin = os.path.join(self.tmpdir, "fake_bin_ok")
        os.makedirs(fake_bin, exist_ok=True)
        iptables_log = os.path.join(self.tmpdir, "iptables.log")
        fake_iptables = os.path.join(fake_bin, "iptables")
        with open(fake_iptables, "w", encoding="utf-8") as fh:
            fh.write(f"#!/bin/sh\necho \"$*\" >> {iptables_log!r}\nexit 0\n")
        os.chmod(fake_iptables, 0o700)

        mock_bridge = os.path.join(self.tmpdir, "mock_adb_bridge_guard_ok.sh")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho 'Connection to Diag established'\nsleep 30\n")
        os.chmod(mock_bridge, 0o700)

        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_guard_ok.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import struct, sys\n"
                "args = sys.argv[1:]\n"
                "if '--info' in args:\n"
                "    print('Chipset: MSM8953 Firmware: MPSS.TA.2.3.c1')\n"
                "    sys.exit(0)\n"
                "if '--dlf-dump' in args:\n"
                "    dlf = args[args.index('--dlf-dump') + 1]\n"
                "    pcap = args[args.index('--pcap-dump') + 1]\n"
                "    open(pcap, 'wb').write(b'PCAP')\n"
                "    phy = bytearray(32)\n"
                "    phy[17] = (-90) & 0xFF\n"
                "    with open(dlf, 'wb') as df:\n"
                "        df.write(struct.pack('<HHQ', 16, 0xB0C0, 1) + b'ABCD')\n"
                "        df.write(struct.pack('<HHQ', 12 + len(phy), 0xB112, 2) + bytes(phy))\n"
                "    sys.exit(0)\n"
            )

        cfg = self._base_config(
            bridge_src=mock_bridge,
            qcsuper_script=mock_qcsuper,
            capture_seconds=1.0,
            enable_iptables_guard=True,
        )
        patched_path = f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"
        with mock.patch.dict(os.environ, {"PATH": patched_path}):
            runner = probe_mod.StandaloneDiagProbe(
                cfg, env={probe_mod.ENV_OPT_IN: "1"}
            )
            code, report = runner.run()

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "PASS")
        self.assertIs(report["exposure_guard"]["iptables_guard_active"], True)
        self.assertNotIn("iptables_guard_error", report["exposure_guard"])
        with open(iptables_log, "r", encoding="utf-8") as fh:
            lines = [line.strip() for line in fh if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("-I INPUT ! -i lo -p tcp --dport 43555 -j DROP"))
        self.assertTrue(lines[1].startswith("-D INPUT ! -i lo -p tcp --dport 43555 -j DROP"))

    def test_bridge_exited_after_dms_info_aborts_with_fail_and_exit_code(self):
        trigger = os.path.join(self.tmpdir, "info_done")
        capture_canary = os.path.join(self.tmpdir, "capture_should_not_run")

        mock_bridge = os.path.join(self.tmpdir, "mock_bridge_die_after_info.py")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write(
                f"#!{sys.executable}\n"
                "import os, sys, time\n"
                "print('Connection to Diag established', flush=True)\n"
                f"while not os.path.exists({trigger!r}):\n"
                "    time.sleep(0.02)\n"
                "sys.exit(42)\n"
            )
        os.chmod(mock_bridge, 0o700)

        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_die_after_info.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import sys, time\n"
                "args = sys.argv[1:]\n"
                "if '--info' in args:\n"
                f"    open({trigger!r}, 'w').write('1')\n"
                "    time.sleep(0.2)\n"
                "    print('Chipset: MSM8953 Firmware: MPSS.TA.2.3.c1')\n"
                "    sys.exit(0)\n"
                f"open({capture_canary!r}, 'w').write('ran')\n"
                "sys.exit(0)\n"
            )

        cfg = self._base_config(
            bridge_src=mock_bridge,
            qcsuper_script=mock_qcsuper,
            capture_seconds=5.0,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        code, report = runner.run()

        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "BRIDGE_EXITED")
        self.assertEqual(report["bridge_exit_code"], 42)
        self.assertFalse(
            os.path.exists(capture_canary),
            "Capture window must not run after bridge exits during --info",
        )
        with open(self.report_path, "r", encoding="utf-8") as fh:
            persisted = json.load(fh)
        self.assertEqual(persisted["reason"], "BRIDGE_EXITED")
        self.assertEqual(persisted["bridge_exit_code"], 42)

    def test_bridge_exited_during_capture_window_aborts_early_with_exit_code(self):
        capture_started = os.path.join(self.tmpdir, "capture_started")
        efs_canary = os.path.join(self.tmpdir, "efs_should_not_run")

        mock_bridge = os.path.join(self.tmpdir, "mock_bridge_die_during_capture.py")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write(
                f"#!{sys.executable}\n"
                "import os, sys, time\n"
                "print('Connection to Diag established', flush=True)\n"
                f"while not os.path.exists({capture_started!r}):\n"
                "    time.sleep(0.02)\n"
                "sys.exit(17)\n"
            )
        os.chmod(mock_bridge, 0o700)

        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_die_during_capture.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import sys, time\n"
                "args = sys.argv[1:]\n"
                "if '--info' in args:\n"
                "    print('Chipset: MSM8953 Firmware: MPSS.TA.2.3.c1')\n"
                "    sys.exit(0)\n"
                "if '--dlf-dump' in args:\n"
                f"    open({capture_started!r}, 'w').write('1')\n"
                "    time.sleep(30)\n"
                "    sys.exit(0)\n"
                "if '--efs-shell' in args:\n"
                f"    open({efs_canary!r}, 'w').write('ran')\n"
                "    sys.exit(0)\n"
            )

        cfg = self._base_config(
            bridge_src=mock_bridge,
            qcsuper_script=mock_qcsuper,
            capture_seconds=10.0,
            efs_probe=True,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        t0 = time.monotonic()
        code, report = runner.run()
        elapsed = time.monotonic() - t0

        self.assertLess(
            elapsed,
            5.0,
            f"Capture window should abort promptly when bridge exits (took {elapsed:.2f}s)",
        )
        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "BRIDGE_EXITED")
        self.assertEqual(report["bridge_exit_code"], 17)
        self.assertFalse(
            os.path.exists(efs_canary),
            "EFS probe must not run after bridge exits during capture window",
        )

    def test_bridge_exited_after_efs_probe_aborts_with_fail_and_exit_code(self):
        efs_started = os.path.join(self.tmpdir, "efs_started")

        mock_bridge = os.path.join(self.tmpdir, "mock_bridge_die_during_efs.py")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write(
                f"#!{sys.executable}\n"
                "import os, sys, time\n"
                "print('Connection to Diag established', flush=True)\n"
                f"while not os.path.exists({efs_started!r}):\n"
                "    time.sleep(0.02)\n"
                "sys.exit(23)\n"
            )
        os.chmod(mock_bridge, 0o700)

        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_die_during_efs.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import struct, sys, time\n"
                "args = sys.argv[1:]\n"
                "if '--info' in args:\n"
                "    print('Chipset: MSM8953 Firmware: MPSS.TA.2.3.c1')\n"
                "    sys.exit(0)\n"
                "if '--dlf-dump' in args:\n"
                "    dlf = args[args.index('--dlf-dump') + 1]\n"
                "    pcap = args[args.index('--pcap-dump') + 1]\n"
                "    open(pcap, 'wb').write(b'PCAP')\n"
                "    phy = bytearray(32)\n"
                "    phy[17] = (-90) & 0xFF\n"
                "    with open(dlf, 'wb') as df:\n"
                "        df.write(struct.pack('<HHQ', 16, 0xB0C0, 1) + b'ABCD')\n"
                "        df.write(struct.pack('<HHQ', 12 + len(phy), 0xB112, 2) + bytes(phy))\n"
                "    sys.exit(0)\n"
                "if '--efs-shell' in args:\n"
                f"    open({efs_started!r}, 'w').write('1')\n"
                "    time.sleep(0.2)\n"
                "    print('EFS2 device_info OK')\n"
                "    sys.exit(0)\n"
            )

        cfg = self._base_config(
            bridge_src=mock_bridge,
            qcsuper_script=mock_qcsuper,
            capture_seconds=1.0,
            efs_probe=True,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        code, report = runner.run()

        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "BRIDGE_EXITED")
        self.assertEqual(report["bridge_exit_code"], 23)

    def test_tcp_connector_exits_nonzero_on_connection_errors(self):
        qcsuper_src_dir = os.path.join(REPO_ROOT, "deck", "lte", "qcsuper", "src")
        saved_qcsuper = {
            name: mod
            for name, mod in list(sys.modules.items())
            if name == "qcsuper" or name.startswith("qcsuper.")
        }
        for name in saved_qcsuper:
            sys.modules.pop(name, None)

        stubs = {}
        for dep in ("crcmod", "serial", "serial.tools", "serial.tools.list_ports", "usb", "usb.core", "usb.util"):
            if dep not in sys.modules:
                stubs[dep] = types.ModuleType(dep)
        if "crcmod" in stubs:
            stubs["crcmod"].mkCrcFun = lambda *a, **kw: (lambda data: 0)

        added_path = qcsuper_src_dir not in sys.path
        if added_path:
            sys.path.insert(0, qcsuper_src_dir)
        try:
            with mock.patch.dict(sys.modules, stubs):
                tcp_mod = importlib.import_module("qcsuper.inputs.tcp_connector")
                TcpConnector = tcp_mod.TcpConnector

                # 1. Refused TCP port must exit with non-zero status 1.
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.bind(("127.0.0.1", 0))
                    closed_port = s.getsockname()[1]
                with self.assertRaises(SystemExit) as ctx_tcp:
                    TcpConnector(f"127.0.0.1:{closed_port}")
                self.assertEqual(ctx_tcp.exception.code, 1)

                # 2. Empty Unix socket path must exit with non-zero status 1.
                with self.assertRaises(SystemExit) as ctx_empty_unix:
                    TcpConnector("unix:")
                self.assertEqual(ctx_empty_unix.exception.code, 1)

                # 3. Missing Unix socket target must exit with non-zero status 1.
                missing_sock = os.path.join(self.tmpdir, "nonexistent_diag.sock")
                with self.assertRaises(SystemExit) as ctx_missing_unix:
                    TcpConnector(f"unix:{missing_sock}")
                self.assertEqual(ctx_missing_unix.exception.code, 1)
        finally:
            for name in list(sys.modules):
                if name == "qcsuper" or name.startswith("qcsuper."):
                    sys.modules.pop(name, None)
            sys.modules.update(saved_qcsuper)
            if added_path and qcsuper_src_dir in sys.path:
                sys.path.remove(qcsuper_src_dir)

    def test_adb_bridge_c_socket_loop_sanitizer_repeated_connect_disconnect(self):
        candidates = [c for c in (shutil.which("gcc"), shutil.which("clang")) if c]
        if not candidates:
            self.skipTest("No host C compiler (gcc/clang) available for sanitizer test")

        adb_bridge_c = os.path.join(
            REPO_ROOT,
            "deck",
            "lte",
            "qcsuper",
            "src",
            "qcsuper",
            "inputs",
            "adb_bridge",
            "adb_bridge.c",
        )
        self.assertTrue(os.path.isfile(adb_bridge_c))

        harness_c = os.path.join(self.tmpdir, "adb_bridge_sanitizer_test.c")
        harness_bin = os.path.join(self.tmpdir, "adb_bridge_sanitizer_test")

        harness_src = f"""
#define _GNU_SOURCE
#ifndef __packed
#define __packed __attribute__((__packed__))
#endif
#define ADB_BRIDGE_NO_MAIN
#include "{adb_bridge_c}"
#include <dirent.h>

static int count_open_fds(void) {{
    DIR *dir = opendir("/proc/self/fd");
    assert(dir != NULL);
    int count = 0;
    struct dirent *ent;
    while ((ent = readdir(dir)) != NULL) {{
        if (ent->d_name[0] != '.') {{
            count++;
        }}
    }}
    closedir(dir);
    return count;
}}

static int connect_loopback(uint16_t port) {{
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    assert(fd >= 0);
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(port);
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    int rc = connect(fd, (struct sockaddr *)&addr, sizeof(addr));
    assert(rc == 0);
    return fd;
}}

static void send_diag_broadcast(int diag_peer_fd, const char *payload, uint32_t len) {{
    unsigned char frame[64];
    assert(12 + len <= sizeof(frame));
    uint32_t dtype = USER_SPACE_DATA_TYPE;
    uint32_t nb_msgs = 1;
    memcpy(frame, &dtype, 4);
    memcpy(frame + 4, &nb_msgs, 4);
    memcpy(frame + 8, &len, 4);
    memcpy(frame + 12, payload, len);
    ssize_t wr = write(diag_peer_fd, frame, 12 + len);
    assert(wr == (ssize_t)(12 + len));
}}

int main(void) {{
    signal(SIGPIPE, SIG_IGN);

    int diag_pair[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, diag_pair) == 0);
    diag_fd = diag_pair[0];

    int server = socket(AF_INET, SOCK_STREAM, 0);
    assert(server >= 0);
    int one = 1;
    assert(setsockopt(server, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one)) == 0);

    struct sockaddr_in sin;
    memset(&sin, 0, sizeof(sin));
    sin.sin_family = AF_INET;
    sin.sin_port = 0;
    sin.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    assert(bind(server, (struct sockaddr *)&sin, sizeof(sin)) == 0);
    assert(listen(server, 32) == 0);

    socklen_t sin_len = sizeof(sin);
    assert(getsockname(server, (struct sockaddr *)&sin, &sin_len) == 0);
    uint16_t port = ntohs(sin.sin_port);

    fds[0].fd = server;
    fds[0].events = POLLIN;
    fds[0].revents = 0;
    number_fds = 1;

    pthread_t reader_tid;
    assert(pthread_create(&reader_tid, NULL, diag_read_thread, NULL) == 0);

    char *diag_buffer = malloc(BUFFER_LEN);
    assert(diag_buffer != NULL);
    *(unsigned int *)diag_buffer = USER_SPACE_DATA_TYPE;

    int baseline_fds = count_open_fds();

    for (int cycle = 0; cycle < 30; cycle++) {{
        int c1 = connect_loopback(port);
        int c2 = connect_loopback(port);
        int c3 = connect_loopback(port);

        for (int spin = 0; spin < 20 && number_fds < 4; spin++) {{
            adb_bridge_poll_step(server, diag_buffer, 50);
        }}
        assert(number_fds == 4);

        /* Close c1 (index 1, middle) and c3 (index 3, tail) abruptly, then broadcast
         * from diag_read_thread to exercise MSG_NOSIGNAL / SIGPIPE resilience. */
        struct linger lg = {{ 1, 0 }};
        setsockopt(c1, SOL_SOCKET, SO_LINGER, &lg, sizeof(lg));
        close(c1);
        close(c3);

        send_diag_broadcast(diag_pair[1], "DIAG_PKT", 8);

        /* Verify surviving client c2 still receives the broadcast cleanly. */
        char recv_buf[16];
        ssize_t n = recv(c2, recv_buf, sizeof(recv_buf), 0);
        assert(n == 8);
        assert(memcmp(recv_buf, "DIAG_PKT", 8) == 0);

        /* Drain disconnects for c1 and c3, exercising memmove + tail removal + i--. */
        for (int spin = 0; spin < 20 && number_fds > 2; spin++) {{
            adb_bridge_poll_step(server, diag_buffer, 50);
        }}
        assert(number_fds == 2);

        /* Close last remaining client c2 and verify full compaction back to server only. */
        close(c2);
        for (int spin = 0; spin < 20 && number_fds > 1; spin++) {{
            adb_bridge_poll_step(server, diag_buffer, 50);
        }}
        assert(number_fds == 1);
    }}

    /* Verify number_fds >= FDS_LEN guard rejects overflow without OOB write or FD leak. */
    struct rlimit rl;
    if (getrlimit(RLIMIT_NOFILE, &rl) == 0) {{
        if (rl.rlim_cur < FDS_LEN && rl.rlim_max >= FDS_LEN) {{
            rl.rlim_cur = FDS_LEN;
            setrlimit(RLIMIT_NOFILE, &rl);
        }}
        if (rl.rlim_cur >= FDS_LEN) {{
            pthread_mutex_lock(&fdset_mutex);
            number_fds = FDS_LEN;
            for (int k = 1; k < FDS_LEN; k++) {{
                fds[k].fd = -1;
                fds[k].events = 0;
                fds[k].revents = 0;
            }}
            pthread_mutex_unlock(&fdset_mutex);

            int overflow_client = connect_loopback(port);
            adb_bridge_poll_step(server, diag_buffer, 100);
            assert(number_fds == FDS_LEN);
            char eof_buf[4];
            ssize_t eof_n = recv(overflow_client, eof_buf, sizeof(eof_buf), 0);
            assert(eof_n <= 0);
            close(overflow_client);

            pthread_mutex_lock(&fdset_mutex);
            number_fds = 1;
            pthread_mutex_unlock(&fdset_mutex);
        }}
    }}

    int final_fds = count_open_fds();
    assert(final_fds == baseline_fds);

    free(diag_buffer);
    close(server);
    return 0;
}}
"""
        with open(harness_c, "w", encoding="utf-8") as fh:
            fh.write(harness_src)

        comp = None
        for compiler in candidates:
            compile_cmd = [
                compiler,
                "-std=c99",
                "-fsanitize=address,undefined",
                "-fno-omit-frame-pointer",
                "-g",
                "-Werror",
                harness_c,
                "-o",
                harness_bin,
                "-lpthread",
                "-ldl",
            ]
            comp = subprocess.run(
                compile_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30.0,
            )
            if comp.returncode == 0:
                break
        self.assertIsNotNone(comp)
        self.assertEqual(
            comp.returncode,
            0,
            f"Sanitizer compile failed:\nstdout={comp.stdout}\nstderr={comp.stderr}",
        )

        run_env = os.environ.copy()
        run_env["ASAN_OPTIONS"] = "detect_leaks=0:abort_on_error=1"
        run_env["UBSAN_OPTIONS"] = "print_stacktrace=1:halt_on_error=1"
        res = subprocess.run(
            [harness_bin],
            env=run_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30.0,
        )
        self.assertEqual(
            res.returncode,
            0,
            f"Sanitizer harness failed (rc={res.returncode}):\nstdout={res.stdout}\nstderr={res.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
