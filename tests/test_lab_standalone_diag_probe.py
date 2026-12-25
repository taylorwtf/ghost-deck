#!/usr/bin/env python3
"""Unit and integration tests for deck/lab/standalone_diag_probe.py."""

import fcntl
import json
import os
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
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
        # Without an existing report on disk, OPT_IN_REQUIRED must not create one.
        runner = probe_mod.StandaloneDiagProbe(cfg, env={})
        code, report = runner.run()
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], "OPT_IN_REQUIRED")
        self.assertFalse(os.path.exists(self.report_path))

        # Pre-existing report on disk must stay byte-for-byte intact.
        sentinel = '{"status": "PASS", "reason": "EXISTING_ACTIVE_REPORT"}\n'
        with open(self.report_path, "w", encoding="utf-8") as fh:
            fh.write(sentinel)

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
            with open(self.report_path, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), sentinel)

    def test_lockfile_contention_returns_standby_zero_synthetic(self):
        sentinel = '{"status": "PASS", "reason": "ACTIVE_LOCK_HOLDER_REPORT"}\n'
        with open(self.report_path, "w", encoding="utf-8") as fh:
            fh.write(sentinel)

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
        with open(self.report_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), sentinel)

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
            verify_bridge_freshness=False,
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
            "--skip-bridge-freshness-check",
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

    def test_request_stop_is_lock_free_while_children_lock_held(self):
        cfg = self._base_config()
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        cleanup_spy = mock.Mock(wraps=runner._cleanup_children)
        runner._cleanup_children = cleanup_spy

        prev_handler = signal.signal(signal.SIGTERM, runner.request_stop)
        try:
            with runner._children_lock:
                # Deliver SIGTERM on the same thread while _children_lock is held.
                # Previously this deadlocked trying to re-acquire the non-reentrant lock.
                os.kill(os.getpid(), signal.SIGTERM)
                self.assertTrue(runner._stop_event.is_set())
        finally:
            signal.signal(signal.SIGTERM, prev_handler)

        cleanup_spy.assert_not_called()

        # Registering a child after _stop_event is already set must terminate it immediately.
        sleeper = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            runner._register_child(sleeper)
            self.assertIsNotNone(
                sleeper.poll(),
                "_register_child must terminate newly registered child when stop is already set",
            )
        finally:
            runner._cleanup_children()

    def test_sigterm_during_dms_info_exits_promptly_and_cleans_up(self):
        bridge_pid_file = os.path.join(self.tmpdir, "bridge_dms.pid")
        info_pid_file = os.path.join(self.tmpdir, "info_dms.pid")

        mock_bridge = os.path.join(self.tmpdir, "mock_bridge_dms.py")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write(
                f"#!{sys.executable}\n"
                "import os, time\n"
                f"open({bridge_pid_file!r}, 'w').write(str(os.getpid()))\n"
                "print('Connection to Diag established', flush=True)\n"
                "time.sleep(60)\n"
            )
        os.chmod(mock_bridge, 0o700)

        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_slow_info.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import os, sys, time\n"
                "if '--info' in sys.argv[1:]:\n"
                f"    open({info_pid_file!r}, 'w').write(str(os.getpid()))\n"
                "    time.sleep(60)\n"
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
            "--info-timeout",
            "15",
            "--capture-seconds",
            "5",
            "--no-iptables-guard",
            "--skip-bridge-freshness-check",
        ]
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if os.path.exists(bridge_pid_file) and os.path.exists(info_pid_file):
                break
            time.sleep(0.05)

        self.assertTrue(os.path.exists(bridge_pid_file), "mock adb_bridge did not start")
        self.assertTrue(os.path.exists(info_pid_file), "mock qcsuper --info did not start")

        with open(bridge_pid_file, "r", encoding="utf-8") as fh:
            bridge_pid = int(fh.read().strip())
        with open(info_pid_file, "r", encoding="utf-8") as fh:
            info_pid = int(fh.read().strip())

        start_term = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=10.0)
        elapsed = time.monotonic() - start_term

        self.assertEqual(proc.returncode, 0, f"stderr={err.decode('utf-8', 'replace')}")
        self.assertLess(
            elapsed,
            5.0,
            f"SIGTERM during _run_dms_info blocked for {elapsed:.2f}s (expected prompt exit)",
        )

        reap_deadline = time.monotonic() + 5.0
        while time.monotonic() < reap_deadline and (
            _pid_alive(bridge_pid) or _pid_alive(info_pid)
        ):
            time.sleep(0.05)
        self.assertFalse(_pid_alive(bridge_pid), "adb_bridge child leaked after SIGTERM")
        self.assertFalse(_pid_alive(info_pid), "qcsuper --info child leaked after SIGTERM")

        report = json.loads(out.decode("utf-8"))
        self.assertEqual(report["status"], "STOPPED")
        self.assertEqual(report["reason"], "TERMINATED")
        self.assertEqual(report["synthetic_frames"], 0)

        lock_fd = probe_mod.acquire_exclusive_lock(self.lockfile)
        self.assertIsNotNone(lock_fd, "Lockfile was not released after SIGTERM during DMS info")
        probe_mod.release_exclusive_lock(lock_fd)

    def test_sigterm_during_readonly_efs_probe_exits_promptly_and_cleans_up(self):
        bridge_pid_file = os.path.join(self.tmpdir, "bridge_efs.pid")
        efs_pid_file = os.path.join(self.tmpdir, "efs_shell.pid")

        mock_bridge = os.path.join(self.tmpdir, "mock_bridge_efs.py")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write(
                f"#!{sys.executable}\n"
                "import os, time\n"
                f"open({bridge_pid_file!r}, 'w').write(str(os.getpid()))\n"
                "print('Connection to Diag established', flush=True)\n"
                "time.sleep(60)\n"
            )
        os.chmod(mock_bridge, 0o700)

        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_slow_efs.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import os, sys, time\n"
                "args = sys.argv[1:]\n"
                "if '--info' in args:\n"
                "    print('MSM8953 MPSS.TA.2.3')\n"
                "    sys.exit(0)\n"
                "if '--dlf-dump' in args:\n"
                "    open(args[args.index('--dlf-dump') + 1], 'wb').close()\n"
                "    open(args[args.index('--pcap-dump') + 1], 'wb').close()\n"
                "    sys.exit(0)\n"
                "if '--efs-shell' in args:\n"
                f"    open({efs_pid_file!r}, 'w').write(str(os.getpid()))\n"
                "    sys.stdin.read()\n"
                "    time.sleep(60)\n"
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
            "--efs-probe",
            "--efs-timeout",
            "15",
            "--no-iptables-guard",
            "--skip-bridge-freshness-check",
        ]
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if os.path.exists(bridge_pid_file) and os.path.exists(efs_pid_file):
                break
            time.sleep(0.05)

        self.assertTrue(os.path.exists(bridge_pid_file), "mock adb_bridge did not start")
        self.assertTrue(os.path.exists(efs_pid_file), "mock qcsuper --efs-shell did not start")

        with open(bridge_pid_file, "r", encoding="utf-8") as fh:
            bridge_pid = int(fh.read().strip())
        with open(efs_pid_file, "r", encoding="utf-8") as fh:
            efs_pid = int(fh.read().strip())

        start_term = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=10.0)
        elapsed = time.monotonic() - start_term

        self.assertEqual(proc.returncode, 0, f"stderr={err.decode('utf-8', 'replace')}")
        self.assertLess(
            elapsed,
            5.0,
            f"SIGTERM during _run_readonly_efs_probe blocked for {elapsed:.2f}s",
        )

        reap_deadline = time.monotonic() + 5.0
        while time.monotonic() < reap_deadline and (
            _pid_alive(bridge_pid) or _pid_alive(efs_pid)
        ):
            time.sleep(0.05)
        self.assertFalse(_pid_alive(bridge_pid), "adb_bridge child leaked after SIGTERM")
        self.assertFalse(_pid_alive(efs_pid), "qcsuper --efs-shell child leaked after SIGTERM")

        report = json.loads(out.decode("utf-8"))
        self.assertEqual(report["status"], "STOPPED")
        self.assertEqual(report["reason"], "TERMINATED")
        self.assertEqual(report["synthetic_frames"], 0)

        lock_fd = probe_mod.acquire_exclusive_lock(self.lockfile)
        self.assertIsNotNone(lock_fd, "Lockfile was not released after SIGTERM during EFS probe")
        probe_mod.release_exclusive_lock(lock_fd)

    def test_readonly_efs_probe_succeeds_across_multiple_communicate_slices(self):
        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_delayed_efs.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import sys, time\n"
                "cmds = sys.stdin.read()\n"
                "assert 'device_info' in cmds and 'ls /' in cmds\n"
                "time.sleep(0.35)\n"
                "print('EFS2 delayed slice OK')\n"
            )

        cfg = self._base_config(
            qcsuper_script=mock_qcsuper,
            efs_probe=True,
            efs_timeout=5.0,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        try:
            res = runner._run_readonly_efs_probe()
        finally:
            runner._cleanup_children()

        self.assertTrue(res["enabled"])
        self.assertTrue(res["verified"])
        self.assertIn("EFS2 delayed slice OK", res["output_excerpt"])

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
            verify_bridge_freshness=False,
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
        os.symlink(fake_iptables, os.path.join(fake_bin, "iptables-legacy"))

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

    @staticmethod
    def _write_stateful_iptables_mock(
        path: str,
        log_path: str,
        state_path: str,
        initial_tagged: int = 0,
        initial_untagged: int = 0,
        support_comment: bool = True,
        comment_error_code: int = 2,
        comment_error_stderr: str = "iptables v1.8.7: Couldn't load match `comment':No such file or directory",
    ) -> None:
        with open(state_path, "w", encoding="utf-8") as sf:
            json.dump(
                {"tagged": initial_tagged, "untagged": initial_untagged},
                sf,
            )
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                f"log_path = {log_path!r}\n"
                f"state_path = {state_path!r}\n"
                f"support_comment = {support_comment!r}\n"
                f"comment_error_code = {comment_error_code!r}\n"
                f"comment_error_stderr = {comment_error_stderr!r}\n"
                "args = sys.argv[1:]\n"
                "with open(log_path, 'a', encoding='utf-8') as lf:\n"
                "    lf.write(' '.join(args) + '\\n')\n"
                "is_tagged = '-m' in args and 'comment' in args\n"
                "if is_tagged and not support_comment:\n"
                "    sys.stderr.write(comment_error_stderr + '\\n')\n"
                "    sys.exit(comment_error_code)\n"
                "key = 'tagged' if is_tagged else 'untagged'\n"
                "with open(state_path, 'r', encoding='utf-8') as sf:\n"
                "    state = json.load(sf)\n"
                "if args and args[0] == '-C':\n"
                "    sys.exit(0 if state[key] > 0 else 1)\n"
                "if args and args[0] == '-I':\n"
                "    state[key] += 1\n"
                "    with open(state_path, 'w', encoding='utf-8') as sf:\n"
                "        json.dump(state, sf)\n"
                "    sys.exit(0)\n"
                "if args and args[0] == '-D':\n"
                "    if state[key] <= 0:\n"
                "        sys.exit(1)\n"
                "    state[key] -= 1\n"
                "    with open(state_path, 'w', encoding='utf-8') as sf:\n"
                "        json.dump(state, sf)\n"
                "    sys.exit(0)\n"
                "sys.exit(2)\n"
            )
        os.chmod(path, 0o700)

    def test_iptables_guard_succeeds_and_cleans_up_rule(self):
        fake_bin = os.path.join(self.tmpdir, "fake_bin_ok")
        os.makedirs(fake_bin, exist_ok=True)
        iptables_log = os.path.join(self.tmpdir, "iptables.log")
        iptables_state = os.path.join(self.tmpdir, "iptables.state")
        fake_iptables = os.path.join(fake_bin, "iptables")
        self._write_stateful_iptables_mock(fake_iptables, iptables_log, iptables_state)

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
            verify_bridge_freshness=False,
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
        tagged = "INPUT ! -i lo -p tcp --dport 43555 -m comment --comment ghost-deck-diag-guard -j DROP"
        untagged = "INPUT ! -i lo -p tcp --dport 43555 -j DROP"
        self.assertEqual(
            lines,
            [
                f"-C {tagged}",
                f"-C {untagged}",
                f"-I {tagged}",
                f"-C {tagged}",
                f"-D {tagged}",
                f"-C {tagged}",
            ],
        )

    def test_iptables_guard_falls_back_to_iptables_legacy_on_nf_tables_error(self):
        fake_bin = os.path.join(self.tmpdir, "fake_bin_legacy_fallback")
        os.makedirs(fake_bin, exist_ok=True)
        nft_log = os.path.join(self.tmpdir, "nft.log")
        legacy_log = os.path.join(self.tmpdir, "legacy.log")
        legacy_state = os.path.join(self.tmpdir, "legacy.state")

        fake_iptables = os.path.join(fake_bin, "iptables")
        with open(fake_iptables, "w", encoding="utf-8") as fh:
            fh.write(
                f"#!/bin/sh\n"
                f"echo \"$*\" >> {nft_log!r}\n"
                "echo 'iptables v1.8.7 (nf_tables): Could not fetch rule set generation id: Protocol not supported' >&2\n"
                "exit 4\n"
            )
        os.chmod(fake_iptables, 0o700)

        fake_legacy = os.path.join(fake_bin, "iptables-legacy")
        self._write_stateful_iptables_mock(fake_legacy, legacy_log, legacy_state)

        guard = probe_mod._IptablesLoopbackGuard(port=43555, enabled=True)
        with mock.patch.dict(os.environ, {"PATH": fake_bin}):
            self.assertTrue(guard.install())
            self.assertTrue(guard.active)
            self.assertTrue(guard._owned)
            self.assertTrue(guard._tagged)
            self.assertIsNone(guard.last_error)
            self.assertEqual(guard._binary, fake_legacy)

            guard.remove()
            self.assertFalse(guard.active)
            self.assertFalse(guard._owned)
            self.assertFalse(guard._tagged)
            self.assertIsNone(guard._binary)

        tagged = "INPUT ! -i lo -p tcp --dport 43555 -m comment --comment ghost-deck-diag-guard -j DROP"
        untagged = "INPUT ! -i lo -p tcp --dport 43555 -j DROP"
        with open(nft_log, "r", encoding="utf-8") as fh:
            nft_lines = [line.strip() for line in fh if line.strip()]
        self.assertEqual(
            nft_lines,
            [f"-C {tagged}"],
            "iptables should not be retried with untagged -C, -I, or -D after nf_tables exit code 4",
        )

        with open(legacy_log, "r", encoding="utf-8") as fh:
            legacy_lines = [line.strip() for line in fh if line.strip()]
        self.assertEqual(
            legacy_lines,
            [
                f"-C {tagged}",
                f"-C {untagged}",
                f"-I {tagged}",
                f"-C {tagged}",
                f"-D {tagged}",
                f"-C {tagged}",
            ],
        )
        with open(legacy_state, "r", encoding="utf-8") as sf:
            self.assertEqual(json.load(sf), {"tagged": 0, "untagged": 0})

    def test_iptables_guard_uses_iptables_legacy_when_iptables_missing(self):
        fake_bin = os.path.join(self.tmpdir, "fake_bin_legacy_only")
        os.makedirs(fake_bin, exist_ok=True)
        legacy_log = os.path.join(self.tmpdir, "legacy_only.log")
        legacy_state = os.path.join(self.tmpdir, "legacy_only.state")
        fake_legacy = os.path.join(fake_bin, "iptables-legacy")
        self._write_stateful_iptables_mock(fake_legacy, legacy_log, legacy_state)

        guard = probe_mod._IptablesLoopbackGuard(port=43555, enabled=True)
        with mock.patch.dict(os.environ, {"PATH": fake_bin}):
            self.assertTrue(guard.install())
            self.assertEqual(guard._binary, fake_legacy)
            guard.remove()

        with open(legacy_state, "r", encoding="utf-8") as sf:
            self.assertEqual(json.load(sf), {"tagged": 0, "untagged": 0})

    def test_iptables_guard_idempotent_install_skips_duplicate_and_remove_cleans_duplicates(
        self,
    ):
        fake_bin = os.path.join(self.tmpdir, "fake_bin_idempotent")
        os.makedirs(fake_bin, exist_ok=True)
        iptables_log = os.path.join(self.tmpdir, "idempotent.log")
        iptables_state = os.path.join(self.tmpdir, "idempotent.state")
        fake_iptables = os.path.join(fake_bin, "iptables")
        # Simulate 2 stale tagged probe rules left behind by earlier SIGKILL'd runs
        # alongside 1 pre-existing untagged operator rule.
        self._write_stateful_iptables_mock(
            fake_iptables,
            iptables_log,
            iptables_state,
            initial_tagged=2,
            initial_untagged=1,
        )

        guard = probe_mod._IptablesLoopbackGuard(port=43555, enabled=True)
        with mock.patch.dict(os.environ, {"PATH": fake_bin}):
            self.assertTrue(guard.install())
            self.assertTrue(guard.active)
            self.assertTrue(guard._owned)
            self.assertTrue(guard._tagged)
            # No duplicate -I should have been inserted; rule counts stay unchanged.
            with open(iptables_state, "r", encoding="utf-8") as sf:
                self.assertEqual(json.load(sf), {"tagged": 2, "untagged": 1})

            guard.remove()
            self.assertFalse(guard.active)
            self.assertFalse(guard._owned)
            self.assertFalse(guard._tagged)

        with open(iptables_state, "r", encoding="utf-8") as sf:
            self.assertEqual(json.load(sf), {"tagged": 0, "untagged": 1})
        tagged = "INPUT ! -i lo -p tcp --dport 43555 -m comment --comment ghost-deck-diag-guard -j DROP"
        with open(iptables_log, "r", encoding="utf-8") as fh:
            lines = [line.strip() for line in fh if line.strip()]
        self.assertEqual(
            lines,
            [
                f"-C {tagged}",
                f"-C {tagged}",
                f"-D {tagged}",
                f"-C {tagged}",
                f"-D {tagged}",
                f"-C {tagged}",
            ],
        )

        # Verify remove() terminates cleanly at _MAX_REMOVE_ATTEMPTS if -C always succeeds.
        always_zero_log = os.path.join(self.tmpdir, "always_zero.log")
        always_zero = os.path.join(fake_bin, "iptables")
        with open(always_zero, "w", encoding="utf-8") as fh:
            fh.write(f"#!/bin/sh\necho \"$*\" >> {always_zero_log!r}\nexit 0\n")
        os.chmod(always_zero, 0o700)

        guard2 = probe_mod._IptablesLoopbackGuard(port=43555, enabled=True)
        with mock.patch.dict(os.environ, {"PATH": fake_bin}):
            self.assertTrue(guard2.install())
            guard2.remove()
            self.assertFalse(guard2.active)

        with open(always_zero_log, "r", encoding="utf-8") as fh:
            capped_lines = [line.strip() for line in fh if line.strip()]
        delete_count = sum(1 for line in capped_lines if line.startswith("-D "))
        self.assertEqual(delete_count, probe_mod._IptablesLoopbackGuard._MAX_REMOVE_ATTEMPTS)

    def test_iptables_guard_preserves_preexisting_untagged_host_rule(self):
        fake_bin = os.path.join(self.tmpdir, "fake_bin_host_rule")
        os.makedirs(fake_bin, exist_ok=True)
        iptables_log = os.path.join(self.tmpdir, "host_rule.log")
        iptables_state = os.path.join(self.tmpdir, "host_rule.state")
        fake_iptables = os.path.join(fake_bin, "iptables")
        self._write_stateful_iptables_mock(
            fake_iptables,
            iptables_log,
            iptables_state,
            initial_tagged=0,
            initial_untagged=1,
        )

        guard = probe_mod._IptablesLoopbackGuard(port=43555, enabled=True)
        with mock.patch.dict(os.environ, {"PATH": fake_bin}):
            self.assertTrue(guard.install())
            self.assertTrue(guard.active)
            self.assertFalse(guard._owned)
            self.assertFalse(guard._tagged)
            with open(iptables_state, "r", encoding="utf-8") as sf:
                self.assertEqual(json.load(sf), {"tagged": 0, "untagged": 1})

            guard.remove()
            self.assertFalse(guard.active)
            self.assertFalse(guard._owned)
            self.assertFalse(guard._tagged)
            self.assertIsNone(guard._binary)

        with open(iptables_state, "r", encoding="utf-8") as sf:
            self.assertEqual(json.load(sf), {"tagged": 0, "untagged": 1})
        tagged = "INPUT ! -i lo -p tcp --dport 43555 -m comment --comment ghost-deck-diag-guard -j DROP"
        untagged = "INPUT ! -i lo -p tcp --dport 43555 -j DROP"
        with open(iptables_log, "r", encoding="utf-8") as fh:
            lines = [line.strip() for line in fh if line.strip()]
        self.assertEqual(
            lines,
            [
                f"-C {tagged}",
                f"-C {untagged}",
            ],
            "Pre-existing untagged host rules must skip insertion and not be deleted on teardown",
        )

    def test_iptables_guard_falls_back_when_xt_comment_unavailable(self):
        untagged = "INPUT ! -i lo -p tcp --dport 43555 -j DROP"
        tagged = "INPUT ! -i lo -p tcp --dport 43555 -m comment --comment ghost-deck-diag-guard -j DROP"

        # Case 1: userspace libxt_comment missing (exit 2), no host rule -> inserts untagged
        # and deletes exactly once on teardown even if another untagged rule appears later.
        fake_bin_no_mod = os.path.join(self.tmpdir, "fake_bin_no_xt_comment")
        os.makedirs(fake_bin_no_mod, exist_ok=True)
        log1 = os.path.join(self.tmpdir, "no_comment_1.log")
        state1 = os.path.join(self.tmpdir, "no_comment_1.state")
        self._write_stateful_iptables_mock(
            os.path.join(fake_bin_no_mod, "iptables"),
            log1,
            state1,
            support_comment=False,
            comment_error_code=2,
            comment_error_stderr="iptables v1.8.7: Couldn't load match `comment':No such file or directory",
        )

        guard1 = probe_mod._IptablesLoopbackGuard(port=43555, enabled=True)
        with mock.patch.dict(os.environ, {"PATH": fake_bin_no_mod}):
            self.assertTrue(guard1.install())
            self.assertTrue(guard1.active)
            self.assertTrue(guard1._owned)
            self.assertFalse(guard1._tagged)
            with open(state1, "r", encoding="utf-8") as sf:
                self.assertEqual(json.load(sf), {"tagged": 0, "untagged": 1})

            # Simulate an operator adding a second untagged rule during the probe run.
            with open(state1, "w", encoding="utf-8") as sf:
                json.dump({"tagged": 0, "untagged": 2}, sf)

            guard1.remove()
            self.assertFalse(guard1.active)
            self.assertFalse(guard1._owned)
            self.assertFalse(guard1._tagged)

        with open(state1, "r", encoding="utf-8") as sf:
            self.assertEqual(
                json.load(sf),
                {"tagged": 0, "untagged": 1},
                "Untagged fallback teardown must remove only the single rule inserted by this probe",
            )
        with open(log1, "r", encoding="utf-8") as fh:
            lines1 = [line.strip() for line in fh if line.strip()]
        self.assertEqual(
            lines1,
            [
                f"-C {tagged}",
                f"-C {untagged}",
                f"-I {untagged}",
                f"-D {untagged}",
            ],
        )

        # Case 2: kernel lacks CONFIG_NETFILTER_XT_MATCH_COMMENT (exit 1) with pre-existing
        # untagged host rule -> skips insertion and does not delete on teardown.
        fake_bin_kern = os.path.join(self.tmpdir, "fake_bin_no_xt_comment_kern")
        os.makedirs(fake_bin_kern, exist_ok=True)
        log2 = os.path.join(self.tmpdir, "no_comment_2.log")
        state2 = os.path.join(self.tmpdir, "no_comment_2.state")
        self._write_stateful_iptables_mock(
            os.path.join(fake_bin_kern, "iptables"),
            log2,
            state2,
            initial_untagged=1,
            support_comment=False,
            comment_error_code=1,
            comment_error_stderr="iptables: No chain/target/match by that name.",
        )

        guard2 = probe_mod._IptablesLoopbackGuard(port=43555, enabled=True)
        with mock.patch.dict(os.environ, {"PATH": fake_bin_kern}):
            self.assertTrue(guard2.install())
            self.assertTrue(guard2.active)
            self.assertFalse(guard2._owned)
            self.assertFalse(guard2._tagged)
            guard2.remove()
            self.assertFalse(guard2.active)

        with open(state2, "r", encoding="utf-8") as sf:
            self.assertEqual(json.load(sf), {"tagged": 0, "untagged": 1})
        with open(log2, "r", encoding="utf-8") as fh:
            lines2 = [line.strip() for line in fh if line.strip()]
        self.assertEqual(
            lines2,
            [
                f"-C {tagged}",
                f"-C {untagged}",
            ],
        )

    def test_iptables_guard_deduplicates_symlinked_binaries_and_records_per_binary_errors(
        self,
    ):
        # Case 1: iptables symlinks to iptables-legacy -> should only run once.
        fake_bin_sym = os.path.join(self.tmpdir, "fake_bin_symlink")
        os.makedirs(fake_bin_sym, exist_ok=True)
        sym_log = os.path.join(self.tmpdir, "sym.log")
        target_bin = os.path.join(fake_bin_sym, "iptables-legacy")
        with open(target_bin, "w", encoding="utf-8") as fh:
            fh.write(
                f"#!/bin/sh\necho \"$*\" >> {sym_log!r}\necho 'nf_tables: Protocol not supported' >&2\nexit 4\n"
            )
        os.chmod(target_bin, 0o700)
        os.symlink(target_bin, os.path.join(fake_bin_sym, "iptables"))

        guard_sym = probe_mod._IptablesLoopbackGuard(port=43555, enabled=True)
        with mock.patch.dict(os.environ, {"PATH": fake_bin_sym}):
            self.assertFalse(guard_sym.install())
            self.assertFalse(guard_sym.active)
            self.assertIn("exited with code 4", guard_sym.last_error or "")

        with open(sym_log, "r", encoding="utf-8") as fh:
            sym_lines = [line.strip() for line in fh if line.strip()]
        self.assertEqual(len(sym_lines), 1)

        # Case 2: distinct iptables and iptables-legacy both fail -> both errors recorded.
        fake_bin_both = os.path.join(self.tmpdir, "fake_bin_both_fail")
        os.makedirs(fake_bin_both, exist_ok=True)
        bin_nft = os.path.join(fake_bin_both, "iptables")
        with open(bin_nft, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho 'nf_tables: Protocol not supported' >&2\nexit 4\n")
        os.chmod(bin_nft, 0o700)

        bin_leg = os.path.join(fake_bin_both, "iptables-legacy")
        with open(bin_leg, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho 'Permission denied (you must be root)' >&2\nexit 3\n")
        os.chmod(bin_leg, 0o700)

        guard_both = probe_mod._IptablesLoopbackGuard(port=43555, enabled=True)
        with mock.patch.dict(os.environ, {"PATH": fake_bin_both}):
            self.assertFalse(guard_both.install())
            self.assertFalse(guard_both.active)
            err = guard_both.last_error or ""
            self.assertIn(bin_nft, err)
            self.assertIn("Protocol not supported", err)
            self.assertIn(bin_leg, err)
            self.assertIn("Permission denied", err)

    def test_capture_window_does_not_stall_on_large_stdout_output(self):
        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_noisy.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import sys\n"
                "args = sys.argv[1:]\n"
                "pcap = args[args.index('--pcap-dump') + 1]\n"
                "dlf = args[args.index('--dlf-dump') + 1]\n"
                "with open(pcap, 'wb') as pf:\n"
                "    pf.write(b'PCAP')\n"
                "with open(dlf, 'wb') as df:\n"
                "    df.write(b'DLF')\n"
                "# Write 256 KiB (> 64 KiB Linux pipe buffer) to stdout + stderr.\n"
                "chunk = ('QCSUPER_LOG_LINE_' + 'A' * 1007 + '\\n') * 256\n"
                "sys.stdout.write(chunk)\n"
                "sys.stdout.flush()\n"
                "sys.stderr.write('STDERR_TAIL_OK\\n')\n"
                "sys.stderr.flush()\n"
            )

        log_dir = os.path.join(self.tmpdir, "probe_logs")
        cfg = self._base_config(
            qcsuper_script=mock_qcsuper,
            capture_seconds=10.0,
            log_dir=log_dir,
            quiet=False,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        start = time.monotonic()
        pcap_path, dlf_path, _ = runner._run_capture_window()
        elapsed = time.monotonic() - start

        self.assertLess(elapsed, 5.0, "Capture window stalled on >128 KiB stdout output")
        self.assertTrue(os.path.isfile(pcap_path))
        self.assertTrue(os.path.isfile(dlf_path))

        log_files = [
            name for name in os.listdir(log_dir) if name.startswith("qcsuper_") and name.endswith(".log")
        ]
        self.assertEqual(len(log_files), 1)
        log_path = os.path.join(log_dir, log_files[0])
        self.assertGreater(os.path.getsize(log_path), 128 * 1024)
        with open(log_path, "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("STDERR_TAIL_OK", content)

        # Quiet mode must also not stall and must not create any log files.
        quiet_log_dir = os.path.join(self.tmpdir, "quiet_logs")
        quiet_cfg = self._base_config(
            qcsuper_script=mock_qcsuper,
            capture_seconds=10.0,
            log_dir=quiet_log_dir,
            quiet=True,
        )
        quiet_runner = probe_mod.StandaloneDiagProbe(
            quiet_cfg, env={probe_mod.ENV_OPT_IN: "1"}
        )
        start = time.monotonic()
        quiet_runner._run_capture_window()
        self.assertLess(time.monotonic() - start, 5.0)
        self.assertFalse(os.path.exists(quiet_log_dir))

    def test_trim_ring_excludes_active_paths(self):
        os.makedirs(self.ring_dir, exist_ok=True)
        base_time = time.time() - 200
        active_pcap = os.path.join(self.ring_dir, "lab_cap_active.pcap")
        active_dlf = os.path.join(self.ring_dir, "lab_cap_active.dlf")
        old_file = os.path.join(self.ring_dir, "lab_cap_old.dlf")
        newer_file = os.path.join(self.ring_dir, "lab_cap_newer.dlf")

        # Give active files the OLDEST mtimes to prove exclude_paths protects them.
        for idx, path in enumerate((active_pcap, active_dlf, old_file, newer_file)):
            with open(path, "wb") as fh:
                fh.write(b"Z" * 1024)
            os.utime(path, (base_time + idx, base_time + idx))

        # Pass one path via a non-normalized relative segment and one via a symlinked dir.
        ring_symlink = os.path.join(self.tmpdir, "ring_link")
        os.symlink(self.ring_dir, ring_symlink)
        excluded = (
            os.path.join(self.ring_dir, ".", "lab_cap_active.pcap"),
            os.path.join(ring_symlink, "lab_cap_active.dlf"),
        )

        # Cap allows 2.5 KiB (active files alone are 2 KiB); both non-active files should be trimmed.
        removed = probe_mod.trim_ring(
            self.ring_dir, cap_bytes=2500, exclude_paths=excluded
        )
        self.assertEqual(removed, 2)
        self.assertTrue(os.path.exists(active_pcap))
        self.assertTrue(os.path.exists(active_dlf))
        self.assertFalse(os.path.exists(old_file))
        self.assertFalse(os.path.exists(newer_file))

        # Even if cap is smaller than the active files alone, trim_ring must not delete them or loop.
        removed_again = probe_mod.trim_ring(
            self.ring_dir, cap_bytes=512, exclude_paths=excluded
        )
        self.assertEqual(removed_again, 0)
        self.assertTrue(os.path.exists(active_pcap))
        self.assertTrue(os.path.exists(active_dlf))

    def test_capture_window_rotates_early_when_active_files_exceed_cap(self):
        invocations_log = os.path.join(self.tmpdir, "invocations.txt")
        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_rotate.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import os, sys, time\n"
                "args = sys.argv[1:]\n"
                "pcap = args[args.index('--pcap-dump') + 1]\n"
                "dlf = args[args.index('--dlf-dump') + 1]\n"
                f"inv_file = {invocations_log!r}\n"
                "count = 0\n"
                "if os.path.exists(inv_file):\n"
                "    with open(inv_file, 'r', encoding='utf-8') as f:\n"
                "        count = len([ln for ln in f if ln.strip()])\n"
                "with open(inv_file, 'a', encoding='utf-8') as f:\n"
                "    f.write(f'{pcap}|{dlf}\\n')\n"
                "if count == 0:\n"
                "    # First window exceeds ring_cap_bytes (2048) and stays open.\n"
                "    with open(pcap, 'wb') as pf:\n"
                "        pf.write(b'P' * 2048)\n"
                "    with open(dlf, 'wb') as df:\n"
                "        df.write(b'D' * 2048)\n"
                "    time.sleep(30)\n"
                "else:\n"
                "    # Rotated window stays within cap and exits cleanly.\n"
                "    with open(pcap, 'wb') as pf:\n"
                "        pf.write(b'P' * 256)\n"
                "    with open(dlf, 'wb') as df:\n"
                "        df.write(b'D' * 256)\n"
                "    sys.exit(0)\n"
            )

        cfg = self._base_config(
            qcsuper_script=mock_qcsuper,
            ring_cap_bytes=2048,
            capture_seconds=5.0,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        pcap_path, dlf_path, trimmed = runner._run_capture_window()

        with open(invocations_log, "r", encoding="utf-8") as fh:
            windows = [ln.strip() for ln in fh if ln.strip()]
        self.assertEqual(len(windows), 2, f"Expected early rotation to a 2nd window, got {windows}")
        first_pcap, first_dlf = windows[0].split("|")
        second_pcap, second_dlf = windows[1].split("|")
        self.assertNotEqual(first_pcap, second_pcap)
        self.assertNotEqual(first_dlf, second_dlf)
        self.assertEqual(pcap_path, second_pcap)
        self.assertEqual(dlf_path, second_dlf)
        self.assertGreaterEqual(trimmed, 1)
        self.assertLessEqual(probe_mod.ring_size_bytes(self.ring_dir), 2048)

    def test_trim_ring_deprioritizes_dlf_on_tied_mtime(self):
        os.makedirs(self.ring_dir, exist_ok=True)
        tied_mtime = time.time() - 50
        dlf_path = os.path.join(self.ring_dir, "lab_cap_20260101_000000.dlf")
        pcap_path = os.path.join(self.ring_dir, "lab_cap_20260101_000000.pcap")
        log_path = os.path.join(self.ring_dir, "qcsuper_20260101_000000_0.log")
        for path in (dlf_path, pcap_path, log_path):
            with open(path, "wb") as fh:
                fh.write(b"A" * 1024)
            os.utime(path, (tied_mtime, tied_mtime))

        # Cap fits only 1 file: .pcap and .log must be evicted before .dlf on tied mtime.
        removed = probe_mod.trim_ring(self.ring_dir, cap_bytes=1500)
        self.assertEqual(removed, 2)
        self.assertTrue(os.path.exists(dlf_path))
        self.assertFalse(os.path.exists(pcap_path))
        self.assertFalse(os.path.exists(log_path))

        # Across distinct mtimes, oldest file is still evicted first even if it is a .dlf.
        newer_pcap = os.path.join(self.ring_dir, "lab_cap_20260101_000010.pcap")
        with open(newer_pcap, "wb") as fh:
            fh.write(b"B" * 1024)
        os.utime(newer_pcap, (tied_mtime + 10, tied_mtime + 10))
        removed_oldest = probe_mod.trim_ring(self.ring_dir, cap_bytes=1500)
        self.assertEqual(removed_oldest, 1)
        self.assertFalse(os.path.exists(dlf_path))
        self.assertTrue(os.path.exists(newer_pcap))

        # A single .dlf exceeding cap_bytes is still unlinked to enforce the hard flash cap.
        oversized_dlf = os.path.join(self.ring_dir, "lab_cap_oversized.dlf")
        with open(oversized_dlf, "wb") as fh:
            fh.write(b"C" * 2048)
        os.unlink(newer_pcap)
        removed_oversized = probe_mod.trim_ring(self.ring_dir, cap_bytes=1024)
        self.assertEqual(removed_oversized, 1)
        self.assertFalse(os.path.exists(oversized_dlf))
        self.assertEqual(probe_mod.ring_size_bytes(self.ring_dir), 0)

    def test_end_to_end_multi_window_rotation_preserves_dlf_frames_and_passes(self):
        mock_bridge = os.path.join(self.tmpdir, "mock_adb_bridge_multi.sh")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho 'Connection to Diag established'\nsleep 30\n")
        os.chmod(mock_bridge, 0o700)

        invocations_log = os.path.join(self.tmpdir, "multi_invocations.txt")
        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_multi.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import os, struct, sys, time\n"
                "args = sys.argv[1:]\n"
                "if '--info' in args:\n"
                "    print('Chipset: MSM8953 Firmware: MPSS.TA.2.3.c1')\n"
                "    sys.exit(0)\n"
                "pcap = args[args.index('--pcap-dump') + 1]\n"
                "dlf = args[args.index('--dlf-dump') + 1]\n"
                f"inv_file = {invocations_log!r}\n"
                "count = 0\n"
                "if os.path.exists(inv_file):\n"
                "    with open(inv_file, 'r', encoding='utf-8') as f:\n"
                "        count = len([ln for ln in f if ln.strip()])\n"
                "with open(inv_file, 'a', encoding='utf-8') as f:\n"
                "    f.write(f'{pcap}|{dlf}\\n')\n"
                "if count == 0:\n"
                "    # Window 0 holds the ONLY RRC MIB and RSSI -105, and exceeds ring_cap_bytes (1024).\n"
                "    phy = bytearray(32)\n"
                "    phy[17] = (-105) & 0xFF\n"
                "    rec_rrc = struct.pack('<HHQ', 16, 0xB0C0, 1) + b'ABCD'\n"
                "    rec_phy = struct.pack('<HHQ', 12 + len(phy), 0xB112, 2) + bytes(phy)\n"
                "    pad = struct.pack('<HHQ', 12 + 1200, 0x9999, 3) + (b'\\x00' * 1200)\n"
                "    with open(dlf, 'wb') as df:\n"
                "        df.write(rec_rrc + rec_phy + pad)\n"
                "    with open(pcap, 'wb') as pf:\n"
                "        pf.write(b'P' * 1200)\n"
                "    time.sleep(30)\n"
                "else:\n"
                "    # Window 1 has only a PHY RSSI (-80) frame and stays within cap.\n"
                "    phy = bytearray(32)\n"
                "    phy[17] = (-80) & 0xFF\n"
                "    rec_phy = struct.pack('<HHQ', 12 + len(phy), 0xB112, 4) + bytes(phy)\n"
                "    with open(dlf, 'wb') as df:\n"
                "        df.write(rec_phy)\n"
                "    with open(pcap, 'wb') as pf:\n"
                "        pf.write(b'P' * 64)\n"
                "    sys.exit(0)\n"
            )

        cfg = self._base_config(
            bridge_src=mock_bridge,
            qcsuper_script=mock_qcsuper,
            ring_cap_bytes=1024,
            capture_seconds=5.0,
            verify_bridge_freshness=False,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        code, report = runner.run()

        with open(invocations_log, "r", encoding="utf-8") as fh:
            windows = [ln.strip() for ln in fh if ln.strip()]
        self.assertEqual(len(windows), 2)
        first_dlf = windows[0].split("|")[1]
        self.assertFalse(os.path.exists(first_dlf), "Oversized window-0 DLF must be trimmed")

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["reason"], "REAL_SIGNAL_VERIFIED")
        self.assertEqual(report["frames"]["rrc_mib_0xb0c0"], 1)
        self.assertEqual(report["frames"]["phy_rssi_0xb112"], 2)
        self.assertEqual(report["frames"]["phy_rssi_dbm_min"], -105)
        self.assertEqual(report["frames"]["phy_rssi_dbm_max"], -80)
        self.assertLessEqual(report["ring"]["bytes"], 1024)
        self.assertGreaterEqual(report["ring"]["trimmed"], 1)

    def test_end_to_end_final_window_exceeding_cap_preserves_dlf_frames_and_passes(self):
        mock_bridge = os.path.join(self.tmpdir, "mock_adb_bridge_final_cap.sh")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho 'Connection to Diag established'\nsleep 30\n")
        os.chmod(mock_bridge, 0o700)

        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_final_cap.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import struct, sys\n"
                "args = sys.argv[1:]\n"
                "if '--info' in args:\n"
                "    print('Chipset: MSM8953 Firmware: MPSS.TA.2.3.c1')\n"
                "    sys.exit(0)\n"
                "pcap = args[args.index('--pcap-dump') + 1]\n"
                "dlf = args[args.index('--dlf-dump') + 1]\n"
                "phy = bytearray(32)\n"
                "phy[17] = (-88) & 0xFF\n"
                "rec_rrc = struct.pack('<HHQ', 16, 0xB0C0, 1) + b'ABCD'\n"
                "rec_phy = struct.pack('<HHQ', 12 + len(phy), 0xB112, 2) + bytes(phy)\n"
                "pad = struct.pack('<HHQ', 12 + 1000, 0x9999, 3) + (b'\\x00' * 1000)\n"
                "with open(dlf, 'wb') as df:\n"
                "    df.write(rec_rrc + rec_phy + pad)\n"
                "with open(pcap, 'wb') as pf:\n"
                "    pf.write(b'P' * 256)\n"
                "sys.exit(0)\n"
            )

        cfg = self._base_config(
            bridge_src=mock_bridge,
            qcsuper_script=mock_qcsuper,
            ring_cap_bytes=512,
            capture_seconds=3.0,
            verify_bridge_freshness=False,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        code, report = runner.run()

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["reason"], "REAL_SIGNAL_VERIFIED")
        self.assertEqual(report["frames"]["rrc_mib_0xb0c0"], 1)
        self.assertEqual(report["frames"]["phy_rssi_0xb112"], 1)
        self.assertEqual(report["frames"]["phy_rssi_dbm_min"], -88)
        self.assertEqual(report["frames"]["phy_rssi_dbm_max"], -88)
        # Oversized final DLF was trimmed to enforce the hard cap.
        remaining_dlfs = [
            name for name in os.listdir(self.ring_dir) if name.endswith(".dlf")
        ]
        self.assertEqual(remaining_dlfs, [])
        self.assertLessEqual(probe_mod.ring_size_bytes(self.ring_dir), 512)
        self.assertEqual(probe_mod.inspect_ring_dlfs(self.ring_dir)["rrc_mib_0xb0c0"], 0)
        self.assertLessEqual(report["ring"]["bytes"], 512)

    def test_default_capture_logs_placed_in_ring_dir_and_bounded_by_ring_cap(self):
        invocations_log = os.path.join(self.tmpdir, "log_rotate_invocations.txt")
        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_big_log.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import os, sys, time\n"
                "args = sys.argv[1:]\n"
                "pcap = args[args.index('--pcap-dump') + 1]\n"
                "dlf = args[args.index('--dlf-dump') + 1]\n"
                f"inv_file = {invocations_log!r}\n"
                "count = 0\n"
                "if os.path.exists(inv_file):\n"
                "    with open(inv_file, 'r', encoding='utf-8') as f:\n"
                "        count = len([ln for ln in f if ln.strip()])\n"
                "with open(inv_file, 'a', encoding='utf-8') as f:\n"
                "    f.write(f'{pcap}|{dlf}\\n')\n"
                "with open(pcap, 'wb') as pf:\n"
                "    pf.write(b'P' * 64)\n"
                "with open(dlf, 'wb') as df:\n"
                "    df.write(b'D' * 64)\n"
                "if count == 0:\n"
                "    # Only stdout/stderr log growth pushes active_paths above cap (2048).\n"
                "    sys.stdout.write('L' * 4096 + '\\n')\n"
                "    sys.stdout.flush()\n"
                "    time.sleep(30)\n"
                "else:\n"
                "    sys.stdout.write('WINDOW1_OK\\n')\n"
                "    sys.stdout.flush()\n"
                "    sys.exit(0)\n"
            )

        cfg = self._base_config(
            qcsuper_script=mock_qcsuper,
            ring_cap_bytes=2048,
            capture_seconds=5.0,
            quiet=False,
            log_dir=None,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        self.assertEqual(runner._resolve_capture_log_dir(), os.path.abspath(self.ring_dir))

        _, _, trimmed = runner._run_capture_window()

        with open(invocations_log, "r", encoding="utf-8") as fh:
            windows = [ln.strip() for ln in fh if ln.strip()]
        self.assertEqual(
            len(windows),
            2,
            "Active log growth above ring_cap_bytes must trigger early rotation",
        )
        self.assertGreaterEqual(trimmed, 1)
        self.assertLessEqual(probe_mod.ring_size_bytes(self.ring_dir), 2048)

        # No qcsuper_*.log files may be written to the report_path directory.
        report_dir_logs = [
            name
            for name in os.listdir(os.path.dirname(self.report_path))
            if name.startswith("qcsuper_") and name.endswith(".log")
        ]
        self.assertEqual(report_dir_logs, [])

        ring_logs = [
            name
            for name in os.listdir(self.ring_dir)
            if name.startswith("qcsuper_") and name.endswith(".log")
        ]
        self.assertEqual(len(ring_logs), 1)
        with open(os.path.join(self.ring_dir, ring_logs[0]), "r", encoding="utf-8") as fh:
            self.assertIn("WINDOW1_OK", fh.read())

    def test_custom_log_dir_trims_only_qcsuper_logs_and_bounds_combined_budget(self):
        custom_log_dir = os.path.join(self.tmpdir, "custom_logs")
        os.makedirs(custom_log_dir, exist_ok=True)

        # Unrelated file and symlink named qcsuper_*.log must never be deleted.
        unrelated_file = os.path.join(custom_log_dir, "keep_me.txt")
        with open(unrelated_file, "wb") as fh:
            fh.write(b"U" * 2048)

        symlink_target = os.path.join(self.tmpdir, "external_target.log")
        with open(symlink_target, "wb") as fh:
            fh.write(b"S" * 2048)
        symlink_log = os.path.join(custom_log_dir, "qcsuper_symlink.log")
        os.symlink(symlink_target, symlink_log)

        old_log = os.path.join(custom_log_dir, "qcsuper_20250101_000000_0.log")
        with open(old_log, "wb") as fh:
            fh.write(b"O" * 1500)
        old_mtime = time.time() - 300
        os.utime(old_log, (old_mtime, old_mtime))

        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_custom_log.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import sys\n"
                "args = sys.argv[1:]\n"
                "pcap = args[args.index('--pcap-dump') + 1]\n"
                "dlf = args[args.index('--dlf-dump') + 1]\n"
                "with open(pcap, 'wb') as pf:\n"
                "    pf.write(b'P' * 800)\n"
                "with open(dlf, 'wb') as df:\n"
                "    df.write(b'D' * 800)\n"
                "sys.stdout.write('N' * 300)\n"
                "sys.stdout.flush()\n"
            )

        cfg = self._base_config(
            qcsuper_script=mock_qcsuper,
            ring_cap_bytes=2048,
            capture_seconds=3.0,
            quiet=False,
            log_dir=custom_log_dir,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        _, _, trimmed = runner._run_capture_window()

        self.assertGreaterEqual(trimmed, 1)
        self.assertFalse(os.path.exists(old_log), "Oldest qcsuper_*.log must be trimmed")
        self.assertTrue(os.path.exists(unrelated_file), "Unrelated file must not be deleted")
        self.assertTrue(os.path.islink(symlink_log), "Symlink must not be deleted")
        self.assertTrue(os.path.exists(symlink_target), "Symlink target must not be deleted")

        combined_bytes = probe_mod.ring_size_bytes(self.ring_dir) + probe_mod._qcsuper_logs_size_bytes(
            custom_log_dir
        )
        self.assertLessEqual(combined_bytes, 2048)

        # If a new log alone pushes combined ring + log bytes over cap, it is also trimmed.
        mock_qcsuper_oversized_log = os.path.join(self.tmpdir, "mock_qcsuper_oversized_log.py")
        with open(mock_qcsuper_oversized_log, "w", encoding="utf-8") as fh:
            fh.write(
                "import sys\n"
                "args = sys.argv[1:]\n"
                "pcap = args[args.index('--pcap-dump') + 1]\n"
                "dlf = args[args.index('--dlf-dump') + 1]\n"
                "with open(pcap, 'wb') as pf:\n"
                "    pf.write(b'P' * 900)\n"
                "with open(dlf, 'wb') as df:\n"
                "    df.write(b'D' * 900)\n"
                "sys.stdout.write('X' * 1000)\n"
                "sys.stdout.flush()\n"
            )
        cfg2 = self._base_config(
            qcsuper_script=mock_qcsuper_oversized_log,
            ring_cap_bytes=2048,
            capture_seconds=3.0,
            quiet=False,
            log_dir=custom_log_dir,
        )
        runner2 = probe_mod.StandaloneDiagProbe(cfg2, env={probe_mod.ENV_OPT_IN: "1"})
        runner2._run_capture_window()

        combined_bytes_2 = probe_mod.ring_size_bytes(
            self.ring_dir
        ) + probe_mod._qcsuper_logs_size_bytes(custom_log_dir)
        self.assertLessEqual(combined_bytes_2, 2048)
        self.assertTrue(os.path.exists(unrelated_file))
        self.assertTrue(os.path.islink(symlink_log))

    def test_adb_bridge_c_binds_loopback_and_documents_ndk_rebuild(self):
        adb_bridge_dir = os.path.join(
            REPO_ROOT,
            "deck",
            "lte",
            "qcsuper",
            "src",
            "qcsuper",
            "inputs",
            "adb_bridge",
        )
        adb_bridge_c = os.path.join(adb_bridge_dir, "adb_bridge.c")
        adb_bridge_bin = os.path.join(adb_bridge_dir, "adb_bridge")
        adb_bridge_manifest = os.path.join(adb_bridge_dir, "adb_bridge.manifest.json")

        with open(adb_bridge_c, "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("htonl(INADDR_LOOPBACK)", src)
        self.assertNotIn("htonl(INADDR_ANY)", src)
        self.assertIn("ANDROID_NDK_HOME", probe_mod.ADB_BRIDGE_NDK_REBUILD_CMD)
        self.assertIn("aarch64-linux-android", probe_mod.ADB_BRIDGE_NDK_REBUILD_CMD)
        self.assertIn("adb_bridge", probe_mod.ADB_BRIDGE_NDK_REBUILD_CMD)

        # Verify committed ELF binary is 64-bit little-endian AArch64 PIE linked against /system/bin/linker64.
        with open(adb_bridge_bin, "rb") as fh:
            elf = fh.read()
        self.assertEqual(elf[:4], b"\x7fELF", "adb_bridge must be an ELF binary")
        self.assertEqual(elf[4], 2, "adb_bridge must be 64-bit ELF (ELFCLASS64)")
        self.assertEqual(elf[5], 1, "adb_bridge must be little-endian ELF (ELFDATA2LSB)")
        e_type, e_machine = struct.unpack_from("<HH", elf, 16)
        self.assertEqual(e_type, 3, "adb_bridge must be PIE (ET_DYN)")
        self.assertEqual(e_machine, 183, "adb_bridge must target AArch64 (EM_AARCH64)")

        e_phoff = struct.unpack_from("<Q", elf, 32)[0]
        e_phentsize, e_phnum = struct.unpack_from("<HH", elf, 54)
        interp = None
        for idx in range(e_phnum):
            ph_off = e_phoff + idx * e_phentsize
            p_type = struct.unpack_from("<I", elf, ph_off)[0]
            if p_type == 3:  # PT_INTERP
                p_offset, _, _, p_filesz = struct.unpack_from("<QQQQ", elf, ph_off + 8)
                interp = elf[p_offset : p_offset + p_filesz].rstrip(b"\x00")
                break
        self.assertEqual(interp, b"/system/bin/linker64")

        # Verify source-to-binary parity via manifest and embedded source SHA-256.
        freshness = probe_mod.verify_adb_bridge_freshness(
            adb_bridge_bin,
            manifest_path=adb_bridge_manifest,
            source_path=adb_bridge_c,
        )
        self.assertTrue(freshness["verified"])
        self.assertEqual(
            probe_mod.extract_embedded_source_sha256(adb_bridge_bin),
            freshness["source_sha256"],
        )

        # Verify binary encodes loopback 127.0.0.1:43555 and does NOT encode 0.0.0.0:43555.
        sockaddr_any_43555 = b"\x02\x00\xaa\x23\x00\x00\x00\x00"
        sockaddr_loopback_43555 = b"\x02\x00\xaa\x23\x7f\x00\x00\x01" + (b"\x00" * 8)
        self.assertNotIn(
            sockaddr_any_43555,
            elf,
            "Committed adb_bridge binary must not encode 0.0.0.0:43555",
        )
        self.assertIn(
            sockaddr_loopback_43555,
            elf,
            "Committed adb_bridge binary must encode 127.0.0.1:43555",
        )

    def test_freshness_gate_fails_closed_when_source_manifest_or_binary_is_stale(self):
        # Default ProbeConfig and CLI must enforce freshness verification.
        self.assertTrue(probe_mod.ProbeConfig().verify_bridge_freshness)
        default_args = probe_mod.build_arg_parser().parse_args([])
        self.assertFalse(default_args.skip_bridge_freshness_check)

        # Copy committed adb_bridge + source + manifest into an isolated directory.
        bridge_dir = os.path.join(self.tmpdir, "adb_bridge_copy")
        os.makedirs(bridge_dir, exist_ok=True)
        bin_copy = os.path.join(bridge_dir, "adb_bridge")
        src_copy = os.path.join(bridge_dir, "adb_bridge.c")
        manifest_copy = os.path.join(bridge_dir, "adb_bridge.manifest.json")
        shutil.copy2(probe_mod.DEFAULT_BRIDGE_SRC, bin_copy)
        shutil.copy2(probe_mod.DEFAULT_BRIDGE_SOURCE_C, src_copy)
        shutil.copy2(probe_mod.DEFAULT_BRIDGE_MANIFEST, manifest_copy)

        # Fresh copy passes staging and staged verification.
        staged = probe_mod.stage_adb_bridge(bin_copy, self.bridge_dst)
        freshness = probe_mod._verify_staged_binary(
            staged, manifest_path=manifest_copy, source_path=src_copy
        )
        self.assertTrue(freshness["verified"])

        # Tampering with staged binary fails _verify_staged_binary closed.
        with open(staged, "ab") as fh:
            fh.write(b"\x00")
        with self.assertRaises(probe_mod.BridgeFreshnessError) as ctx:
            probe_mod._verify_staged_binary(
                staged, manifest_path=manifest_copy, source_path=src_copy
            )
        self.assertIn(probe_mod.ADB_BRIDGE_NDK_REBUILD_CMD, str(ctx.exception))

        # Editing adb_bridge.c without rebuilding fails stage_adb_bridge and probe.run() closed.
        with open(src_copy, "a", encoding="utf-8") as fh:
            fh.write("\n/* stale source modification */\n")

        with self.assertRaises(probe_mod.BridgeFreshnessError) as stage_ctx:
            probe_mod.stage_adb_bridge(bin_copy, self.bridge_dst)
        self.assertIn(probe_mod.ADB_BRIDGE_NDK_REBUILD_CMD, str(stage_ctx.exception))

        cfg = self._base_config(bridge_src=bin_copy)
        with mock.patch.object(probe_mod.subprocess, "Popen") as popen_mock:
            runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
            code, report = runner.run()
        popen_mock.assert_not_called()
        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "STALE_ADB_BRIDGE")
        self.assertIs(report["bridge_freshness"]["verified"], False)
        self.assertIn(
            probe_mod.ADB_BRIDGE_NDK_REBUILD_CMD,
            report["bridge_freshness"]["error"],
        )
        self.assertEqual(
            report["bridge_freshness"]["ndk_rebuild_cmd"],
            probe_mod.ADB_BRIDGE_NDK_REBUILD_CMD,
        )

        # Report persisted and exclusive lockfile released.
        with open(self.report_path, "r", encoding="utf-8") as fh:
            persisted = json.load(fh)
        self.assertEqual(persisted["reason"], "STALE_ADB_BRIDGE")
        lock_fd = probe_mod.acquire_exclusive_lock(self.lockfile)
        self.assertIsNotNone(lock_fd)
        probe_mod.release_exclusive_lock(lock_fd)

        # Missing manifest also fails closed with STALE_ADB_BRIDGE.
        os.unlink(manifest_copy)
        with mock.patch.object(probe_mod.subprocess, "Popen") as popen_mock:
            runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
            code, report = runner.run()
        popen_mock.assert_not_called()
        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "STALE_ADB_BRIDGE")
        self.assertIn("manifest missing", report["bridge_freshness"]["error"])

    def _write_valid_dlf(self, path: str, rssi_dbm: int = -89, pad_bytes: int = 0) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(_make_dlf_record(probe_mod.LOG_LTE_RRC_OTA, b"\x01\x02\x03\x04"))
            fh.write(
                _make_dlf_record(
                    probe_mod.LOG_PHY_SERVING_RSSI, _make_phy_rssi_payload(rssi_dbm)
                )
            )
            if pad_bytes > 0:
                fh.write(_make_dlf_record(0x1234, b"\x00" * pad_bytes))

    def test_inspect_dlf_paths_scopes_to_given_files_and_skips_symlinks(self):
        os.makedirs(self.ring_dir, exist_ok=True)
        stale_dlf = os.path.join(self.ring_dir, "stale.dlf")
        current_dlf = os.path.join(self.ring_dir, "current.dlf")
        link_dlf = os.path.join(self.ring_dir, "link.dlf")
        missing_dlf = os.path.join(self.ring_dir, "missing.dlf")

        self._write_valid_dlf(stale_dlf, rssi_dbm=-75)
        self._write_valid_dlf(current_dlf, rssi_dbm=-95)
        os.symlink(stale_dlf, link_dlf)

        scoped = probe_mod.inspect_dlf_paths([current_dlf, link_dlf, missing_dlf, current_dlf])
        self.assertEqual(scoped["rrc_mib_0xb0c0"], 1)
        self.assertEqual(scoped["phy_rssi_0xb112"], 1)
        self.assertEqual(scoped["phy_rssi_dbm_min"], -95)
        self.assertEqual(scoped["phy_rssi_dbm_max"], -95)

        ring_totals = probe_mod.inspect_ring_dlfs(self.ring_dir)
        self.assertEqual(ring_totals["rrc_mib_0xb0c0"], 2)
        self.assertEqual(ring_totals["phy_rssi_0xb112"], 2)
        self.assertEqual(ring_totals["phy_rssi_dbm_min"], -95)
        self.assertEqual(ring_totals["phy_rssi_dbm_max"], -75)

    def test_stale_ring_dlf_does_not_mask_empty_capture(self):
        stale_dlf = os.path.join(self.ring_dir, "lab_cap_20250101_000000.dlf")
        self._write_valid_dlf(stale_dlf, rssi_dbm=-82)

        mock_bridge = os.path.join(self.tmpdir, "mock_adb_bridge_stale_empty.sh")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho 'Connection to Diag established'\nsleep 30\n")
        os.chmod(mock_bridge, 0o700)

        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_stale_empty.py")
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
            verify_bridge_freshness=False,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        code, report = runner.run()

        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "MISSING_REAL_SIGNAL")
        self.assertEqual(report["frames"]["rrc_mib_0xb0c0"], 0)
        self.assertEqual(report["frames"]["phy_rssi_0xb112"], 0)

    def test_stale_ring_dlf_does_not_mask_crashing_capture(self):
        stale_dlf = os.path.join(self.ring_dir, "lab_cap_20250101_000000.dlf")
        self._write_valid_dlf(stale_dlf, rssi_dbm=-84)

        mock_bridge = os.path.join(self.tmpdir, "mock_adb_bridge_crash.sh")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho 'Connection to Diag established'\nsleep 30\n")
        os.chmod(mock_bridge, 0o700)

        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_crash.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import sys\n"
                "args = sys.argv[1:]\n"
                "if '--info' in args:\n"
                "    print('Chipset: MSM8953 Firmware: MPSS.TA.2.3.c1')\n"
                "    sys.exit(0)\n"
                "if '--dlf-dump' in args:\n"
                "    sys.stderr.write('Could not communicate with the DIAG device through TCP\\n')\n"
                "    sys.exit(2)\n"
            )

        cfg = self._base_config(
            bridge_src=mock_bridge,
            qcsuper_script=mock_qcsuper,
            capture_seconds=2.0,
            verify_bridge_freshness=False,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        code, report = runner.run()

        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "CAPTURE_FAILED")
        self.assertEqual(report["capture_exit_code"], 2)
        self.assertIn("exited unexpectedly with code 2", report["capture_error"])
        self.assertEqual(report["frames"]["rrc_mib_0xb0c0"], 0)
        self.assertEqual(report["frames"]["phy_rssi_0xb112"], 0)

    def test_early_ring_rotation_retains_trimmed_window_frames_in_verdict(self):
        invocations_log = os.path.join(self.tmpdir, "rotate_verdict_invocations.txt")
        mock_bridge = os.path.join(self.tmpdir, "mock_adb_bridge_rot.sh")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho 'Connection to Diag established'\nsleep 30\n")
        os.chmod(mock_bridge, 0o700)

        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_rot_verdict.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import os, struct, sys, time\n"
                "args = sys.argv[1:]\n"
                "if '--info' in args:\n"
                "    print('Chipset: MSM8953 Firmware: MPSS.TA.2.3.c1')\n"
                "    sys.exit(0)\n"
                "pcap = args[args.index('--pcap-dump') + 1]\n"
                "dlf = args[args.index('--dlf-dump') + 1]\n"
                f"inv_file = {invocations_log!r}\n"
                "count = 0\n"
                "if os.path.exists(inv_file):\n"
                "    with open(inv_file, 'r', encoding='utf-8') as f:\n"
                "        count = len([ln for ln in f if ln.strip()])\n"
                "with open(inv_file, 'a', encoding='utf-8') as f:\n"
                "    f.write(f'{dlf}\\n')\n"
                "if count == 0:\n"
                "    open(pcap, 'wb').write(b'P' * 2048)\n"
                "    phy = bytearray(32)\n"
                "    phy[17] = (-88) & 0xFF\n"
                "    with open(dlf, 'wb') as df:\n"
                "        df.write(struct.pack('<HHQ', 16, 0xB0C0, 1) + b'ABCD')\n"
                "        df.write(struct.pack('<HHQ', 12 + len(phy), 0xB112, 2) + bytes(phy))\n"
                "        df.write(struct.pack('<HHQ', 12 + 2048, 0x1234, 3) + b'X' * 2048)\n"
                "    time.sleep(30)\n"
                "else:\n"
                "    open(pcap, 'wb').write(b'P' * 64)\n"
                "    open(dlf, 'wb').close()\n"
                "    sys.exit(0)\n"
            )

        cfg = self._base_config(
            bridge_src=mock_bridge,
            qcsuper_script=mock_qcsuper,
            ring_cap_bytes=2048,
            capture_seconds=5.0,
            verify_bridge_freshness=False,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        code, report = runner.run()

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["reason"], "REAL_SIGNAL_VERIFIED")
        self.assertEqual(report["frames"]["rrc_mib_0xb0c0"], 1)
        self.assertEqual(report["frames"]["phy_rssi_0xb112"], 1)
        self.assertEqual(report["frames"]["phy_rssi_dbm_min"], -88)
        self.assertGreaterEqual(report["ring"]["trimmed"], 1)

    def test_efs_probe_stderr_only_exit_zero_fails_verdict(self):
        mock_bridge = os.path.join(self.tmpdir, "mock_adb_bridge_efs_stderr.sh")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho 'Connection to Diag established'\nsleep 30\n")
        os.chmod(mock_bridge, 0o700)

        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_efs_stderr.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import struct, sys\n"
                "args = sys.argv[1:]\n"
                "if '--info' in args:\n"
                "    print('Chipset: MSM8953 Firmware: MPSS.TA.2.3.c1')\n"
                "    sys.exit(0)\n"
                "if '--efs-shell' in args:\n"
                "    sys.stdin.read()\n"
                "    sys.stderr.write('ERROR: Could not communicate with the DIAG device through TCP\\n')\n"
                "    sys.exit(0)\n"
                "if '--dlf-dump' in args:\n"
                "    dlf = args[args.index('--dlf-dump') + 1]\n"
                "    pcap = args[args.index('--pcap-dump') + 1]\n"
                "    open(pcap, 'wb').write(b'PCAP')\n"
                "    phy = bytearray(32)\n"
                "    phy[17] = (-93) & 0xFF\n"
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
            verify_bridge_freshness=False,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        code, report = runner.run()

        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "EFS_PROBE_FAILED")
        self.assertEqual(report["frames"]["rrc_mib_0xb0c0"], 1)
        self.assertEqual(report["frames"]["phy_rssi_0xb112"], 1)
        self.assertIs(report["efs_probe"]["verified"], False)
        self.assertEqual(report["efs_probe"]["output_excerpt"], "")
        self.assertIn("Could not communicate", report["efs_probe"]["stderr_excerpt"])
        self.assertIn("no stdout", report["efs_probe"]["error"])

    def test_efs_probe_nonzero_exit_fails_verdict_even_with_valid_signal(self):
        mock_bridge = os.path.join(self.tmpdir, "mock_adb_bridge_efs_rc1.sh")
        with open(mock_bridge, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho 'Connection to Diag established'\nsleep 30\n")
        os.chmod(mock_bridge, 0o700)

        mock_qcsuper = os.path.join(self.tmpdir, "mock_qcsuper_efs_rc1.py")
        with open(mock_qcsuper, "w", encoding="utf-8") as fh:
            fh.write(
                "import struct, sys\n"
                "args = sys.argv[1:]\n"
                "if '--info' in args:\n"
                "    print('Chipset: MSM8953 Firmware: MPSS.TA.2.3.c1')\n"
                "    sys.exit(0)\n"
                "if '--efs-shell' in args:\n"
                "    sys.stdin.read()\n"
                "    print('partial stdout before failure')\n"
                "    sys.stderr.write('EFS2 handshake failed\\n')\n"
                "    sys.exit(1)\n"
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
            capture_seconds=2.0,
            efs_probe=True,
            verify_bridge_freshness=False,
        )
        runner = probe_mod.StandaloneDiagProbe(cfg, env={probe_mod.ENV_OPT_IN: "1"})
        code, report = runner.run()

        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "EFS_PROBE_FAILED")
        self.assertIs(report["efs_probe"]["verified"], False)
        self.assertEqual(report["efs_probe"]["returncode"], 1)
        self.assertIn("EFS2 handshake failed", report["efs_probe"]["stderr_excerpt"])
        self.assertIn("exited with code 1", report["efs_probe"]["error"])


if __name__ == "__main__":
    unittest.main()
