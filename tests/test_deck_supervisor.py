import http.server
import json
import os
import signal
import stat
import sys
import tempfile
import threading
import time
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

        # Single entry point: the boot hook launches deck_watchdog.sh, which
        # launches deck_supervisor.py. The hook must never launch the
        # supervisor directly (that was the dual-launch bug).
        self.assertIn("setsid /bin/sh /root/deck/deck_watchdog.sh", boot_99)
        self.assertNotIn("setsid /usr/bin/python3", boot_99)
        self.assertNotIn("setsid python3", boot_99)
        self.assertNotIn('_s2_launch_py "deck_supervisor"', stage2)


class TestDeckSupervisorHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.uid = os.getuid()
        self.deck = os.path.join(self.tmpdir.name, "deck")
        self.log_dir = os.path.join(self.deck, "logs")
        self.log_path = os.path.join(self.log_dir, "deck.log")
        self.health_path = os.path.join(self.log_dir, "supervisor-health.json")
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

    def _populate_procs(self, exclude_names=(), include_kiosk=True):
        # Clear existing fake /proc entries
        for entry in list(os.listdir(self.proc_root)):
            pdir = os.path.join(self.proc_root, entry)
            cmdfile = os.path.join(pdir, "cmdline")
            if os.path.exists(cmdfile):
                os.unlink(cmdfile)
            if os.path.isdir(pdir):
                os.rmdir(pdir)
        procs = {}
        for idx, path in enumerate(self.core_paths, start=100):
            if os.path.basename(path) in exclude_names:
                continue
            procs[str(idx)] = ["/usr/bin/python3", "-u", path]
        if include_kiosk:
            procs["500"] = [deck_supervisor.KIOSK_PKG]
        _make_fake_proc(self.proc_root, procs)

    def test_per_target_exponential_backoff_caps_health_transitions_and_recovery(self):
        self._populate_procs(exclude_names=("rf_collector.py",))
        sup_state = deck_supervisor.SupervisorState(
            backoff_base=20.0,
            backoff_max=300.0,
            degraded_threshold=3,
            hung_threshold=6,
        )
        spawn_times = []
        next_pid = [2000]

        def fake_popen(cmd, **kwargs):
            next_pid[0] += 1
            m = mock.MagicMock()
            m.pid = next_pid[0]
            m.poll.return_value = 1
            return m

        # Step through clock every 20s from t=0 to t=1000
        # Expected launches at t = 0 (+20->20), 20 (+40->60), 60 (+80->140),
        # 140 (+160->300), 300 (+300->600), 600 (+300->900), 900 (+300->1200)
        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen) as m_popen:
            for t in range(0, 920, 20):
                prev_calls = m_popen.call_count
                deck_supervisor.run_cycle(
                    deck_dir=self.deck,
                    log_path=self.log_path,
                    kmsg_path=self.kmsg_path,
                    proc_root=self.proc_root,
                    expected_uid=self.uid,
                    legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
                    refusal_state={},
                    now=float(t),
                    run_periodic=False,
                    kiosk_wait=0,
                    enable_wifi_motion_lab=False,
                    supervisor_state=sup_state,
                    health_path=self.health_path,
                )
                if m_popen.call_count > prev_calls:
                    spawn_times.append(t)

                rf = sup_state.get_target("rf_collector.py")
                if t == 0:
                    self.assertEqual(rf.status, "RETRYING")
                    self.assertEqual(rf.failures, 1)
                    self.assertEqual(rf.next_retry_at, 20.0)
                elif t == 20:
                    self.assertEqual(rf.status, "RETRYING")
                    self.assertEqual(rf.failures, 2)
                    self.assertEqual(rf.next_retry_at, 60.0)
                elif t == 40:
                    # Backed off; no increment
                    self.assertEqual(rf.failures, 2)
                elif t == 60:
                    self.assertEqual(rf.status, "DEGRADED")
                    self.assertEqual(rf.failures, 3)
                    self.assertEqual(rf.next_retry_at, 140.0)
                elif t == 300:
                    self.assertEqual(rf.status, "DEGRADED")
                    self.assertEqual(rf.failures, 5)
                    self.assertEqual(rf.next_retry_at, 600.0)
                elif t == 600:
                    self.assertEqual(rf.status, "HUNG")
                    self.assertEqual(rf.failures, 6)
                    self.assertEqual(rf.next_retry_at, 900.0)

        self.assertEqual(spawn_times, [0, 20, 60, 140, 300, 600, 900])

        # Persisted health file reflects HUNG overall and HEALTHY for other daemons
        with open(self.health_path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        self.assertEqual(doc["status"], "HUNG")
        self.assertEqual(doc["targets"]["rf_collector.py"]["status"], "HUNG")
        self.assertEqual(doc["targets"]["rf_collector.py"]["failures"], 7)
        self.assertEqual(doc["targets"]["deck_server.py"]["status"], "HEALTHY")
        self.assertEqual(doc["targets"]["kiosk"]["status"], "HEALTHY")

        # Daemon recovers in /proc -> resets to HEALTHY and clears backoff
        self._populate_procs(exclude_names=())
        with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen:
            deck_supervisor.run_cycle(
                deck_dir=self.deck,
                log_path=self.log_path,
                kmsg_path=self.kmsg_path,
                proc_root=self.proc_root,
                expected_uid=self.uid,
                legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
                refusal_state={},
                now=920.0,
                run_periodic=False,
                kiosk_wait=0,
                enable_wifi_motion_lab=False,
                supervisor_state=sup_state,
                health_path=self.health_path,
            )
        self.assertEqual(m_popen.call_count, 0)
        rf = sup_state.get_target("rf_collector.py")
        self.assertEqual(rf.status, "HEALTHY")
        self.assertEqual(rf.failures, 0)
        self.assertEqual(rf.next_retry_at, 0.0)

        with open(self.health_path, "r", encoding="utf-8") as fh:
            doc2 = json.load(fh)
        self.assertEqual(doc2["status"], "HEALTHY")
        self.assertEqual(doc2["targets"]["rf_collector.py"]["status"], "HEALTHY")
        with open(self.log_path, "r", encoding="utf-8") as fh:
            log_text = fh.read()
        self.assertIn("health rf_collector.py HEALTHY->RETRYING", log_text)
        self.assertIn("health rf_collector.py RETRYING->DEGRADED", log_text)
        self.assertIn("health rf_collector.py DEGRADED->HUNG", log_text)
        self.assertIn("health rf_collector.py HUNG->HEALTHY", log_text)

    def test_supervisor_health_file_atomic_mode_and_trust_refusals(self):
        snap = {"status": "HEALTHY", "updated_at": 100.0, "updated_utc": "1970-01-01T00:01:40Z", "targets": {}}
        ok = deck_supervisor.write_supervisor_health(
            self.health_path, snap, expected_uid=self.uid, kmsg_path=self.kmsg_path
        )
        self.assertTrue(ok)
        self.assertEqual(stat.S_IMODE(os.lstat(self.health_path).st_mode), 0o600)
        leftover_tmps = [f for f in os.listdir(self.log_dir) if ".tmp." in f]
        self.assertEqual(leftover_tmps, [])

        # Symlink target must be refused
        sym_health = os.path.join(self.log_dir, "sym-health.json")
        os.symlink(self.health_path, sym_health)
        ok_sym = deck_supervisor.write_supervisor_health(
            sym_health, snap, expected_uid=self.uid, kmsg_path=self.kmsg_path
        )
        self.assertFalse(ok_sym)

        # World-writable parent dir must be refused
        os.chmod(self.log_dir, 0o777)
        try:
            ok_ww = deck_supervisor.write_supervisor_health(
                self.health_path, snap, expected_uid=self.uid, kmsg_path=self.kmsg_path
            )
            self.assertFalse(ok_ww)
        finally:
            os.chmod(self.log_dir, 0o700)

        leftover_tmps = [f for f in os.listdir(self.log_dir) if ".tmp." in f]
        self.assertEqual(leftover_tmps, [])

    def test_reaps_exited_child_processes_without_leaving_zombies(self):
        self._populate_procs()
        sup_state = deck_supervisor.SupervisorState()

        proc = deck_supervisor._spawn_daemon(
            [sys.executable, "-c", "import sys; sys.exit(0)"],
            self.log_path,
            self.kmsg_path,
            self.uid,
        )
        sup_state.track_process(proc)
        child_pid = proc.pid

        # Wait briefly for child to exit and become a zombie pending reap
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            stat_path = "/proc/%d/stat" % child_pid
            if os.path.exists(stat_path):
                with open(stat_path, "r", encoding="utf-8", errors="replace") as fh:
                    if ") Z " in fh.read():
                        break
            time.sleep(0.02)

        deck_supervisor.run_cycle(
            deck_dir=self.deck,
            log_path=self.log_path,
            kmsg_path=self.kmsg_path,
            proc_root=self.proc_root,
            expected_uid=self.uid,
            legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
            refusal_state={},
            now=100.0,
            run_periodic=False,
            kiosk_wait=0,
            enable_wifi_motion_lab=False,
            supervisor_state=sup_state,
            health_path=self.health_path,
        )

        self.assertNotIn(child_pid, sup_state.tracked_procs)
        with self.assertRaises(ChildProcessError):
            os.waitpid(child_pid, os.WNOHANG)

    def test_probe_deck_server_real_loopback_http(self):
        class _OkHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, fmt, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), _OkHandler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            ok, err = deck_supervisor.probe_deck_server(host="127.0.0.1", port=port, timeout=1.0)
            self.assertTrue(ok, err)
            self.assertEqual(err, "")
        finally:
            server.shutdown()
            server.server_close()
            t.join(timeout=2.0)

        # After shutdown, probe must fail cleanly
        ok_down, err_down = deck_supervisor.probe_deck_server(host="127.0.0.1", port=port, timeout=0.5)
        self.assertFalse(ok_down)
        self.assertTrue(bool(err_down))

    def test_wedged_deck_server_triggers_kill_and_backoff_restart_after_consecutive_probe_failures(self):
        self._populate_procs()
        sup_state = deck_supervisor.SupervisorState(
            backoff_base=20.0,
            backoff_max=300.0,
            probe_fail_threshold=3,
        )
        killed = []
        spawned = []
        probe_results = [
            (False, "timed out"),
            (False, "timed out"),
            (False, "timed out"),
            # Still wedged immediately after restart (within backoff window!)
            (False, "timed out"),
            (False, "timed out"),
            (False, "timed out"),
            # Recovers
            (True, ""),
        ]
        probe_idx = [0]

        def fake_probe():
            res = probe_results[probe_idx[0]]
            probe_idx[0] += 1
            return res

        def fake_kill(pid, sig):
            killed.append((pid, sig))

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            m = mock.MagicMock()
            m.pid = 3000 + len(spawned)
            m.poll.return_value = None
            return m

        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen):
            # Cycles 1-3 at t=0, 20, 40 -> 3rd failure kills PID 100 and restarts deck_server.py
            for t in (0.0, 20.0, 40.0):
                deck_supervisor.run_cycle(
                    deck_dir=self.deck,
                    log_path=self.log_path,
                    kmsg_path=self.kmsg_path,
                    proc_root=self.proc_root,
                    expected_uid=self.uid,
                    legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
                    refusal_state={},
                    now=t,
                    run_periodic=False,
                    kiosk_wait=0,
                    enable_wifi_motion_lab=False,
                    supervisor_state=sup_state,
                    health_path=self.health_path,
                    server_probe=fake_probe,
                    kill_fn=fake_kill,
                )

            self.assertEqual(killed, [(100, signal.SIGTERM)])
            self.assertEqual(len(spawned), 1)
            self.assertEqual(os.path.basename(spawned[0][2]), "deck_server.py")
            srv_health = sup_state.get_target("deck_server.py")
            self.assertEqual(srv_health.status, "RETRYING")
            self.assertEqual(srv_health.failures, 1)
            self.assertEqual(srv_health.next_retry_at, 60.0)

            # 3 more failures at t=45, 50, 55 (all < next_retry_at=60) -> kills wedged PID, respects backoff (no respawn yet)
            for t in (45.0, 50.0, 55.0):
                deck_supervisor.run_cycle(
                    deck_dir=self.deck,
                    log_path=self.log_path,
                    kmsg_path=self.kmsg_path,
                    proc_root=self.proc_root,
                    expected_uid=self.uid,
                    legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
                    refusal_state={},
                    now=t,
                    run_periodic=False,
                    kiosk_wait=0,
                    enable_wifi_motion_lab=False,
                    supervisor_state=sup_state,
                    health_path=self.health_path,
                    server_probe=fake_probe,
                    kill_fn=fake_kill,
                )

            self.assertEqual(len(killed), 2)
            self.assertEqual(len(spawned), 1, "restart must be suppressed while in backoff window")

            # Healthy probe at t=80 -> resets target to HEALTHY
            deck_supervisor.run_cycle(
                deck_dir=self.deck,
                log_path=self.log_path,
                kmsg_path=self.kmsg_path,
                proc_root=self.proc_root,
                expected_uid=self.uid,
                legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
                refusal_state={},
                now=80.0,
                run_periodic=False,
                kiosk_wait=0,
                enable_wifi_motion_lab=False,
                supervisor_state=sup_state,
                health_path=self.health_path,
                server_probe=fake_probe,
                kill_fn=fake_kill,
            )
            self.assertEqual(srv_health.status, "HEALTHY")
            self.assertEqual(srv_health.failures, 0)
            self.assertEqual(srv_health.probe_failures, 0)

    def test_slow_sntp_and_daily_export_do_not_block_run_cycle_and_bound_workers(self):
        self._populate_procs()
        sup_state = deck_supervisor.SupervisorState()
        workers = {}

        sntp_started = threading.Event()
        export_started = threading.Event()
        release_jobs = threading.Event()
        sntp_calls = [0]
        export_calls = [0]

        def slow_sntp():
            sntp_calls[0] += 1
            sntp_started.set()
            release_jobs.wait(timeout=5.0)
            return True

        def slow_export():
            export_calls[0] += 1
            export_started.set()
            release_jobs.wait(timeout=5.0)
            return True

        # Construct a local timestamp at 00:05:00 on 2026-06-15
        midnight_ts = time.mktime((2026, 6, 15, 0, 5, 0, 0, 0, -1))
        expected_day = time.strftime("%Y%m%d", time.localtime(midnight_ts))

        orig_last_sntp = deck_supervisor.last_sntp
        orig_last_export_day = deck_supervisor.last_export_day
        orig_last_export_attempt = deck_supervisor.last_export_attempt
        try:
            deck_supervisor.last_sntp = 0.0
            deck_supervisor.last_export_day = None
            deck_supervisor.last_export_attempt = None

            with mock.patch.object(deck_supervisor, "sntp", side_effect=slow_sntp), \
                 mock.patch.object(deck_supervisor, "daily_export", side_effect=slow_export):
                t0 = time.monotonic()
                deck_supervisor.run_cycle(
                    deck_dir=self.deck,
                    log_path=self.log_path,
                    kmsg_path=self.kmsg_path,
                    proc_root=self.proc_root,
                    expected_uid=self.uid,
                    legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
                    refusal_state={},
                    now=midnight_ts,
                    run_periodic=True,
                    kiosk_wait=0,
                    enable_wifi_motion_lab=False,
                    supervisor_state=sup_state,
                    health_path=self.health_path,
                    periodic_workers=workers,
                )
                elapsed1 = time.monotonic() - t0
                self.assertLess(elapsed1, 0.5, "run_cycle must not block on slow sntp/daily_export")
                self.assertTrue(sntp_started.wait(timeout=2.0))
                self.assertTrue(export_started.wait(timeout=2.0))

                # Second cycle while both workers are still blocked must NOT spawn duplicate workers
                deck_supervisor.last_sntp = 0.0
                deck_supervisor.last_export_attempt = None
                t1 = time.monotonic()
                deck_supervisor.run_cycle(
                    deck_dir=self.deck,
                    log_path=self.log_path,
                    kmsg_path=self.kmsg_path,
                    proc_root=self.proc_root,
                    expected_uid=self.uid,
                    legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
                    refusal_state={},
                    now=midnight_ts + 20.0,
                    run_periodic=True,
                    kiosk_wait=0,
                    enable_wifi_motion_lab=False,
                    supervisor_state=sup_state,
                    health_path=self.health_path,
                    periodic_workers=workers,
                )
                elapsed2 = time.monotonic() - t1
                self.assertLess(elapsed2, 0.5)
                self.assertEqual(sntp_calls[0], 1)
                self.assertEqual(export_calls[0], 1)

                release_jobs.set()
                for thr in workers.values():
                    thr.join(timeout=2.0)

                self.assertEqual(deck_supervisor.last_export_day, expected_day)
        finally:
            release_jobs.set()
            for thr in workers.values():
                thr.join(timeout=2.0)
            deck_supervisor.last_sntp = orig_last_sntp
            deck_supervisor.last_export_day = orig_last_export_day
            deck_supervisor.last_export_attempt = orig_last_export_attempt

    def test_maybe_daily_export_uses_injected_timestamp(self):
        orig_day = deck_supervisor.last_export_day
        orig_attempt = deck_supervisor.last_export_attempt
        try:
            deck_supervisor.last_export_day = None
            deck_supervisor.last_export_attempt = None

            afternoon_ts = time.mktime((2026, 7, 4, 14, 30, 0, 0, 0, -1))
            midnight_ts = time.mktime((2026, 7, 4, 0, 5, 0, 0, 0, -1))
            expected_day = time.strftime("%Y%m%d", time.localtime(midnight_ts))

            with mock.patch.object(deck_supervisor, "daily_export", return_value=True) as m_export:
                self.assertFalse(deck_supervisor.maybe_daily_export(now=afternoon_ts))
                self.assertEqual(m_export.call_count, 0)

                self.assertTrue(deck_supervisor.maybe_daily_export(now=midnight_ts))
                self.assertEqual(m_export.call_count, 1)
                self.assertEqual(deck_supervisor.last_export_day, expected_day)

                # Same day again -> already exported
                self.assertFalse(deck_supervisor.maybe_daily_export(now=midnight_ts + 120.0))
                self.assertEqual(m_export.call_count, 1)
        finally:
            deck_supervisor.last_export_day = orig_day
            deck_supervisor.last_export_attempt = orig_attempt

    def test_kiosk_relaunch_sets_system_bin_path_checks_exit_code_and_backs_off(self):
        self._populate_procs(include_kiosk=False)
        sup_state = deck_supervisor.SupervisorState(backoff_base=20.0, backoff_max=300.0)
        captured_envs = []

        def fake_call_fail(cmd, **kwargs):
            captured_envs.append(kwargs.get("env", {}))
            err_fh = kwargs.get("stderr")
            if err_fh is not None and hasattr(err_fh, "write"):
                err_fh.write(b"Error: Activity class does not exist\n")
                err_fh.flush()
            return 1

        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=False), \
             mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call_fail) as m_call:
            deck_supervisor.run_cycle(
                deck_dir=self.deck,
                log_path=self.log_path,
                kmsg_path=self.kmsg_path,
                proc_root=self.proc_root,
                expected_uid=self.uid,
                legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
                refusal_state={},
                now=100.0,
                run_periodic=False,
                kiosk_wait=0,
                enable_wifi_motion_lab=False,
                supervisor_state=sup_state,
                health_path=self.health_path,
            )
            # Cycle at t=110 (< next_retry_at=120) must be backed off
            deck_supervisor.run_cycle(
                deck_dir=self.deck,
                log_path=self.log_path,
                kmsg_path=self.kmsg_path,
                proc_root=self.proc_root,
                expected_uid=self.uid,
                legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
                refusal_state={},
                now=110.0,
                run_periodic=False,
                kiosk_wait=0,
                enable_wifi_motion_lab=False,
                supervisor_state=sup_state,
                health_path=self.health_path,
            )

        self.assertEqual(m_call.call_count, 1)
        self.assertTrue(captured_envs[0].get("PATH", "").startswith("/system/bin:"))
        kiosk_health = sup_state.get_target("kiosk")
        self.assertEqual(kiosk_health.status, "RETRYING")
        self.assertEqual(kiosk_health.failures, 1)
        self.assertEqual(kiosk_health.next_retry_at, 120.0)
        with open(self.log_path, "r", encoding="utf-8") as fh:
            log_text = fh.read()
        self.assertIn("kiosk relaunch failed rc=1", log_text)
        self.assertIn("Activity class does not exist", log_text)

        # At t=120, am exits 0 but kiosk PID is still absent -> treated as failure (#2)
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=False), \
             mock.patch.object(deck_supervisor.subprocess, "call", return_value=0) as m_call2:
            deck_supervisor.run_cycle(
                deck_dir=self.deck,
                log_path=self.log_path,
                kmsg_path=self.kmsg_path,
                proc_root=self.proc_root,
                expected_uid=self.uid,
                legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
                refusal_state={},
                now=120.0,
                run_periodic=False,
                kiosk_wait=0,
                enable_wifi_motion_lab=False,
                supervisor_state=sup_state,
                health_path=self.health_path,
            )
        self.assertEqual(m_call2.call_count, 1)
        self.assertEqual(kiosk_health.failures, 2)
        self.assertEqual(kiosk_health.next_retry_at, 160.0)

        # At t=160, am exits 0 and kiosk PID appears -> recovers to HEALTHY
        def fake_call_ok(cmd, **kwargs):
            _make_fake_proc(self.proc_root, {"501": [deck_supervisor.KIOSK_PKG]})
            return 0

        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=False), \
             mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call_ok):
            deck_supervisor.run_cycle(
                deck_dir=self.deck,
                log_path=self.log_path,
                kmsg_path=self.kmsg_path,
                proc_root=self.proc_root,
                expected_uid=self.uid,
                legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
                refusal_state={},
                now=160.0,
                run_periodic=False,
                kiosk_wait=0,
                enable_wifi_motion_lab=False,
                supervisor_state=sup_state,
                health_path=self.health_path,
            )
        self.assertEqual(kiosk_health.status, "HEALTHY")
        self.assertEqual(kiosk_health.failures, 0)
        self.assertEqual(kiosk_health.next_retry_at, 0.0)


if __name__ == "__main__":
    unittest.main()
