import os
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_supervisor  # noqa: E402


def _make_fake_proc(root, procs):
    """Populate a fake /proc directory mapping pid_str -> list[str] argv."""
    for pid, argv in procs.items():
        pdir = os.path.join(root, str(pid))
        os.makedirs(pdir, exist_ok=True)
        with open(os.path.join(pdir, "cmdline"), "wb") as fh:
            fh.write(b"\x00".join(a.encode("utf-8") for a in argv) + b"\x00")


def _make_script(path, mode=0o700, content="#!/bin/sh\n"):
    parent = os.path.dirname(path)
    if not os.path.exists(parent):
        os.makedirs(parent, mode=0o700, exist_ok=True)
        os.chmod(parent, 0o700)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.chmod(path, mode)


class TestDeckSupervisorTrustChecks(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.uid = os.getuid()
        self.deck = os.path.join(self.tmpdir.name, "deck")
        os.makedirs(self.deck, mode=0o700)
        os.chmod(self.deck, 0o700)
        self.script = os.path.join(self.deck, "ble_poll.sh")
        _make_script(self.script, 0o700)

    def test_valid_script_passes_with_matching_uid(self):
        ok, err = deck_supervisor.verify_trusted_script(
            self.script, expected_uid=self.uid
        )
        self.assertTrue(ok, err)
        self.assertEqual(err, "")

    def test_non_root_file_rejected_by_default_uid_zero(self):
        if self.uid == 0:
            self.skipTest("running as root")
        ok, err = deck_supervisor.verify_trusted_script(self.script)
        self.assertFalse(ok)
        self.assertIn("expected 0", err)

    def test_symlinked_script_rejected(self):
        sym = os.path.join(self.deck, "sym.sh")
        os.symlink(self.script, sym)
        ok, err = deck_supervisor.verify_trusted_script(sym, expected_uid=self.uid)
        self.assertFalse(ok)
        self.assertIn("symlink", err)

    def test_script_in_symlinked_parent_dir_rejected(self):
        sym_dir = os.path.join(self.tmpdir.name, "sym_deck")
        os.symlink(self.deck, sym_dir)
        ok, err = deck_supervisor.verify_trusted_script(
            os.path.join(sym_dir, "ble_poll.sh"), expected_uid=self.uid
        )
        self.assertFalse(ok)
        self.assertIn("symlink", err)

    def test_group_and_world_writable_scripts_rejected(self):
        for bad_mode in (0o770, 0o720, 0o702, 0o777):
            os.chmod(self.script, bad_mode)
            ok, err = deck_supervisor.verify_trusted_script(
                self.script, expected_uid=self.uid
            )
            self.assertFalse(ok, "mode %04o should be rejected" % bad_mode)
            self.assertIn("group/world-writable", err)

    def test_group_and_world_writable_parent_dir_rejected(self):
        for bad_mode in (0o770, 0o702, 0o777):
            os.chmod(self.deck, bad_mode)
            ok, err = deck_supervisor.verify_trusted_script(
                self.script, expected_uid=self.uid
            )
            self.assertFalse(ok, "parent mode %04o should be rejected" % bad_mode)
            self.assertIn("group/world-writable", err)
        os.chmod(self.deck, 0o700)

    def test_missing_script_and_directory_as_script_rejected(self):
        ok, _ = deck_supervisor.verify_trusted_script(
            os.path.join(self.deck, "nope.py"), expected_uid=self.uid
        )
        self.assertFalse(ok)
        subdir = os.path.join(self.deck, "subdir.py")
        os.makedirs(subdir, mode=0o700)
        ok, err = deck_supervisor.verify_trusted_script(subdir, expected_uid=self.uid)
        self.assertFalse(ok)
        self.assertIn("not a regular file", err)

    def test_trusted_log_checks(self):
        log_dir = os.path.join(self.deck, "logs")
        os.makedirs(log_dir, mode=0o700)
        os.chmod(log_dir, 0o700)
        log_path = os.path.join(log_dir, "deck.log")

        ok, err = deck_supervisor.verify_trusted_log(log_path, expected_uid=self.uid)
        self.assertTrue(ok, err)

        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write("ok\n")
        os.chmod(log_path, 0o600)
        ok, err = deck_supervisor.verify_trusted_log(log_path, expected_uid=self.uid)
        self.assertTrue(ok, err)

        os.chmod(log_path, 0o666)
        ok, err = deck_supervisor.verify_trusted_log(log_path, expected_uid=self.uid)
        self.assertFalse(ok)
        self.assertIn("group/world-writable", err)
        os.chmod(log_path, 0o600)

        sym_log = os.path.join(log_dir, "sym.log")
        os.symlink(log_path, sym_log)
        ok, err = deck_supervisor.verify_trusted_log(sym_log, expected_uid=self.uid)
        self.assertFalse(ok)
        self.assertIn("symlink", err)

    def test_legacy_ble_poll_refused_with_migration_warning(self):
        legacy = os.path.join(self.tmpdir.name, "legacy_ble_poll.sh")
        _make_script(legacy, 0o700)
        missing_new = os.path.join(self.deck, "missing_ble_poll.sh")

        ok, err = deck_supervisor.check_ble_poll_target(
            missing_new, legacy_ble=legacy, expected_uid=self.uid
        )
        self.assertFalse(ok)
        self.assertIn("migrate to", err)

        ok, err = deck_supervisor.check_ble_poll_target(
            self.script, legacy_ble=legacy, expected_uid=self.uid
        )
        self.assertTrue(ok, err)

    def test_wifi_motion_lab_target_checks_deck_lab_and_script(self):
        lab_script = os.path.join(self.deck, "lab", "wifi_motion_lab.py")
        _make_script(lab_script, 0o700)
        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            lab_script, expected_uid=self.uid
        )
        self.assertTrue(ok, err)

        os.chmod(self.deck, 0o770)
        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            lab_script, expected_uid=self.uid
        )
        self.assertFalse(ok)
        self.assertIn("deck", err)
        os.chmod(self.deck, 0o700)

        os.chmod(os.path.dirname(lab_script), 0o770)
        ok, _ = deck_supervisor.check_wifi_motion_lab_target(
            lab_script, expected_uid=self.uid
        )
        self.assertFalse(ok)
        os.chmod(os.path.dirname(lab_script), 0o700)

        sym_lab = os.path.join(self.deck, "sym_lab")
        os.symlink(os.path.dirname(lab_script), sym_lab)
        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            os.path.join(sym_lab, "wifi_motion_lab.py"), expected_uid=self.uid
        )
        self.assertFalse(ok)
        self.assertIn("symlink", err)


class TestDeckSupervisorCycleAndRegressions(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.uid = os.getuid()
        self.deck = os.path.join(self.tmpdir.name, "deck")
        self.log_dir = os.path.join(self.deck, "logs")
        self.log_path = os.path.join(self.log_dir, "deck.log")
        self.kmsg_path = os.path.join(self.tmpdir.name, "kmsg")
        self.proc_root = os.path.join(self.tmpdir.name, "proc")
        os.makedirs(self.log_dir, mode=0o700)
        os.chmod(self.deck, 0o700)
        os.chmod(self.log_dir, 0o700)
        os.makedirs(self.proc_root, mode=0o700)

        self.core_paths = [
            os.path.join(self.deck, rel) for rel in deck_supervisor.CORE_DAEMON_REL
        ]
        for path in self.core_paths:
            _make_script(path, 0o700, content="#!/usr/bin/env python3\n")

    def _populate_all_core_and_kiosk_running(self):
        procs = {}
        for idx, path in enumerate(self.core_paths, start=100):
            procs[str(idx)] = ["/usr/bin/python3", "-u", path]
        procs["500"] = [deck_supervisor.KIOSK_PKG]
        _make_fake_proc(self.proc_root, procs)

    def test_steady_state_single_proc_scan_zero_subprocesses_and_deduped_ble_refusal(self):
        self._populate_all_core_and_kiosk_running()
        refusal_state = {}
        real_listdir = os.listdir
        proc_scans = []

        def counting_listdir(path="."):
            if path == self.proc_root:
                proc_scans.append(path)
            return real_listdir(path)

        with mock.patch("os.listdir", side_effect=counting_listdir), \
             mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "run") as m_run, \
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call:
            for _ in range(10):
                deck_supervisor.run_cycle(
                    deck_dir=self.deck,
                    log_path=self.log_path,
                    kmsg_path=self.kmsg_path,
                    proc_root=self.proc_root,
                    expected_uid=self.uid,
                    legacy_ble=os.path.join(self.tmpdir.name, "no_legacy_ble.sh"),
                    refusal_state=refusal_state,
                    run_periodic=False,
                    kiosk_wait=0,
                    enable_wifi_motion_lab=False,
                )

        self.assertEqual(len(proc_scans), 10, "expected exactly 1 /proc scan per cycle")
        self.assertEqual(m_popen.call_count, 0, "expected 0 Popen forks in steady state")
        self.assertEqual(m_run.call_count, 0, "expected 0 subprocess.run forks in steady state")
        self.assertEqual(m_call.call_count, 0, "expected 0 subprocess.call forks in steady state")

        with open(self.log_path, "r", encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        refused_ble = [ln for ln in lines if "REFUSED" in ln and "ble_poll.sh" in ln]
        self.assertEqual(
            len(refused_ble),
            1,
            "absent ble_poll.sh must log refusal at most once per state change, got: %r" % lines,
        )

        # Transition state: legacy /data/local/ble_poll.sh appears -> logs once more
        legacy_ble = os.path.join(self.tmpdir.name, "legacy_ble.sh")
        _make_script(legacy_ble, 0o700)
        with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "run") as m_run, \
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call:
            for _ in range(5):
                deck_supervisor.run_cycle(
                    deck_dir=self.deck,
                    log_path=self.log_path,
                    kmsg_path=self.kmsg_path,
                    proc_root=self.proc_root,
                    expected_uid=self.uid,
                    legacy_ble=legacy_ble,
                    refusal_state=refusal_state,
                    run_periodic=False,
                    kiosk_wait=0,
                    enable_wifi_motion_lab=False,
                )
        self.assertEqual(m_popen.call_count, 0)
        self.assertEqual(m_run.call_count, 0)
        self.assertEqual(m_call.call_count, 0)
        with open(self.log_path, "r", encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        legacy_lines = [ln for ln in lines if "migrate to" in ln]
        self.assertEqual(len(legacy_lines), 1)

    def test_sh_c_wrapper_does_not_mask_dead_python_daemon(self):
        server_path = os.path.join(self.deck, "deck_server.py")
        procs = {
            "201": ["/bin/sh", "-c", "/usr/bin/python3 -u %s" % server_path],
            "202": ["sh", "-c", "/usr/bin/python3 -u %s" % server_path],
        }
        _make_fake_proc(self.proc_root, procs)
        snap = deck_supervisor.snapshot_proc(self.proc_root)
        self.assertFalse(deck_supervisor.is_python_daemon_alive(server_path, snap))

        procs["203"] = ["/usr/bin/python3", "-u", server_path]
        _make_fake_proc(self.proc_root, procs)
        snap2 = deck_supervisor.snapshot_proc(self.proc_root)
        self.assertTrue(deck_supervisor.is_python_daemon_alive(server_path, snap2))

    def test_relaunches_all_core_daemons_optional_ble_lab_and_kiosk(self):
        ble_script = os.path.join(self.deck, "ble_poll.sh")
        _make_script(ble_script, 0o700)
        lab_script = os.path.join(self.deck, "lab", "wifi_motion_lab.py")
        _make_script(lab_script, 0o700)
        lab_flag = os.path.join(self.deck, "lab", ".enable_wifi_motion_lab")
        _make_script(lab_flag, 0o700, content="1\n")

        spawned = []
        next_pid = [1000]

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            next_pid[0] += 1
            m = mock.MagicMock()
            m.pid = next_pid[0]
            return m

        am_calls = []

        def fake_run(cmd, **kwargs):
            self.assertEqual(kwargs.get("timeout"), 5)
            am_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(deck_supervisor.subprocess, "run", side_effect=fake_run):
            deck_supervisor.run_cycle(
                deck_dir=self.deck,
                log_path=self.log_path,
                kmsg_path=self.kmsg_path,
                proc_root=self.proc_root,
                expected_uid=self.uid,
                legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
                refusal_state={},
                run_periodic=False,
                kiosk_wait=0,
                enable_wifi_motion_lab=False,
            )

        expected_cmds = [
            ["/usr/bin/python3", "-u", path] for path in self.core_paths
        ] + [
            ["/usr/bin/python3", "-u", lab_script, "--transitions-only"],
            ["/system/bin/sh", ble_script],
        ]
        self.assertEqual(spawned, expected_cmds)
        self.assertEqual(
            am_calls,
            [["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"]],
        )

    def test_wifi_motion_lab_log_samples_env_override(self):
        lab_script = os.path.join(self.deck, "lab", "wifi_motion_lab.py")
        _make_script(lab_script, 0o700)
        self._populate_all_core_and_kiosk_running()

        spawned = []

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            m = mock.MagicMock()
            m.pid = 4321
            return m

        with mock.patch.dict(os.environ, {"DECK_WIFI_MOTION_LAB_LOG_SAMPLES": "1"}), \
             mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(deck_supervisor.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
            deck_supervisor.run_cycle(
                deck_dir=self.deck,
                log_path=self.log_path,
                kmsg_path=self.kmsg_path,
                proc_root=self.proc_root,
                expected_uid=self.uid,
                legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
                refusal_state={},
                run_periodic=False,
                kiosk_wait=0,
                enable_wifi_motion_lab=True,
            )

        self.assertEqual(spawned, [["/usr/bin/python3", "-u", lab_script]])

    def test_refuses_untrusted_core_daemon_and_untrusted_lab_flag(self):
        # Make talk_ptt.py world-writable -> must be refused, not spawned
        talk_path = os.path.join(self.deck, "talk_ptt.py")
        os.chmod(talk_path, 0o777)

        # Make lab flag world-writable -> lab must NOT be opted in
        lab_script = os.path.join(self.deck, "lab", "wifi_motion_lab.py")
        _make_script(lab_script, 0o700)
        lab_flag = os.path.join(self.deck, "lab", ".enable_wifi_motion_lab")
        _make_script(lab_flag, 0o777, content="1\n")

        self._populate_all_core_and_kiosk_running()
        # Remove talk_ptt from running /proc so supervisor attempts to relaunch it
        for pid in list(os.listdir(self.proc_root)):
            cmdfile = os.path.join(self.proc_root, pid, "cmdline")
            with open(cmdfile, "rb") as fh:
                if b"talk_ptt.py" in fh.read():
                    os.unlink(cmdfile)
                    os.rmdir(os.path.join(self.proc_root, pid))

        with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "run") as m_run:
            deck_supervisor.run_cycle(
                deck_dir=self.deck,
                log_path=self.log_path,
                kmsg_path=self.kmsg_path,
                proc_root=self.proc_root,
                expected_uid=self.uid,
                legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
                refusal_state={},
                run_periodic=False,
                kiosk_wait=0,
                enable_wifi_motion_lab=False,
            )

        self.assertEqual(m_popen.call_count, 0)
        self.assertEqual(m_run.call_count, 0)
        with open(self.log_path, "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("REFUSED %s" % talk_path, content)
        self.assertNotIn("wifi_motion_lab.py", content)

    def test_boot_hooks_prevent_dual_supervisor_launch(self):
        with open(os.path.join(REPO_ROOT, "boot", "99-deck.sh"), "r", encoding="utf-8") as fh:
            boot_99 = fh.read()
        with open(os.path.join(REPO_ROOT, "boot", "stage2-service.sh"), "r", encoding="utf-8") as fh:
            stage2 = fh.read()

        # Single entry point: the boot hook launches deck_watchdog.sh, which
        # launches deck_supervisor.py. The hook must never launch the
        # supervisor directly (that was the dual-launch bug).
        self.assertIn("setsid /bin/sh /root/deck/deck_watchdog.sh", boot_99)
        self.assertNotIn("setsid /usr/bin/python3", boot_99)
        self.assertNotIn("setsid python3", boot_99)
        self.assertNotIn('_s2_launch_py "deck_supervisor"', stage2)


class TestDeckSupervisorBatteryLoadShedding(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.uid = os.getuid()
        self.deck = os.path.join(self.tmpdir.name, "deck")
        self.log_dir = os.path.join(self.deck, "logs")
        self.log_path = os.path.join(self.log_dir, "deck.log")
        self.kmsg_path = os.path.join(self.tmpdir.name, "kmsg")
        self.proc_root = os.path.join(self.tmpdir.name, "proc")
        self.cap_path = os.path.join(self.tmpdir.name, "battery_capacity")
        os.makedirs(self.log_dir, mode=0o700)
        os.chmod(self.deck, 0o700)
        os.chmod(self.log_dir, 0o700)
        os.makedirs(self.proc_root, mode=0o700)

        self.core_paths = [
            os.path.join(self.deck, rel) for rel in deck_supervisor.CORE_DAEMON_REL
        ]
        for path in self.core_paths:
            _make_script(path, 0o700, content="#!/usr/bin/env python3\n")

    def _set_capacity(self, value):
        with open(self.cap_path, "w", encoding="utf-8") as fh:
            fh.write(str(value))

    def _populate_procs(self, exclude_rels=(), include_kiosk=True):
        # Clear existing fake /proc entries first
        for entry in list(os.listdir(self.proc_root)):
            pdir = os.path.join(self.proc_root, entry)
            for fn in os.listdir(pdir):
                os.unlink(os.path.join(pdir, fn))
            os.rmdir(pdir)
        procs = {}
        pid_by_rel = {}
        for idx, rel in enumerate(deck_supervisor.CORE_DAEMON_REL, start=100):
            if rel in exclude_rels:
                continue
            path = os.path.join(self.deck, rel)
            procs[str(idx)] = ["/usr/bin/python3", "-u", path]
            pid_by_rel[rel] = idx
        if include_kiosk:
            procs["500"] = [deck_supervisor.KIOSK_PKG]
        _make_fake_proc(self.proc_root, procs)
        return pid_by_rel

    def _run_once(
        self,
        refusal_state,
        shed_state,
        cap_path=None,
        log_path=None,
        enable_wifi_motion_lab=False,
    ):
        deck_supervisor.run_cycle(
            deck_dir=self.deck,
            log_path=self.log_path if log_path is None else log_path,
            kmsg_path=self.kmsg_path,
            proc_root=self.proc_root,
            expected_uid=self.uid,
            legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
            refusal_state=refusal_state,
            run_periodic=False,
            kiosk_wait=0,
            enable_wifi_motion_lab=enable_wifi_motion_lab,
            battery_capacity_path=self.cap_path if cap_path is None else cap_path,
            shed_state=shed_state,
        )

    def test_boot_hook_removes_power_governor_and_sentinel_core(self):
        boot_99_path = os.path.join(REPO_ROOT, "boot", "99-deck.sh")
        with open(boot_99_path, "r", encoding="utf-8") as fh:
            boot_99 = fh.read()
        self.assertNotIn("/data/adb/sentinel-core/power-governor.sh", boot_99)
        self.assertNotIn("/data/adb/sentinel-core/power-governor.log", boot_99)
        self.assertNotIn("power-governor.sh", boot_99)
        self.assertNotIn("sentinel-core", boot_99)
        self.assertFalse(
            os.path.exists(os.path.join(REPO_ROOT, "boot", "power-governor.sh")),
            "boot/power-governor.sh should be retired",
        )

    def test_read_battery_capacity_valid_and_invalid(self):
        self._set_capacity("73\n")
        cap, err = deck_supervisor.read_battery_capacity(self.cap_path)
        self.assertEqual(cap, 73)
        self.assertEqual(err, "")

        self._set_capacity("  0 \n")
        cap, err = deck_supervisor.read_battery_capacity(self.cap_path)
        self.assertEqual(cap, 0)
        self.assertEqual(err, "")

        for bad in ("", "   \n", "abc", "-5", "105"):
            self._set_capacity(bad)
            cap, err = deck_supervisor.read_battery_capacity(self.cap_path)
            self.assertIsNone(cap, "expected None for %r" % bad)
            self.assertTrue(err)

        missing = os.path.join(self.tmpdir.name, "does_not_exist")
        cap, err = deck_supervisor.read_battery_capacity(missing)
        self.assertIsNone(cap)
        self.assertIn("failed to read", err)

    def test_drop_to_14_stops_kiosk_and_suppresses_relaunch(self):
        self._populate_procs(include_kiosk=True)
        self._set_capacity("14\n")
        refusal_state = {}
        shed_state = {}
        calls = []

        def fake_run(cmd, **kwargs):
            self.assertEqual(kwargs.get("timeout"), 5)
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "run", side_effect=fake_run):
            self._run_once(refusal_state, shed_state)

        self.assertTrue(shed_state["shed_ui"])
        self.assertFalse(shed_state["shed_daemons"])
        self.assertEqual(
            calls,
            [
                ["/system/bin/input", "keyevent", "223"],
                ["/system/bin/am", "force-stop", "com.local.deckkiosk"],
            ],
        )
        self.assertEqual(m_popen.call_count, 0)

        # Kiosk is now stopped in /proc; subsequent cycles at 14% must NOT relaunch kiosk
        # and must NOT re-issue keyevent/force-stop.
        self._populate_procs(include_kiosk=False)
        calls.clear()
        with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "run", side_effect=fake_run):
            for _ in range(3):
                self._run_once(refusal_state, shed_state)

        self.assertEqual(calls, [])
        self.assertEqual(m_popen.call_count, 0)
        with open(self.log_path, "r", encoding="utf-8") as fh:
            log_text = fh.read()
        self.assertIn("battery cap=14% shed_ui", log_text)

    def test_drop_to_7_sigterms_shed_daemons_and_keeps_core_running(self):
        pid_by_rel = self._populate_procs(include_kiosk=True)
        self._set_capacity("7\n")
        refusal_state = {}
        shed_state = {}
        killed = []
        calls = []

        def fake_kill(pid, sig):
            killed.append((pid, sig))

        def fake_run(cmd, **kwargs):
            self.assertEqual(kwargs.get("timeout"), 5)
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch.object(deck_supervisor.os, "kill", side_effect=fake_kill), \
             mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "run", side_effect=fake_run):
            self._run_once(refusal_state, shed_state)

        self.assertTrue(shed_state["shed_ui"])
        self.assertTrue(shed_state["shed_daemons"])
        core_shed_rels = [
            rel for rel in deck_supervisor.SHED_DAEMON_REL
            if rel in deck_supervisor.CORE_DAEMON_REL
        ]
        expected_killed = [
            (pid_by_rel[rel], signal.SIGTERM) for rel in core_shed_rels
        ]
        self.assertEqual(killed, expected_killed)
        # Never invokes deck_cycle.py
        for cmd in calls:
            self.assertNotIn("deck_cycle.py", " ".join(cmd))
        self.assertEqual(m_popen.call_count, 0)

        # Subsequent cycle: shed daemons and kiosk are gone, plus deck_server.py died.
        # Supervisor must relaunch deck_server.py but keep shed daemons & kiosk stopped.
        self._populate_procs(
            exclude_rels=tuple(deck_supervisor.SHED_DAEMON_REL) + ("deck_server.py",),
            include_kiosk=False,
        )
        spawned = []

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            m = mock.MagicMock()
            m.pid = 9001
            return m

        calls.clear()
        killed.clear()
        with mock.patch.object(deck_supervisor.os, "kill", side_effect=fake_kill), \
             mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(deck_supervisor.subprocess, "run", side_effect=fake_run):
            self._run_once(refusal_state, shed_state)

        self.assertEqual(
            spawned,
            [["/usr/bin/python3", "-u", os.path.join(self.deck, "deck_server.py")]],
        )
        self.assertEqual(calls, [])
        self.assertEqual(killed, [])

    def test_hysteresis_holds_at_21_and_restores_at_22(self):
        # Start already shed with kiosk and 4 shed daemons stopped
        self._populate_procs(exclude_rels=deck_supervisor.SHED_DAEMON_REL, include_kiosk=False)
        refusal_state = {}
        shed_state = {"shed_ui": True, "shed_daemons": True, "sigterm_pids": {103, 106}}

        # Capacity rises to 21%: must maintain shed state (no relaunches)
        self._set_capacity("21\n")
        with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "run") as m_run:
            self._run_once(refusal_state, shed_state)

        self.assertTrue(shed_state["shed_ui"])
        self.assertTrue(shed_state["shed_daemons"])
        self.assertEqual(m_popen.call_count, 0)
        self.assertEqual(m_run.call_count, 0)

        # Capacity reaches 22%: clears shed state + tracked PIDs and restores kiosk + 4 shed daemons
        self._set_capacity("22\n")
        spawned = []
        calls = []

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            m = mock.MagicMock()
            m.pid = 8000 + len(spawned)
            return m

        def fake_run(cmd, **kwargs):
            self.assertEqual(kwargs.get("timeout"), 5)
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(deck_supervisor.subprocess, "run", side_effect=fake_run):
            self._run_once(refusal_state, shed_state)

        self.assertFalse(shed_state["shed_ui"])
        self.assertFalse(shed_state["shed_daemons"])
        self.assertEqual(shed_state["sigterm_pids"], set())
        core_shed_rels = [
            rel for rel in deck_supervisor.SHED_DAEMON_REL
            if rel in deck_supervisor.CORE_DAEMON_REL
        ]
        expected_spawned = [
            ["/usr/bin/python3", "-u", os.path.join(self.deck, rel)]
            for rel in core_shed_rels
        ]
        self.assertEqual(spawned, expected_spawned)
        self.assertEqual(
            calls,
            [["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"]],
        )
        with open(self.log_path, "r", encoding="utf-8") as fh:
            self.assertIn("battery cap=22% restore", fh.read())

    def test_reboot_clears_transient_shed_state_and_matches_live_capacity(self):
        # Simulate post-reboot supervisor startup (fresh in-memory shed_state) with
        # battery at 18% (above 15% shed threshold, below 22% restore threshold).
        # Because no stale flag persists on disk, all daemons and kiosk must launch normally.
        self._populate_procs(exclude_rels=deck_supervisor.SHED_DAEMON_REL, include_kiosk=False)
        self._set_capacity("18\n")
        fresh_shed_state = {}
        spawned = []
        calls = []

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            m = mock.MagicMock()
            m.pid = 7000 + len(spawned)
            return m

        def fake_run(cmd, **kwargs):
            self.assertEqual(kwargs.get("timeout"), 5)
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(deck_supervisor.subprocess, "run", side_effect=fake_run):
            self._run_once({}, fresh_shed_state)

        self.assertFalse(fresh_shed_state["shed_ui"])
        self.assertFalse(fresh_shed_state["shed_daemons"])
        core_shed_rels = [
            rel for rel in deck_supervisor.SHED_DAEMON_REL
            if rel in deck_supervisor.CORE_DAEMON_REL
        ]
        self.assertEqual(len(spawned), len(core_shed_rels))
        self.assertEqual(
            calls,
            [["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"]],
        )

    def test_missing_or_malformed_capacity_logs_once_and_does_not_shed(self):
        self._populate_procs(include_kiosk=True)
        missing_cap = os.path.join(self.tmpdir.name, "missing_capacity")
        refusal_state = {}
        shed_state = {}

        with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "run") as m_run, \
             mock.patch.object(deck_supervisor.os, "kill") as m_kill:
            for _ in range(4):
                self._run_once(refusal_state, shed_state, cap_path=missing_cap)

        self.assertFalse(shed_state["shed_ui"])
        self.assertFalse(shed_state["shed_daemons"])
        self.assertEqual(m_popen.call_count, 0)
        self.assertEqual(m_run.call_count, 0)
        self.assertEqual(m_kill.call_count, 0)

        with open(self.log_path, "r", encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        bat_refusals = [ln for ln in lines if "REFUSED" in ln and missing_cap in ln]
        self.assertEqual(len(bat_refusals), 1, "missing capacity must log refusal once")

        # Malformed capacity also logs once and does not shed
        self._set_capacity("not-a-number\n")
        with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "run") as m_run, \
             mock.patch.object(deck_supervisor.os, "kill") as m_kill:
            for _ in range(4):
                self._run_once(refusal_state, shed_state, cap_path=self.cap_path)

        self.assertFalse(shed_state["shed_ui"])
        self.assertFalse(shed_state["shed_daemons"])
        self.assertEqual(m_popen.call_count, 0)
        self.assertEqual(m_run.call_count, 0)
        self.assertEqual(m_kill.call_count, 0)

        with open(self.log_path, "r", encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        bad_refusals = [ln for ln in lines if "REFUSED" in ln and "non-numeric" in ln]
        self.assertEqual(len(bad_refusals), 1, "malformed capacity must log refusal once")

    def test_shed_events_respect_log_rotation_and_kmsg_fallback(self):
        # 1. Rotation: pre-fill deck.log above LOG_MAX_BYTES, trigger shed event -> rotates
        with open(self.log_path, "w", encoding="utf-8") as fh:
            fh.write("X" * 200 + "\n")
        os.chmod(self.log_path, 0o600)

        self._populate_procs(include_kiosk=True)
        self._set_capacity("14\n")
        ok_proc = subprocess.CompletedProcess([], 0)
        with mock.patch.object(deck_supervisor, "LOG_MAX_BYTES", 64), \
             mock.patch.object(deck_supervisor, "LOG_MAX_BACKUPS", 2), \
             mock.patch.object(deck_supervisor.subprocess, "run", return_value=ok_proc):
            self._run_once({}, {})

        self.assertTrue(os.path.isfile(self.log_path + ".1"))
        self.assertFalse(os.path.exists(self.log_path + ".3"))
        combined = ""
        for p in (self.log_path, self.log_path + ".1", self.log_path + ".2"):
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8") as fh:
                    combined += fh.read()
        self.assertIn("battery cap=14% shed_ui", combined)

        # 2. kmsg fallback when deck.log is a symlink
        real_target = os.path.join(self.tmpdir.name, "decoy.log")
        with open(real_target, "w", encoding="utf-8") as fh:
            fh.write("")
        sym_log = os.path.join(self.log_dir, "sym_deck.log")
        os.symlink(real_target, sym_log)

        self._set_capacity("14\n")
        with mock.patch.object(deck_supervisor.subprocess, "run", return_value=ok_proc):
            self._run_once({}, {}, log_path=sym_log)

        with open(self.kmsg_path, "r", encoding="utf-8") as fh:
            kmsg_text = fh.read()
        self.assertIn("[ghost-deck] [SUP] battery cap=14% shed_ui", kmsg_text)

    def test_android_command_timeouts_oserror_and_nonzero_exit_logged_without_stalling(self):
        # Drop to 14% with deck_server.py dead; input times out, am force-stop returns rc=1.
        # Supervisor must log both failures, still relaunch deck_server.py, and not crash.
        self._populate_procs(exclude_rels=("deck_server.py",), include_kiosk=True)
        self._set_capacity("14\n")
        refusal_state = {}
        shed_state = {}
        seen = []

        def fake_run(cmd, **kwargs):
            seen.append((cmd, kwargs.get("timeout")))
            if cmd[0] == deck_supervisor.INPUT_BIN:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout"))
            return subprocess.CompletedProcess(cmd, 1)

        spawned = []

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            m = mock.MagicMock()
            m.pid = 9101
            return m

        with mock.patch.object(deck_supervisor.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen):
            self._run_once(refusal_state, shed_state)

        self.assertEqual(
            seen,
            [
                (["/system/bin/input", "keyevent", "223"], 5),
                (["/system/bin/am", "force-stop", "com.local.deckkiosk"], 5),
            ],
        )
        self.assertEqual(
            spawned,
            [["/usr/bin/python3", "-u", os.path.join(self.deck, "deck_server.py")]],
        )
        with open(self.log_path, "r", encoding="utf-8") as fh:
            log_text = fh.read()
        self.assertIn("timed out after 5s", log_text)
        self.assertIn("non-zero exit rc=1", log_text)

        # Also verify am start handles TimeoutExpired, OSError, and non-zero returncode
        self._populate_procs(include_kiosk=False)
        self._set_capacity("50\n")
        for exc_or_res, expected_fragment in (
            (subprocess.TimeoutExpired(cmd=["am"], timeout=5), "timed out after 5s"),
            (FileNotFoundError("no am"), "no am"),
            (subprocess.CompletedProcess(["am"], 2), "non-zero exit rc=2"),
        ):
            rstate = {}
            sstate = {}

            def fake_am_start(cmd, **kwargs):
                self.assertEqual(kwargs.get("timeout"), 5)
                if isinstance(exc_or_res, Exception):
                    raise exc_or_res
                return exc_or_res

            with mock.patch.object(deck_supervisor.subprocess, "run", side_effect=fake_am_start):
                self._run_once(rstate, sstate)

            self.assertIn("kiosk", rstate)
            self.assertIn(expected_fragment, rstate["kiosk"])

    def test_surviving_or_restarted_kiosk_reenforced_without_resending_sleep(self):
        self._populate_procs(include_kiosk=True)
        self._set_capacity("14\n")
        refusal_state = {}
        shed_state = {}
        calls = []

        def fake_run(cmd, **kwargs):
            self.assertEqual(kwargs.get("timeout"), 5)
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        # Cycle 1: enters shed_ui -> KEYCODE_SLEEP (223) + force-stop
        with mock.patch.object(deck_supervisor.subprocess, "run", side_effect=fake_run):
            self._run_once(refusal_state, shed_state)
        self.assertEqual(
            calls,
            [
                ["/system/bin/input", "keyevent", "223"],
                ["/system/bin/am", "force-stop", "com.local.deckkiosk"],
            ],
        )

        # Cycle 2: kiosk still alive at 14% -> retries force-stop ONLY (no KEYCODE_SLEEP)
        calls.clear()
        with mock.patch.object(deck_supervisor.subprocess, "run", side_effect=fake_run):
            self._run_once(refusal_state, shed_state)
        self.assertEqual(
            calls,
            [["/system/bin/am", "force-stop", "com.local.deckkiosk"]],
        )

        # Cycle 3: kiosk exits -> zero commands
        self._populate_procs(include_kiosk=False)
        calls.clear()
        with mock.patch.object(deck_supervisor.subprocess, "run", side_effect=fake_run):
            self._run_once(refusal_state, shed_state)
        self.assertEqual(calls, [])

        # Cycle 4: external script restarts kiosk while in hysteresis band (18%) -> force-stop ONLY
        self._populate_procs(include_kiosk=True)
        self._set_capacity("18\n")
        calls.clear()
        with mock.patch.object(deck_supervisor.subprocess, "run", side_effect=fake_run):
            self._run_once(refusal_state, shed_state)
        self.assertEqual(
            calls,
            [["/system/bin/am", "force-stop", "com.local.deckkiosk"]],
        )

    def test_surviving_and_externally_started_shed_daemons_escalate_to_sigkill(self):
        pid_by_rel = self._populate_procs(include_kiosk=False)
        self._set_capacity("7\n")
        refusal_state = {}
        shed_state = {}
        killed = []

        def fake_kill(pid, sig):
            killed.append((pid, sig))

        ok_proc = subprocess.CompletedProcess([], 0)
        core_shed_rels = [
            rel for rel in deck_supervisor.SHED_DAEMON_REL
            if rel in deck_supervisor.CORE_DAEMON_REL
        ]

        # Cycle 1: entering shed_daemons sends SIGTERM to all running SHED_DAEMON_REL PIDs
        with mock.patch.object(deck_supervisor.os, "kill", side_effect=fake_kill), \
             mock.patch.object(deck_supervisor.subprocess, "run", return_value=ok_proc):
            self._run_once(refusal_state, shed_state)

        expected_sigterm = [
            (pid_by_rel[rel], signal.SIGTERM) for rel in core_shed_rels
        ]
        self.assertEqual(killed, expected_sigterm)
        self.assertEqual(
            shed_state["sigterm_pids"],
            {pid_by_rel[rel] for rel in core_shed_rels},
        )

        # Cycle 2: lte_decode.py survives with same PID, other 3 exited, and an external script
        # started a new talk_ptt.py with PID 777.
        surviving_lte_pid = pid_by_rel["lte_decode.py"]
        self._populate_procs(exclude_rels=deck_supervisor.SHED_DAEMON_REL, include_kiosk=False)
        _make_fake_proc(
            self.proc_root,
            {
                str(surviving_lte_pid): ["/usr/bin/python3", "-u", os.path.join(self.deck, "lte_decode.py")],
                "777": ["/usr/bin/python3", "-u", os.path.join(self.deck, "talk_ptt.py")],
            },
        )
        killed.clear()
        with mock.patch.object(deck_supervisor.os, "kill", side_effect=fake_kill), \
             mock.patch.object(deck_supervisor.subprocess, "run", return_value=ok_proc):
            self._run_once(refusal_state, shed_state)

        self.assertEqual(
            killed,
            [
                (surviving_lte_pid, signal.SIGKILL),
                (777, signal.SIGTERM),
            ],
        )
        self.assertEqual(shed_state["sigterm_pids"], {surviving_lte_pid, 777})

        # Cycle 3: surviving lte_decode.py exited after SIGKILL, external talk_ptt.py (777) survived
        # into hysteresis band (16%) -> escalates 777 to SIGKILL; core daemons untouched.
        self._set_capacity("16\n")
        self._populate_procs(exclude_rels=deck_supervisor.SHED_DAEMON_REL, include_kiosk=False)
        _make_fake_proc(
            self.proc_root,
            {
                "777": ["/usr/bin/python3", "-u", os.path.join(self.deck, "talk_ptt.py")],
            },
        )
        killed.clear()
        with mock.patch.object(deck_supervisor.os, "kill", side_effect=fake_kill), \
             mock.patch.object(deck_supervisor.subprocess, "run", return_value=ok_proc):
            self._run_once(refusal_state, shed_state)

        self.assertEqual(killed, [(777, signal.SIGKILL)])
        self.assertEqual(shed_state["sigterm_pids"], {777})

        # Cycle 4: battery reaches 22% -> clears shed flags and sigterm_pids
        self._set_capacity("22\n")
        self._populate_procs(exclude_rels=deck_supervisor.SHED_DAEMON_REL, include_kiosk=False)
        killed.clear()
        with mock.patch.object(deck_supervisor.os, "kill", side_effect=fake_kill), \
             mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "run", return_value=ok_proc):
            self._run_once(refusal_state, shed_state)

        self.assertEqual(killed, [])
        self.assertFalse(shed_state["shed_ui"])
        self.assertFalse(shed_state["shed_daemons"])
        self.assertEqual(shed_state["sigterm_pids"], set())
        self.assertEqual(m_popen.call_count, len(core_shed_rels))

    def test_supervisor_restart_below_15_sends_idempotent_keycode_sleep(self):
        # Fresh in-memory shed_state (simulating supervisor restart) while battery is 12%
        # and screen is already asleep / kiosk stopped: sends idempotent KEYCODE_SLEEP (223),
        # never power-toggle 26.
        self._populate_procs(include_kiosk=False)
        self._set_capacity("12\n")
        fresh_shed_state = {}
        calls = []

        def fake_run(cmd, **kwargs):
            self.assertEqual(kwargs.get("timeout"), 5)
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "run", side_effect=fake_run):
            self._run_once({}, fresh_shed_state)

        self.assertTrue(fresh_shed_state["shed_ui"])
        self.assertEqual(
            calls,
            [
                ["/system/bin/input", "keyevent", "223"],
                ["/system/bin/am", "force-stop", "com.local.deckkiosk"],
            ],
        )
        for cmd in calls:
            self.assertNotIn("26", cmd)
        self.assertEqual(m_popen.call_count, 0)

    def test_drop_to_7_sheds_wifi_motion_lab_and_restores_at_22(self):
        self.assertIn("lab/wifi_motion_lab.py", deck_supervisor.SHED_DAEMON_REL)
        lab_script = os.path.join(self.deck, "lab", "wifi_motion_lab.py")
        _make_script(lab_script, 0o700, content="#!/usr/bin/env python3\n")

        # Populate all core daemons + running wifi_motion_lab.py (launched with --transitions-only)
        pid_by_rel = self._populate_procs(include_kiosk=True)
        lab_pid = 250
        _make_fake_proc(
            self.proc_root,
            {str(lab_pid): ["/usr/bin/python3", "-u", lab_script, "--transitions-only"]},
        )

        self._set_capacity("7\n")
        refusal_state = {}
        shed_state = {}
        killed = []

        def fake_kill(pid, sig):
            killed.append((pid, sig))

        ok_proc = subprocess.CompletedProcess([], 0)

        with mock.patch.object(deck_supervisor.os, "kill", side_effect=fake_kill), \
             mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "run", return_value=ok_proc):
            self._run_once(refusal_state, shed_state, enable_wifi_motion_lab=True)

        self.assertTrue(shed_state["shed_daemons"])
        self.assertIn((lab_pid, signal.SIGTERM), killed)
        self.assertEqual(m_popen.call_count, 0)

        # After shed daemons (including wifi_motion_lab.py) exit, supervisor must NOT
        # relaunch wifi_motion_lab.py at 7% or 21% even though opted in.
        self._populate_procs(exclude_rels=deck_supervisor.SHED_DAEMON_REL, include_kiosk=False)
        for cap_val in ("7\n", "21\n"):
            self._set_capacity(cap_val)
            with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
                 mock.patch.object(deck_supervisor.subprocess, "run") as m_run:
                self._run_once(refusal_state, shed_state, enable_wifi_motion_lab=True)
            self.assertEqual(m_popen.call_count, 0)
            self.assertEqual(m_run.call_count, 0)

        # At 22%, supervisor restores core shed daemons and relaunches wifi_motion_lab.py
        # with --transitions-only.
        self._set_capacity("22\n")
        spawned = []

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            m = mock.MagicMock()
            m.pid = 8100 + len(spawned)
            return m

        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(deck_supervisor.subprocess, "run", return_value=ok_proc):
            self._run_once(refusal_state, shed_state, enable_wifi_motion_lab=True)

        self.assertFalse(shed_state["shed_daemons"])
        self.assertIn(["/usr/bin/python3", "-u", lab_script, "--transitions-only"], spawned)

if __name__ == "__main__":
    unittest.main()
