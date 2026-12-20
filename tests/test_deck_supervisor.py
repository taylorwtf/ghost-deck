import os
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

        def fake_call(cmd, **kwargs):
            am_calls.append(cmd)
            return 0

        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call):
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
            ["/usr/bin/python3", "-u", lab_script],
            ["/system/bin/sh", ble_script],
        ]
        self.assertEqual(spawned, expected_cmds)
        self.assertEqual(
            am_calls,
            [["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"]],
        )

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
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call:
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
        self.assertEqual(m_call.call_count, 0)
        with open(self.log_path, "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("REFUSED %s" % talk_path, content)
        self.assertNotIn("wifi_motion_lab.py", content)

    def test_boot_hooks_prevent_dual_supervisor_launch(self):
        with open(os.path.join(REPO_ROOT, "boot", "99-deck.sh"), "r", encoding="utf-8") as fh:
            boot_99 = fh.read()
        with open(os.path.join(REPO_ROOT, "boot", "stage2-service.sh"), "r", encoding="utf-8") as fh:
            stage2 = fh.read()

        self.assertIn("/root/deck/deck_supervisor.py", boot_99)
        self.assertNotIn("deck_watchdog.sh", boot_99)
        self.assertNotIn('_s2_launch_py "deck_supervisor"', stage2)


class TestDeckSupervisorShedFlags(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.uid = os.getuid()
        self.deck = os.path.join(self.tmpdir.name, "deck")
        self.run_dir = os.path.join(self.deck, "run")
        self.log_dir = os.path.join(self.deck, "logs")
        self.log_path = os.path.join(self.log_dir, "deck.log")
        self.kmsg_path = os.path.join(self.tmpdir.name, "kmsg")
        self.proc_root = os.path.join(self.tmpdir.name, "proc")
        os.makedirs(self.log_dir, mode=0o700)
        os.makedirs(self.run_dir, mode=0o700)
        os.makedirs(self.proc_root, mode=0o700)
        os.chmod(self.deck, 0o700)
        os.chmod(self.run_dir, 0o700)
        os.chmod(self.log_dir, 0o700)

        self.core_paths = [
            os.path.join(self.deck, rel) for rel in deck_supervisor.CORE_DAEMON_REL
        ]
        for path in self.core_paths:
            _make_script(path, 0o700, content="#!/usr/bin/env python3\n")

    def _write_flag(self, name, mode=0o600):
        path = os.path.join(self.run_dir, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("")
        os.chmod(path, mode)
        return path

    def _run_cycle_capture(self, refusal_state=None):
        spawned = []
        am_calls = []
        next_pid = [2000]

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            next_pid[0] += 1
            m = mock.MagicMock()
            m.pid = next_pid[0]
            return m

        def fake_call(cmd, **kwargs):
            am_calls.append(cmd)
            return 0

        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call):
            deck_supervisor.run_cycle(
                deck_dir=self.deck,
                log_path=self.log_path,
                kmsg_path=self.kmsg_path,
                proc_root=self.proc_root,
                expected_uid=self.uid,
                legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
                refusal_state={} if refusal_state is None else refusal_state,
                run_periodic=False,
                kiosk_wait=0,
                enable_wifi_motion_lab=False,
            )
        return spawned, am_calls

    def test_shed_daemons_skips_only_four_shed_targets_and_keeps_core_supervised(self):
        self._write_flag("shed_daemons", 0o600)
        spawned, am_calls = self._run_cycle_capture()

        spawned_scripts = [cmd[2] for cmd in spawned if len(cmd) >= 3]
        expected_core = [
            os.path.join(self.deck, rel)
            for rel in (
                "deck_server.py",
                "rf_collector.py",
                "lte/lte_watch.py",
                "rf_watchdog.py",
                "usb_pull.py",
            )
        ]
        self.assertEqual(spawned_scripts, expected_core)
        for shed_rel in deck_supervisor.SHED_DAEMON_REL:
            self.assertNotIn(os.path.join(self.deck, shed_rel), spawned_scripts)
        # shed_ui is not active, so kiosk should still be relaunched
        self.assertEqual(len(am_calls), 1)

    def test_shed_ui_skips_kiosk_relaunch_and_restore_relaunches_all(self):
        ui_flag = self._write_flag("shed_ui", 0o600)
        daemons_flag = self._write_flag("shed_daemons", 0o600)

        spawned, am_calls = self._run_cycle_capture()
        self.assertEqual(am_calls, [])
        self.assertEqual(len(spawned), 5)

        # Simulate battery >= 22%: remove both flags -> next cycle relaunches all 9 + kiosk
        os.unlink(ui_flag)
        os.unlink(daemons_flag)
        spawned2, am_calls2 = self._run_cycle_capture()
        spawned_scripts2 = [cmd[2] for cmd in spawned2 if len(cmd) >= 3]
        self.assertEqual(spawned_scripts2, self.core_paths)
        self.assertEqual(
            am_calls2,
            [["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"]],
        )

    def test_untrusted_symlinked_or_writable_shed_flags_fail_closed_with_warning(self):
        # 1. Symlinked shed_daemons and group-writable shed_ui must be ignored
        target = os.path.join(self.tmpdir.name, "flag_target")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("")
        os.chmod(target, 0o600)
        os.symlink(target, os.path.join(self.run_dir, "shed_daemons"))
        self._write_flag("shed_ui", 0o660)

        refusal_state = {}
        spawned, am_calls = self._run_cycle_capture(refusal_state=refusal_state)

        # Fail closed: all 9 daemons and kiosk are still relaunched
        spawned_scripts = [cmd[2] for cmd in spawned if len(cmd) >= 3]
        self.assertEqual(spawned_scripts, self.core_paths)
        self.assertEqual(len(am_calls), 1)

        with open(self.log_path, "r", encoding="utf-8") as fh:
            log_text = fh.read()
        self.assertIn("ignoring untrusted shed flag", log_text)
        self.assertIn("symlink", log_text)
        self.assertIn("group/world-writable", log_text)

    def test_untrusted_run_dir_and_wrong_uid_fail_closed(self):
        self._write_flag("shed_daemons", 0o600)
        os.chmod(self.run_dir, 0o770)
        active, warn = deck_supervisor.check_shed_flag(
            self.run_dir, "shed_daemons", expected_uid=self.uid
        )
        self.assertFalse(active)
        self.assertIn("group/world-writable", warn)
        os.chmod(self.run_dir, 0o700)

        if self.uid != 0:
            active_uid, warn_uid = deck_supervisor.check_shed_flag(
                self.run_dir, "shed_daemons", expected_uid=0
            )
            self.assertFalse(active_uid)
            self.assertIn("expected 0", warn_uid)

        # Directory as flag must fail closed
        dir_flag = os.path.join(self.run_dir, "shed_ui")
        os.makedirs(dir_flag, mode=0o700)
        active_dir, warn_dir = deck_supervisor.check_shed_flag(
            self.run_dir, "shed_ui", expected_uid=self.uid
        )
        self.assertFalse(active_dir)
        self.assertIn("not a regular file", warn_dir)


if __name__ == "__main__":
    unittest.main()
