#!/usr/bin/env python3
"""Offline unit tests for deck/lab/usb_gadget_probe/."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from deck.lab import usb_gadget_probe as pkg  # noqa: E402
from deck.lab.usb_gadget_probe import inventory, probe, rollback  # noqa: E402


def _make_runner(
    usb_config: str | None = "mtp,adb",
    usb_state: str | None = "mtp,adb",
    getprop_available: bool = True,
    rndis_present: bool = True,
    rndis_up: bool = True,
    rndis_ip: str = "10.77.77.2",
    ip_available: bool = True,
):
    """Return a deterministic read-only command runner for offline unit tests."""

    def _run(cmd, timeout=2.0):
        prog = cmd[0]
        if prog == "getprop":
            if not getprop_available:
                return 127, "", "not found"
            key = cmd[1] if len(cmd) > 1 else ""
            if key == "sys.usb.config":
                return 0, f"{usb_config or ''}\n", ""
            if key == "sys.usb.state":
                return 0, f"{usb_state or ''}\n", ""
            return 0, "\n", ""
        if prog == "ip":
            if not ip_available:
                return 127, "", "not found"
            if cmd[1:3] == ["link", "show"]:
                if not rndis_present:
                    return 1, "", 'Device "rndis0" does not exist.'
                state = "UP" if rndis_up else "DOWN"
                flags = "BROADCAST,MULTICAST,UP,LOWER_UP" if rndis_up else "BROADCAST,MULTICAST"
                return 0, f"5: rndis0: <{flags}> mtu 1500 state {state}\n", ""
            if cmd[1:4] == ["addr", "show", "dev"]:
                if not rndis_present:
                    return 1, "", 'Device "rndis0" does not exist.'
                ip_line = f"    inet {rndis_ip}/24 scope global rndis0\n" if rndis_ip else ""
                return 0, f"5: rndis0: <UP>\n{ip_line}", ""
        return 127, "", "not found"

    return _run


class TestUsbGadgetProbe(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_usb_gadget_test_")
        self.sysfs_root = os.path.join(self.tmpdir, "sys", "class", "android_usb", "android0")
        self.net_sysfs_root = os.path.join(self.tmpdir, "sys", "class", "net")
        self.proc_root = os.path.join(self.tmpdir, "proc")
        self.lockfile = os.path.join(self.tmpdir, "usb_gadget_lab.lock")
        self.report_path = os.path.join(self.tmpdir, "usb_gadget_lab_report.json")
        self.diag_path = os.path.join(self.tmpdir, "dev", "diag")
        os.makedirs(self.proc_root, exist_ok=True)
        os.makedirs(self.net_sysfs_root, exist_ok=True)
        os.makedirs(os.path.dirname(self.diag_path), exist_ok=True)
        with open(self.diag_path, "wb") as fh:
            fh.write(b"")

    def tearDown(self):
        # Ensure any read-only test files are writable before cleanup.
        for root, dirs, files in os.walk(self.tmpdir):
            for d in dirs:
                try:
                    os.chmod(os.path.join(root, d), 0o755)
                except OSError:
                    pass
            for f in files:
                try:
                    os.chmod(os.path.join(root, f), 0o644)
                except OSError:
                    pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _populate_mock_sysfs(
        self,
        functions: str = "mtp,adb",
        enable: str = "1",
        state: str = "CONFIGURED",
        id_vendor: str = "17ef",
        id_product: str = "7a12",
        b_device_class: str = "0",
        func_dirs: tuple[str, ...] = ("f_rndis", "f_adb", "f_acm", "f_mass_storage", "f_mtp", "f_gps"),
    ) -> None:
        os.makedirs(self.sysfs_root, exist_ok=True)
        attrs = {
            "functions": functions,
            "enable": enable,
            "state": state,
            "idVendor": id_vendor,
            "idProduct": id_product,
            "bDeviceClass": b_device_class,
        }
        for name, val in attrs.items():
            with open(os.path.join(self.sysfs_root, name), "w", encoding="utf-8") as fh:
                fh.write(f"{val}\n")
        for fdir in func_dirs:
            full = os.path.join(self.sysfs_root, fdir)
            os.makedirs(full, exist_ok=True)
            with open(os.path.join(full, "instances"), "w", encoding="utf-8") as fh:
                fh.write("1\n")

    def _add_fake_proc(self, pid: int, comm: str, cmdline: list[str], fd_targets: list[str]) -> None:
        pdir = os.path.join(self.proc_root, str(pid))
        fd_dir = os.path.join(pdir, "fd")
        os.makedirs(fd_dir, exist_ok=True)
        with open(os.path.join(pdir, "comm"), "w", encoding="utf-8") as fh:
            fh.write(comm + "\n")
        with open(os.path.join(pdir, "cmdline"), "wb") as fh:
            fh.write(b"\0".join(arg.encode("utf-8") for arg in cmdline) + b"\0")
        for idx, target in enumerate(fd_targets, start=3):
            os.symlink(target, os.path.join(fd_dir, str(idx)))

    def _read_attr(self, name: str) -> str:
        with open(os.path.join(self.sysfs_root, name), "r", encoding="utf-8") as fh:
            return fh.read().strip()

    def _base_config(self, **overrides) -> probe.ProbeConfig:
        kwargs = dict(
            sysfs_root=self.sysfs_root,
            net_sysfs_root=self.net_sysfs_root,
            lockfile=self.lockfile,
            report_path=self.report_path,
            proc_root=self.proc_root,
            diag_path=self.diag_path,
            profile=None,
            duration=0.3,
            poll_interval=0.05,
        )
        kwargs.update(overrides)
        return probe.ProbeConfig(**kwargs)

    # 1. Stage 1 inventory & zero sysfs writes
    def test_stage1_inventory_and_opt_in_gate_zero_writes(self):
        self._populate_mock_sysfs()
        # Make sysfs files read-only (0o444) to prove Stage 1 performs ZERO writes.
        for attr in pkg.SYSFS_ATTRIBUTES:
            os.chmod(os.path.join(self.sysfs_root, attr), 0o444)

        runner = _make_runner(usb_config="mtp,adb", usb_state="mtp,adb", rndis_present=True)
        cfg = self._base_config()
        for env in ({}, {pkg.ENV_OPT_IN: "0"}, {pkg.ENV_OPT_IN: "true"}):
            p = probe.UsbGadgetProbe(cfg, env=env, runner=runner)
            code, report = p.run()
            self.assertEqual(code, 0)
            self.assertEqual(report["status"], pkg.STANDBY_OPT_IN_REQUIRED)
            self.assertEqual(report["stage1_writes"], 0)
            self.assertEqual(report["synthetic_values"], 0)
            sysfs = report["stage1"]["sysfs"]
            self.assertTrue(sysfs["sysfs_present"])
            self.assertEqual(sysfs["attributes"]["functions"], "mtp,adb")
            self.assertEqual(sysfs["attributes"]["idVendor"], "17ef")
            self.assertEqual(sysfs["attributes"]["idProduct"], "7a12")
            self.assertEqual(sysfs["attributes"]["bDeviceClass"], "0")
            self.assertIn("f_rndis", sysfs["function_dirs"])
            self.assertIn("f_acm", sysfs["function_dirs"])
            self.assertIn("f_mass_storage", sysfs["function_dirs"])
            self.assertEqual(report["stage1"]["props"]["sys.usb.config"], "mtp,adb")
            self.assertTrue(report["stage1"]["rndis0"]["has_expected_ip"])
            self.assertTrue(os.path.isfile(self.report_path))
            with open(self.report_path, "r", encoding="utf-8") as fh:
                disk_report = json.load(fh)
            self.assertEqual(disk_report["status"], pkg.STANDBY_OPT_IN_REQUIRED)

        # Also verify opt-in without --profile still returns STANDBY_OPT_IN_REQUIRED.
        p = probe.UsbGadgetProbe(cfg, env={pkg.ENV_OPT_IN: "1"}, runner=runner)
        code, report = p.run()
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], pkg.STANDBY_OPT_IN_REQUIRED)
        self.assertFalse(os.path.exists(self.lockfile))

    # 2. STANDBY_SYSFS_ABSENT when /sys/class/android_usb/android0 is unavailable
    def test_stage1_sysfs_absent_reports_standby(self):
        runner = _make_runner(getprop_available=False, ip_available=False)
        cfg = self._base_config(sysfs_root=os.path.join(self.tmpdir, "nonexistent_sysfs"))
        p = probe.UsbGadgetProbe(cfg, env={}, runner=runner)
        code, report = p.run()
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], pkg.STANDBY_SYSFS_ABSENT)
        self.assertFalse(report["stage1"]["sysfs"]["sysfs_present"])
        self.assertFalse(report["stage1"]["props"]["getprop_available"])
        self.assertTrue(os.path.isfile(self.report_path))

    # 3. Stage 1 degrades cleanly when getprop and ip are absent (uses sysfs net fallback)
    def test_stage1_degrades_cleanly_without_getprop_or_ip(self):
        self._populate_mock_sysfs()
        rndis_net = os.path.join(self.net_sysfs_root, "rndis0")
        os.makedirs(rndis_net, exist_ok=True)
        with open(os.path.join(rndis_net, "operstate"), "w", encoding="utf-8") as fh:
            fh.write("up\n")
        runner = _make_runner(getprop_available=False, ip_available=False)
        cfg = self._base_config()
        p = probe.UsbGadgetProbe(cfg, env={}, runner=runner)
        code, report = p.run()
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], pkg.STANDBY_OPT_IN_REQUIRED)
        self.assertFalse(report["stage1"]["props"]["getprop_available"])
        self.assertIsNone(report["stage1"]["props"]["sys.usb.config"])
        self.assertEqual(report["stage1"]["rndis0"]["source"], "sysfs")
        self.assertTrue(report["stage1"]["rndis0"]["present"])
        self.assertTrue(report["stage1"]["rndis0"]["up"])

    # 4. Unsafe profile rejection (omits adb, contains diag, not allowlisted, or missing f_*)
    def test_stage2_rejects_unsafe_profiles(self):
        self._populate_mock_sysfs(func_dirs=("f_rndis", "f_adb", "f_acm"))
        runner = _make_runner()

        unsafe_profiles = [
            "rndis",                   # omits adb
            "rndis,acm",               # omits adb
            "diag,adb",                # diag forbidden
            "rndis,adb,diag",          # diag forbidden
            "rndis,adb,hid",           # not in allowlist
            "rndis,adb,mass_storage",  # f_mass_storage absent from Stage 1 inventory
            "rndis,adb,rndis",         # duplicate function
            "",                        # empty
        ]
        for bad_profile in unsafe_profiles:
            cfg = self._base_config(profile=bad_profile)
            p = probe.UsbGadgetProbe(cfg, env={pkg.ENV_OPT_IN: "1"}, runner=runner)
            code, report = p.run()
            self.assertEqual(code, 0)
            if bad_profile == "":
                self.assertEqual(report["status"], pkg.STANDBY_OPT_IN_REQUIRED)
            else:
                self.assertEqual(report["status"], pkg.STANDBY_UNSAFE_PROFILE, msg=f"profile={bad_profile}")
            # Baseline untouched
            self.assertEqual(self._read_attr("functions"), "mtp,adb")
            self.assertFalse(os.path.exists(self.lockfile))

    def test_validate_profile_accepts_f_ffs_for_adb(self):
        ok, reason, funcs = probe.validate_profile("rndis,adb,acm", ["rndis", "ffs", "acm"])
        self.assertTrue(ok, msg=reason)
        self.assertEqual(funcs, ["rndis", "adb", "acm"])

        ok2, _reason2, _ = probe.validate_profile("rndis,adb", ["rndis", "acm"])
        self.assertFalse(ok2)

    # 5. STANDBY_DIAG_ACTIVE when diag is in sys.usb.config or /dev/diag held by lte_watch.py
    def test_stage2_rejects_when_diag_active_in_props(self):
        self._populate_mock_sysfs()
        runner = _make_runner(usb_config="diag,adb", usb_state="diag,adb")
        cfg = self._base_config(profile="rndis,adb,acm")
        p = probe.UsbGadgetProbe(cfg, env={pkg.ENV_OPT_IN: "1"}, runner=runner)
        code, report = p.run()
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], pkg.STANDBY_DIAG_ACTIVE)
        self.assertEqual(self._read_attr("functions"), "mtp,adb")

    def test_stage2_rejects_when_lte_watch_holds_dev_diag(self):
        self._populate_mock_sysfs()
        self._add_fake_proc(
            4242,
            "python3",
            ["python3", "/root/deck/lte/lte_watch.py"],
            [self.diag_path],
        )
        runner = _make_runner(usb_config="mtp,adb")
        cfg = self._base_config(profile="rndis,adb,acm")
        p = probe.UsbGadgetProbe(cfg, env={pkg.ENV_OPT_IN: "1"}, runner=runner)
        code, report = p.run()
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], pkg.STANDBY_DIAG_ACTIVE)
        self.assertTrue(report["stage1"]["diag_holders"][0]["is_lte_watch"])
        self.assertEqual(self._read_attr("functions"), "mtp,adb")

    # 6. Lock contention and symlink lockfile refusal (O_NOFOLLOW)
    def test_stage2_lock_contention_and_symlink_refusal(self):
        self._populate_mock_sysfs()
        runner = _make_runner()

        # Hold exclusive flock in this process.
        fd = os.open(self.lockfile, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            cfg = self._base_config(profile="rndis,adb,acm")
            p = probe.UsbGadgetProbe(cfg, env={pkg.ENV_OPT_IN: "1"}, runner=runner)
            code, report = p.run()
            self.assertEqual(code, 0)
            self.assertEqual(report["status"], pkg.STANDBY_LOCK_CONTENDED)
            # Active lockfile must NOT be unlinked by contended caller.
            self.assertTrue(os.path.exists(self.lockfile))
            self.assertEqual(self._read_attr("functions"), "mtp,adb")
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            os.unlink(self.lockfile)

        # Symlink lockfile must be refused via O_NOFOLLOW.
        real_target = os.path.join(self.tmpdir, "real_target.txt")
        with open(real_target, "w", encoding="utf-8") as fh:
            fh.write("sentinel\n")
        os.symlink(real_target, self.lockfile)
        cfg = self._base_config(profile="rndis,adb,acm")
        p = probe.UsbGadgetProbe(cfg, env={pkg.ENV_OPT_IN: "1"}, runner=runner)
        code, report = p.run()
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], pkg.STANDBY_LOCK_CONTENDED)
        with open(real_target, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "sentinel\n")

    # 7. STANDBY_PERMISSION_DENIED when sysfs is read-only
    def test_stage2_permission_denied_on_unwritable_sysfs(self):
        self._populate_mock_sysfs()
        os.chmod(os.path.join(self.sysfs_root, "enable"), 0o444)
        runner = _make_runner()
        cfg = self._base_config(profile="rndis,adb,acm")
        p = probe.UsbGadgetProbe(cfg, env={pkg.ENV_OPT_IN: "1"}, runner=runner)
        code, report = p.run()
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], pkg.STANDBY_PERMISSION_DENIED)
        self.assertFalse(os.path.exists(self.lockfile))

    # 8. Stage 2 happy path, timeout rollback, duration cap, zero orphaned lockfiles
    def test_stage2_bounded_probe_and_automatic_timeout_rollback(self):
        self._populate_mock_sysfs(
            functions="mtp,adb",
            enable="1",
            state="CONFIGURED",
            id_vendor="17ef",
            id_product="7a12",
        )
        runner = _make_runner(usb_config="mtp,adb", rndis_present=True, rndis_up=True, rndis_ip="10.77.77.2")
        cfg = self._base_config(profile="rndis,adb,acm", duration=0.25, poll_interval=0.05)
        p = probe.UsbGadgetProbe(cfg, env={pkg.ENV_OPT_IN: "1"}, runner=runner)

        t0 = time.monotonic()
        code, report = p.run()
        elapsed = time.monotonic() - t0

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["stage2_status"], "VERIFIED_AND_ROLLED_BACK")
        self.assertLess(elapsed, 5.0)

        s2 = report["stage2"]
        self.assertTrue(s2["applied"])
        self.assertTrue(s2["configured_observed"])
        self.assertTrue(s2["rndis_healthy_observed"])
        self.assertGreaterEqual(s2["sample_count"], 1)
        self.assertEqual(s2["samples"][0]["functions"], "rndis,adb,acm")
        self.assertEqual(s2["rollback_trigger"], "TIMEOUT")
        self.assertTrue(s2["rollback"]["succeeded"])

        # Baseline fully restored and zero orphaned lockfiles.
        self.assertEqual(self._read_attr("functions"), "mtp,adb")
        self.assertEqual(self._read_attr("idVendor"), "17ef")
        self.assertEqual(self._read_attr("idProduct"), "7a12")
        self.assertEqual(self._read_attr("enable"), "1")
        self.assertFalse(os.path.exists(self.lockfile))

    def test_duration_clamping(self):
        eff, capped = rollback.clamp_duration(300.0)
        self.assertEqual(eff, pkg.MAX_DURATION_SECONDS)
        self.assertTrue(capped)

        eff2, capped2 = rollback.clamp_duration(30.0)
        self.assertEqual(eff2, 30.0)
        self.assertFalse(capped2)

        with self.assertRaises(ValueError):
            rollback.clamp_duration(0)
        with self.assertRaises(ValueError):
            rollback.clamp_duration(-5)

    # 9. Stage 2 error mid-apply triggers automatic baseline rollback
    def test_stage2_partial_write_error_restores_baseline(self):
        self._populate_mock_sysfs(functions="mtp,adb", enable="1")
        # enable is writable (first write sets enable=0), functions is read-only (triggers error).
        os.chmod(os.path.join(self.sysfs_root, "functions"), 0o444)
        runner = _make_runner()
        cfg = self._base_config(profile="rndis,adb,acm", duration=2.0)
        p = probe.UsbGadgetProbe(cfg, env={pkg.ENV_OPT_IN: "1"}, runner=runner)
        code, report = p.run()
        self.assertEqual(code, 0)
        self.assertIn("ERROR", report["status"])
        # enable must be restored back to 1!
        self.assertEqual(self._read_attr("enable"), "1")
        self.assertFalse(os.path.exists(self.lockfile))

    # 10. Real subprocess SIGTERM rollback within < 5 seconds and zero orphaned lockfiles
    def test_stage2_sigterm_rollback_subprocess(self):
        self._populate_mock_sysfs(
            functions="mtp,adb",
            enable="1",
            state="CONFIGURED",
            id_vendor="17ef",
            id_product="7a12",
        )
        env = os.environ.copy()
        env[pkg.ENV_OPT_IN] = "1"
        env["PYTHONPATH"] = REPO_ROOT

        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "deck.lab.usb_gadget_probe",
                "--sysfs-root",
                self.sysfs_root,
                "--net-sysfs-root",
                self.net_sysfs_root,
                "--proc-root",
                self.proc_root,
                "--diag-path",
                self.diag_path,
                "--lockfile",
                self.lockfile,
                "--report-path",
                self.report_path,
                "--profile",
                "rndis,adb,acm",
                "--duration",
                "30",
                "--poll-interval",
                "0.05",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        # Wait until Stage 2 has written the composite profile.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if self._read_attr("functions") == "rndis,adb,acm":
                break
            time.sleep(0.02)
        self.assertEqual(self._read_attr("functions"), "rndis,adb,acm")
        self.assertTrue(os.path.exists(self.lockfile))

        t_sig = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=5.0)
        rollback_elapsed = time.monotonic() - t_sig

        self.assertEqual(proc.returncode, 0, msg=f"stderr={stderr}")
        self.assertLess(rollback_elapsed, 5.0)

        report = json.loads(stdout)
        self.assertEqual(report["status"], "ROLLED_BACK_SIGNAL")
        self.assertEqual(report["stage2"]["rollback_trigger"], "SIGTERM")
        self.assertTrue(report["stage2"]["rollback"]["succeeded"])

        # Baseline restored and zero orphaned lockfiles.
        self.assertEqual(self._read_attr("functions"), "mtp,adb")
        self.assertEqual(self._read_attr("idVendor"), "17ef")
        self.assertEqual(self._read_attr("idProduct"), "7a12")
        self.assertEqual(self._read_attr("enable"), "1")
        self.assertFalse(os.path.exists(self.lockfile))

    # 11. POSIX android_probe.sh helper Stage 1 & Stage 2 rollback tests
    def test_android_probe_sh_stage1_and_stage2_rollback(self):
        script = os.path.join(REPO_ROOT, "deck", "lab", "usb_gadget_probe", "android_probe.sh")
        self.assertTrue(os.path.isfile(script))

        # Absent sysfs -> STANDBY_SYSFS_ABSENT
        res_absent = subprocess.run(
            [
                "sh",
                script,
                "--sysfs-root",
                os.path.join(self.tmpdir, "no_sysfs"),
                "--report-path",
                self.report_path,
                "--lockfile",
                self.lockfile,
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(res_absent.returncode, 0, msg=res_absent.stderr)
        data_absent = json.loads(res_absent.stdout)
        self.assertEqual(data_absent["status"], pkg.STANDBY_SYSFS_ABSENT)

        # Present sysfs without opt-in -> STANDBY_OPT_IN_REQUIRED
        self._populate_mock_sysfs(functions="mtp,adb", enable="1", state="CONFIGURED")
        res_s1 = subprocess.run(
            [
                "sh",
                script,
                "--sysfs-root",
                self.sysfs_root,
                "--report-path",
                self.report_path,
                "--lockfile",
                self.lockfile,
                "--proc-root",
                self.proc_root,
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(res_s1.returncode, 0, msg=res_s1.stderr)
        data_s1 = json.loads(res_s1.stdout)
        self.assertEqual(data_s1["status"], pkg.STANDBY_OPT_IN_REQUIRED)
        self.assertIn("f_rndis", data_s1["function_dirs"])

        # Stage 2 bounded run with timeout rollback
        env = os.environ.copy()
        env[pkg.ENV_OPT_IN] = "1"
        res_s2 = subprocess.run(
            [
                "sh",
                script,
                "--sysfs-root",
                self.sysfs_root,
                "--report-path",
                self.report_path,
                "--lockfile",
                self.lockfile,
                "--proc-root",
                self.proc_root,
                "--profile",
                "rndis,adb,acm",
                "--duration",
                "1",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(res_s2.returncode, 0, msg=res_s2.stderr)
        data_s2 = json.loads(res_s2.stdout)
        self.assertEqual(data_s2["status"], "PASS")
        self.assertEqual(self._read_attr("functions"), "mtp,adb")
        self.assertEqual(self._read_attr("enable"), "1")
        self.assertFalse(os.path.exists(self.lockfile))


if __name__ == "__main__":
    unittest.main()
