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

    def test_adb_bridge_c_binds_loopback_and_documents_ndk_rebuild(self):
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
        with open(adb_bridge_c, "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("htonl(INADDR_LOOPBACK)", src)
        self.assertNotIn("htonl(INADDR_ANY)", src)
        self.assertIn("aarch64-linux-android", probe_mod.ADB_BRIDGE_NDK_REBUILD_CMD)
        self.assertIn("adb_bridge", probe_mod.ADB_BRIDGE_NDK_REBUILD_CMD)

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
