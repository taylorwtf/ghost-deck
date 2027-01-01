import http.server
import json
import os
import signal
import socket
import stat
import struct
import subprocess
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


def _make_trusted_wifi_motion_lab(deck_dir):
    """Create wifi_motion_lab.py and its five required imported modules under trusted modes."""
    lab_dir = os.path.join(deck_dir, "lab")
    os.makedirs(lab_dir, mode=0o700, exist_ok=True)
    os.chmod(lab_dir, 0o700)
    lab_script = os.path.join(lab_dir, "wifi_motion_lab.py")
    _make_script(lab_script, 0o700, content="#!/usr/bin/env python3\n")
    for mod_path in (
        os.path.join(lab_dir, "runtime.py"),
        os.path.join(lab_dir, "validation.py"),
        os.path.join(lab_dir, "terminal_layout.py"),
        os.path.join(lab_dir, "wifi_sockets.py"),
        os.path.join(deck_dir, "terminal_layout.py"),
    ):
        _make_script(mod_path, 0o600, content="TRUSTED = True\n")
    return lab_script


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
        lab_script = _make_trusted_wifi_motion_lab(self.deck)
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

    def test_wifi_motion_lab_target_checks_repo_root_and_imported_modules(self):
        repo_root = os.path.join(self.tmpdir.name, "repo")
        deck_dir = os.path.join(repo_root, "deck")
        os.makedirs(deck_dir, mode=0o700)
        os.chmod(repo_root, 0o700)
        os.chmod(deck_dir, 0o700)
        lab_script = _make_trusted_wifi_motion_lab(deck_dir)
        lab_dir = os.path.dirname(lab_script)

        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            lab_script, expected_uid=self.uid
        )
        self.assertTrue(ok, err)

        # Untrusted repo_root rejected
        os.chmod(repo_root, 0o770)
        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            lab_script, expected_uid=self.uid
        )
        self.assertFalse(ok)
        self.assertIn("repo root", err)
        os.chmod(repo_root, 0o700)

        sym_repo = os.path.join(self.tmpdir.name, "sym_repo")
        os.symlink(repo_root, sym_repo)
        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            os.path.join(sym_repo, "deck", "lab", "wifi_motion_lab.py"),
            expected_uid=self.uid,
        )
        self.assertFalse(ok)
        self.assertIn("symlink", err)

        # Imported module checks (unsafe mode, symlink, missing)
        for mod_path in (
            os.path.join(lab_dir, "runtime.py"),
            os.path.join(lab_dir, "validation.py"),
            os.path.join(lab_dir, "terminal_layout.py"),
            os.path.join(lab_dir, "wifi_sockets.py"),
            os.path.join(deck_dir, "terminal_layout.py"),
        ):
            os.chmod(mod_path, 0o666)
            ok, err = deck_supervisor.check_wifi_motion_lab_target(
                lab_script, expected_uid=self.uid
            )
            self.assertFalse(ok, "expected rejection for world-writable %s" % mod_path)
            self.assertIn("group/world-writable", err)
            os.chmod(mod_path, 0o600)

            bak = mod_path + ".bak"
            os.rename(mod_path, bak)
            ok, _ = deck_supervisor.check_wifi_motion_lab_target(
                lab_script, expected_uid=self.uid
            )
            self.assertFalse(ok, "expected rejection for missing %s" % mod_path)
            os.symlink(bak, mod_path)
            ok, err = deck_supervisor.check_wifi_motion_lab_target(
                lab_script, expected_uid=self.uid
            )
            self.assertFalse(ok, "expected rejection for symlinked %s" % mod_path)
            self.assertIn("symlink", err)
            os.unlink(mod_path)
            os.rename(bak, mod_path)

        # Optional __init__.py checks
        lab_init = os.path.join(lab_dir, "__init__.py")
        deck_init = os.path.join(deck_dir, "__init__.py")
        _make_script(lab_init, 0o600, content="# init\n")
        _make_script(deck_init, 0o600, content="# init\n")
        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            lab_script, expected_uid=self.uid
        )
        self.assertTrue(ok, err)

        os.chmod(lab_init, 0o666)
        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            lab_script, expected_uid=self.uid
        )
        self.assertFalse(ok)
        self.assertIn("group/world-writable", err)
        os.unlink(lab_init)

        os.unlink(deck_init)
        os.symlink(os.path.join(self.tmpdir.name, "dangling_init.py"), deck_init)
        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            lab_script, expected_uid=self.uid
        )
        self.assertFalse(ok)
        self.assertIn("symlink", err)
        os.unlink(deck_init)

    def test_wifi_motion_lab_target_checks_pycache_and_pyc_files(self):
        lab_script = _make_trusted_wifi_motion_lab(self.deck)
        lab_dir = os.path.dirname(lab_script)
        lab_cache = os.path.join(lab_dir, "__pycache__")
        deck_cache = os.path.join(self.deck, "__pycache__")

        # Empty 0700 __pycache__ directories pass
        os.makedirs(lab_cache, mode=0o700)
        os.chmod(lab_cache, 0o700)
        os.makedirs(deck_cache, mode=0o700)
        os.chmod(deck_cache, 0o700)
        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            lab_script, expected_uid=self.uid
        )
        self.assertTrue(ok, err)

        # Trusted 0700/__pycache__ with 0600 .pyc files passes
        lab_pyc = os.path.join(lab_cache, "wifi_sockets.cpython-312.pyc")
        deck_pyc = os.path.join(deck_cache, "terminal_layout.cpython-312.pyc")
        _make_script(lab_pyc, 0o600, content="trusted")
        _make_script(deck_pyc, 0o600, content="trusted")
        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            lab_script, expected_uid=self.uid
        )
        self.assertTrue(ok, err)

        # Group/world-writable __pycache__ rejected
        for cache_dir in (lab_cache, deck_cache):
            for bad_mode in (0o770, 0o777):
                os.chmod(cache_dir, bad_mode)
                ok, err = deck_supervisor.check_wifi_motion_lab_target(
                    lab_script, expected_uid=self.uid
                )
                self.assertFalse(ok)
                self.assertIn("group/world-writable", err)
            os.chmod(cache_dir, 0o700)

        # Untrusted .pyc inside __pycache__ rejected
        for pyc_path in (lab_pyc, deck_pyc):
            os.chmod(pyc_path, 0o777)
            ok, err = deck_supervisor.check_wifi_motion_lab_target(
                lab_script, expected_uid=self.uid
            )
            self.assertFalse(ok)
            self.assertIn("group/world-writable", err)
            os.chmod(pyc_path, 0o600)

        # Symlinked .pyc inside __pycache__ rejected
        sym_pyc = os.path.join(lab_cache, "sym.pyc")
        os.symlink(lab_pyc, sym_pyc)
        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            lab_script, expected_uid=self.uid
        )
        self.assertFalse(ok)
        self.assertIn("symlink", err)
        os.unlink(sym_pyc)

        # Nested subdirectory inside __pycache__ rejected
        nested_dir = os.path.join(lab_cache, "nested")
        os.makedirs(nested_dir, mode=0o700)
        os.chmod(nested_dir, 0o700)
        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            lab_script, expected_uid=self.uid
        )
        self.assertFalse(ok)
        self.assertIn("not a regular file", err)
        os.rmdir(nested_dir)

        # Symlinked __pycache__ (including dangling) rejected
        os.unlink(lab_pyc)
        os.rmdir(lab_cache)
        os.symlink(os.path.join(self.tmpdir.name, "missing_cache"), lab_cache)
        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            lab_script, expected_uid=self.uid
        )
        self.assertFalse(ok)
        self.assertIn("symlink", err)
        os.unlink(lab_cache)

        os.unlink(deck_pyc)
        os.rmdir(deck_cache)
        os.symlink(os.path.join(self.tmpdir.name, "missing_deck_cache"), deck_cache)
        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            lab_script, expected_uid=self.uid
        )
        self.assertFalse(ok)
        self.assertIn("symlink", err)
        os.unlink(deck_cache)

        # Direct .pyc files in lab_dir or deck_dir
        direct_pyc = os.path.join(lab_dir, "wifi_sockets.pyc")
        _make_script(direct_pyc, 0o600, content="trusted")
        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            lab_script, expected_uid=self.uid
        )
        self.assertTrue(ok, err)

        os.chmod(direct_pyc, 0o666)
        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            lab_script, expected_uid=self.uid
        )
        self.assertFalse(ok)
        self.assertIn("group/world-writable", err)
        os.unlink(direct_pyc)

        sym_direct_pyc = os.path.join(self.deck, "terminal_layout.pyc")
        os.symlink(os.path.join(self.tmpdir.name, "missing_direct.pyc"), sym_direct_pyc)
        ok, err = deck_supervisor.check_wifi_motion_lab_target(
            lab_script, expected_uid=self.uid
        )
        self.assertFalse(ok)
        self.assertIn("symlink", err)
        os.unlink(sym_direct_pyc)


class TestDeckSupervisorCycleAndRegressions(unittest.TestCase):
    def setUp(self):
        deck_supervisor._TARGET_STATE.clear()
        deck_supervisor._TRACKED_CHILDREN.clear()
        self.addCleanup(deck_supervisor._TARGET_STATE.clear)
        self.addCleanup(deck_supervisor._TRACKED_CHILDREN.clear)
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
        lab_script = _make_trusted_wifi_motion_lab(self.deck)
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
            ["/usr/bin/python3", "-u", lab_script, "--transitions-only"],
            ["/system/bin/sh", ble_script],
        ]
        self.assertEqual(spawned, expected_cmds)
        self.assertEqual(
            am_calls,
            [["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"]],
        )

    def test_wifi_motion_lab_log_samples_env_override(self):
        lab_script = _make_trusted_wifi_motion_lab(self.deck)
        self._populate_all_core_and_kiosk_running()

        spawned = []

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            m = mock.MagicMock()
            m.pid = 4321
            return m

        with mock.patch.dict(os.environ, {"DECK_WIFI_MOTION_LAB_LOG_SAMPLES": "1"}), \
             mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(deck_supervisor.subprocess, "call", return_value=0):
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

        # Single entry point: boot/99-deck.sh launches deck_supervisor.py
        # directly (not deck_watchdog.sh), and stage2-service.sh delegates
        # supervisor ownership to boot/99-deck.sh.
        self.assertIn("setsid /usr/bin/python3 -u /root/deck/deck_supervisor.py", boot_99)
        self.assertNotIn("deck_watchdog.sh", boot_99)
        self.assertNotIn('_s2_launch_py "deck_supervisor"', stage2)


class TestDeckSupervisorSNTPAndLogging(unittest.TestCase):
    NTP_EPOCH_OFFSET = 2208988800

    def _build_ntp_packet(self, unix_ts=1765000000, raw_tx=None, stratum=1):
        if raw_tx is None:
            raw_tx = int(unix_ts) + self.NTP_EPOCH_OFFSET
        pkt = bytearray(48)
        pkt[0] = 0x1C  # LI=0, VN=3, Mode=4 (server)
        pkt[1] = stratum
        struct.pack_into("!I", pkt, 40, raw_tx)
        return bytes(pkt)

    def _make_mock_socket(self, reply=None, recv_side_effect=None):
        sock = mock.MagicMock()
        sock.__enter__.return_value = sock
        sock.__exit__.return_value = False
        if recv_side_effect is not None:
            sock.recv.side_effect = recv_side_effect
        else:
            sock.recv.return_value = reply
        return sock

    def test_log_passes_expected_uid_to_write_log(self):
        with mock.patch.object(deck_supervisor, "write_log") as m_write:
            deck_supervisor._log("hello")
        m_write.assert_called_once_with(
            "[SUP] hello", expected_uid=deck_supervisor.EXPECTED_UID
        )

    def test_sntp_steps_clock_when_drift_exceeds_2s_and_closes_socket(self):
        target_ts = 1765000000
        sock = self._make_mock_socket(reply=self._build_ntp_packet(unix_ts=target_ts))
        logs = []

        with mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.time, "time", return_value=target_ts - 10), \
             mock.patch.object(deck_supervisor.subprocess, "call", return_value=0) as m_call:
            ok = deck_supervisor.sntp(log_fn=logs.append)

        self.assertTrue(ok)
        m_call.assert_called_once_with(["/bin/date", "-u", "-s", "@%d" % target_ts])
        sock.__exit__.assert_called_once()
        self.assertEqual(logs, ["[SUP] NTP step to %d" % target_ts])

    def test_sntp_skips_clock_step_for_small_offset(self):
        target_ts = 1765000000
        sock = self._make_mock_socket(reply=self._build_ntp_packet(unix_ts=target_ts))
        logs = []

        with mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.time, "time", return_value=target_ts - 1.0), \
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call:
            ok = deck_supervisor.sntp(log_fn=logs.append)

        self.assertTrue(ok)
        m_call.assert_not_called()
        sock.__exit__.assert_called_once()
        self.assertEqual(logs, [])

    def test_sntp_rejects_truncated_packet_and_closes_socket(self):
        sock = self._make_mock_socket(reply=b"\x1c\x01" + b"\x00" * 30)
        logs = []

        with mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call:
            ok = deck_supervisor.sntp(log_fn=logs.append)

        self.assertFalse(ok)
        m_call.assert_not_called()
        sock.__exit__.assert_called_once()
        self.assertEqual(len(logs), 1)
        self.assertIn("[SUP] NTP sync error: truncated packet", logs[0])

    def test_sntp_rejects_zero_stratum_kiss_of_death_and_closes_socket(self):
        sock = self._make_mock_socket(
            reply=self._build_ntp_packet(unix_ts=1765000000, stratum=0)
        )
        logs = []

        with mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call:
            ok = deck_supervisor.sntp(log_fn=logs.append)

        self.assertFalse(ok)
        m_call.assert_not_called()
        sock.__exit__.assert_called_once()
        self.assertEqual(len(logs), 1)
        self.assertIn("[SUP] NTP sync error: invalid stratum 0", logs[0])

    def test_sntp_logs_socket_timeout_and_closes_socket(self):
        sock = self._make_mock_socket(recv_side_effect=socket.timeout("timed out"))
        logs = []

        with mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call:
            ok = deck_supervisor.sntp(log_fn=logs.append)

        self.assertFalse(ok)
        m_call.assert_not_called()
        sock.__exit__.assert_called_once()
        self.assertEqual(len(logs), 1)
        self.assertIn("[SUP] NTP sync error:", logs[0])
        self.assertIn("timed out", logs[0])

    def test_sntp_logs_nonzero_date_exit_without_step_log(self):
        target_ts = 1765000000
        sock = self._make_mock_socket(reply=self._build_ntp_packet(unix_ts=target_ts))
        logs = []

        with mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.time, "time", return_value=target_ts - 60), \
             mock.patch.object(deck_supervisor.subprocess, "call", return_value=2):
            ok = deck_supervisor.sntp(log_fn=logs.append)

        self.assertFalse(ok)
        sock.__exit__.assert_called_once()
        self.assertEqual(len(logs), 1)
        self.assertIn("[SUP] NTP step failed", logs[0])
        self.assertIn("2", logs[0])
        self.assertNotIn("NTP step to", logs[0])

    def test_run_cycle_routes_sntp_logs_through_cycle_logger(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        uid = os.getuid()
        deck = os.path.join(tmpdir.name, "deck")
        log_dir = os.path.join(deck, "logs")
        log_path = os.path.join(log_dir, "deck.log")
        kmsg_path = os.path.join(tmpdir.name, "kmsg")
        proc_root = os.path.join(tmpdir.name, "proc")
        os.makedirs(log_dir, mode=0o700)
        os.chmod(deck, 0o700)
        os.chmod(log_dir, 0o700)
        os.makedirs(proc_root, mode=0o700)

        procs = {"500": [deck_supervisor.KIOSK_PKG]}
        _make_fake_proc(proc_root, procs)

        sock = self._make_mock_socket(recv_side_effect=socket.timeout("sntp timeout"))

        with mock.patch.object(deck_supervisor, "last_sntp", 0.0), \
             mock.patch.object(deck_supervisor, "maybe_daily_export"), \
             mock.patch.object(deck_supervisor.socket, "socket", return_value=sock):
            deck_supervisor.run_cycle(
                deck_dir=deck,
                daemons=[],
                log_path=log_path,
                kmsg_path=kmsg_path,
                proc_root=proc_root,
                expected_uid=uid,
                legacy_ble=os.path.join(tmpdir.name, "no_legacy_ble.sh"),
                refusal_state={},
                now=2000.0,
                run_periodic=True,
                kiosk_wait=0,
                enable_wifi_motion_lab=False,
            )
            self.assertTrue(deck_supervisor.wait_periodic_jobs(timeout=2.0))

        with open(log_path, "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("[SUP] NTP sync error: sntp timeout", content)


class TestDeckSupervisorBatteryLoadShedding(unittest.TestCase):
    def setUp(self):
        deck_supervisor._TARGET_STATE.clear()
        deck_supervisor._TRACKED_CHILDREN.clear()
        self.addCleanup(deck_supervisor._TARGET_STATE.clear)
        self.addCleanup(deck_supervisor._TRACKED_CHILDREN.clear)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.uid = os.getuid()
        self.deck = os.path.join(self.tmpdir.name, "deck")
        self.log_dir = os.path.join(self.deck, "logs")
        self.log_path = os.path.join(self.log_dir, "deck.log")
        self.kmsg_path = os.path.join(self.tmpdir.name, "kmsg")
        with open(self.kmsg_path, "w", encoding="utf-8"):
            pass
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
        now=None,
        target_state=None,
    ):
        deck_supervisor.run_cycle(
            deck_dir=self.deck,
            log_path=self.log_path if log_path is None else log_path,
            kmsg_path=self.kmsg_path,
            proc_root=self.proc_root,
            expected_uid=self.uid,
            legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
            refusal_state=refusal_state,
            now=now,
            run_periodic=False,
            kiosk_wait=0,
            enable_wifi_motion_lab=enable_wifi_motion_lab,
            battery_capacity_path=self.cap_path if cap_path is None else cap_path,
            shed_state=shed_state,
            target_state=target_state,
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
        timeouts = []

        def fake_call(cmd, **kwargs):
            calls.append(cmd)
            timeouts.append(kwargs.get("timeout"))
            return 0

        with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call):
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
        self.assertEqual(
            timeouts,
            [deck_supervisor.ANDROID_CMD_TIMEOUT, deck_supervisor.ANDROID_CMD_TIMEOUT],
        )
        self.assertTrue(all(isinstance(t, (int, float)) and t > 0 for t in timeouts))
        self.assertEqual(m_popen.call_count, 0)

        # Kiosk is now stopped in /proc; subsequent cycles at 14% must NOT relaunch kiosk
        # and must NOT re-issue keyevent/force-stop.
        self._populate_procs(include_kiosk=False)
        calls.clear()
        with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call):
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

        def fake_call(cmd, **kwargs):
            calls.append(cmd)
            return 0

        with mock.patch.object(deck_supervisor.os, "kill", side_effect=fake_kill), \
             mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call):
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
             mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call):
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
        shed_state = {"shed_ui": True, "shed_daemons": True}

        # Capacity rises to 21%: must maintain shed state (no relaunches)
        self._set_capacity("21\n")
        with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call:
            self._run_once(refusal_state, shed_state)

        self.assertTrue(shed_state["shed_ui"])
        self.assertTrue(shed_state["shed_daemons"])
        self.assertEqual(m_popen.call_count, 0)
        self.assertEqual(m_call.call_count, 0)

        # Capacity reaches 22%: clears shed state and restores kiosk + 4 shed daemons
        self._set_capacity("22\n")
        spawned = []
        calls = []

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            m = mock.MagicMock()
            m.pid = 8000 + len(spawned)
            return m

        def fake_call(cmd, **kwargs):
            calls.append(cmd)
            return 0

        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call):
            self._run_once(refusal_state, shed_state)

        self.assertFalse(shed_state["shed_ui"])
        self.assertFalse(shed_state["shed_daemons"])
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

        def fake_call(cmd, **kwargs):
            calls.append(cmd)
            return 0

        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call):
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
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call, \
             mock.patch.object(deck_supervisor.os, "kill") as m_kill:
            for _ in range(4):
                self._run_once(refusal_state, shed_state, cap_path=missing_cap)

        self.assertFalse(shed_state["shed_ui"])
        self.assertFalse(shed_state["shed_daemons"])
        self.assertEqual(m_popen.call_count, 0)
        self.assertEqual(m_call.call_count, 0)
        self.assertEqual(m_kill.call_count, 0)

        with open(self.log_path, "r", encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        bat_refusals = [ln for ln in lines if "REFUSED" in ln and missing_cap in ln]
        self.assertEqual(len(bat_refusals), 1, "missing capacity must log refusal once")

        # Malformed capacity also logs once and does not shed
        self._set_capacity("not-a-number\n")
        with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call, \
             mock.patch.object(deck_supervisor.os, "kill") as m_kill:
            for _ in range(4):
                self._run_once(refusal_state, shed_state, cap_path=self.cap_path)

        self.assertFalse(shed_state["shed_ui"])
        self.assertFalse(shed_state["shed_daemons"])
        self.assertEqual(m_popen.call_count, 0)
        self.assertEqual(m_call.call_count, 0)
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
        with mock.patch.object(deck_supervisor, "LOG_MAX_BYTES", 64), \
             mock.patch.object(deck_supervisor, "LOG_MAX_BACKUPS", 2), \
             mock.patch.object(deck_supervisor.subprocess, "call", return_value=0):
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
        with mock.patch.object(deck_supervisor.subprocess, "call", return_value=0):
            self._run_once({}, {}, log_path=sym_log)

        with open(self.kmsg_path, "r", encoding="utf-8") as fh:
            kmsg_text = fh.read()
        self.assertIn("[ghost-deck] [SUP] battery cap=14% shed_ui", kmsg_text)

    def test_drop_to_7_sheds_wifi_motion_lab_and_restores_at_22(self):
        self.assertIn("lab/wifi_motion_lab.py", deck_supervisor.SHED_DAEMON_REL)
        lab_script = _make_trusted_wifi_motion_lab(self.deck)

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

        with mock.patch.object(deck_supervisor.os, "kill", side_effect=fake_kill), \
             mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "call", return_value=0):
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
                 mock.patch.object(deck_supervisor.subprocess, "call") as m_call:
                self._run_once(refusal_state, shed_state, enable_wifi_motion_lab=True)
            self.assertEqual(m_popen.call_count, 0)
            self.assertEqual(m_call.call_count, 0)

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
             mock.patch.object(deck_supervisor.subprocess, "call", return_value=0):
            self._run_once(refusal_state, shed_state, enable_wifi_motion_lab=True)

        self.assertFalse(shed_state["shed_daemons"])
        self.assertIn(["/usr/bin/python3", "-u", lab_script, "--transitions-only"], spawned)

    def test_android_cmd_timeout_parser_falls_back_on_invalid_values(self):
        default = deck_supervisor.ANDROID_CMD_DEFAULT_TIMEOUT
        self.assertGreater(default, 0)
        self.assertEqual(deck_supervisor._parse_positive_timeout("4.5", default), 4.5)
        self.assertEqual(deck_supervisor._parse_positive_timeout(" 12 ", default), 12.0)
        for bad in (None, "", "   ", "abc", "nan", "inf", "-inf", "0", "-1", "-0.25"):
            self.assertEqual(
                deck_supervisor._parse_positive_timeout(bad, default),
                default,
                "expected default fallback for %r" % (bad,),
            )

    def test_shed_ui_timeout_still_force_stops_kiosk_and_supervises_core_daemons(self):
        self._populate_procs(exclude_rels=("deck_server.py",), include_kiosk=True)
        self._set_capacity("14\n")
        refusal_state = {}
        shed_state = {}
        calls = []
        timeouts = []
        spawned = []

        def fake_call(cmd, **kwargs):
            calls.append(cmd)
            timeouts.append(kwargs.get("timeout"))
            if cmd == ["/system/bin/input", "keyevent", "223"]:
                raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
            return 0

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            m = mock.MagicMock()
            m.pid = 9101
            return m

        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call):
            self._run_once(refusal_state, shed_state)

        self.assertFalse(shed_state["shed_ui"])
        self.assertEqual(
            calls,
            [
                ["/system/bin/input", "keyevent", "223"],
                ["/system/bin/am", "force-stop", "com.local.deckkiosk"],
            ],
        )
        self.assertEqual(
            timeouts,
            [deck_supervisor.ANDROID_CMD_TIMEOUT, deck_supervisor.ANDROID_CMD_TIMEOUT],
        )
        self.assertEqual(
            spawned,
            [["/usr/bin/python3", "-u", os.path.join(self.deck, "deck_server.py")]],
        )
        with open(self.log_path, "r", encoding="utf-8") as fh:
            log_text = fh.read()
        self.assertIn("battery shed_ui command failed (/system/bin/input keyevent 223)", log_text)
        self.assertIn("timed out", log_text)

        # Next cycle at 14% with kiosk stopped: must NOT relaunch kiosk while cap < 15%,
        # and once input succeeds, shed_ui flips True.
        self._populate_procs(include_kiosk=False)
        calls.clear()
        with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call):
            self._run_once(refusal_state, shed_state)
        self.assertFalse(shed_state["shed_ui"])
        self.assertNotIn(["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"], calls)
        self.assertEqual(m_popen.call_count, 0)

    def test_shed_ui_injects_system_bin_path_and_handles_exit_127_with_deduped_stderr(self):
        self._populate_procs(include_kiosk=True)
        self._set_capacity("12\n")
        refusal_state = {}
        shed_state = {}
        seen_paths = []
        calls = []
        noisy_err = ("/system/bin/input: cmd: not found\n" * 20).encode("utf-8")

        def fake_call_partial_fail(cmd, **kwargs):
            calls.append(cmd)
            seen_paths.append(kwargs.get("env", {}).get("PATH", ""))
            if cmd == ["/system/bin/input", "keyevent", "223"]:
                err_fh = kwargs.get("stderr")
                if hasattr(err_fh, "write"):
                    err_fh.write(noisy_err)
                return 127
            return 0

        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}, clear=False), \
             mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call_partial_fail):
            self._run_once(refusal_state, shed_state)
            # Kiosk is now stopped in /proc because am force-stop succeeded; repeat 2 more cycles
            self._populate_procs(include_kiosk=False)
            self._run_once(refusal_state, shed_state)
            self._run_once(refusal_state, shed_state)

        self.assertEqual(m_popen.call_count, 0)
        self.assertFalse(shed_state["shed_ui"])
        # Kiosk must not be relaunched while battery stays below 15%
        self.assertNotIn(
            ["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"],
            calls,
        )
        self.assertTrue(seen_paths)
        for path_val in seen_paths:
            parts = path_val.split(os.pathsep)
            self.assertEqual(parts[0], "/system/bin")
            self.assertIn("/usr/bin", parts)

        with open(self.log_path, "r", encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        refusal_lines = [ln for ln in lines if "REFUSED /system/bin/input:" in ln]
        self.assertEqual(
            len(refusal_lines),
            1,
            "repeated shed_ui exit 127 refusal must be deduplicated, got: %r" % lines,
        )
        self.assertIn("exit 127:", refusal_lines[0])
        self.assertIn("cmd: not found", refusal_lines[0])
        self.assertTrue(refusal_lines[0].endswith("..."))
        self.assertLess(len(refusal_lines[0]), 400)
        self.assertNotIn("battery cap=12% shed_ui", "\n".join(lines))

        # Once both commands exit 0, shed_ui becomes True and refusal clears
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/system/bin:/bin"}, clear=False), \
             mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "call", return_value=0) as m_call:
            self._run_once(refusal_state, shed_state)
        self.assertTrue(shed_state["shed_ui"])
        self.assertEqual(m_popen.call_count, 0)
        self.assertEqual(m_call.call_count, 2)
        for call_args in m_call.call_args_list:
            parts = call_args.kwargs["env"]["PATH"].split(os.pathsep)
            self.assertEqual(parts.count("/system/bin"), 1)
        self.assertNotIn("battery_shed_ui:/system/bin/input keyevent 223", refusal_state)
        with open(self.log_path, "r", encoding="utf-8") as fh:
            self.assertIn("battery cap=12% shed_ui", fh.read())

    def test_kiosk_am_start_injects_system_bin_path_and_records_nonzero_exit_refusal(self):
        self._populate_procs(include_kiosk=False)
        self._set_capacity("80\n")
        refusal_state = {}
        shed_state = {}
        seen_paths = []

        def fake_call_127(cmd, **kwargs):
            seen_paths.append(kwargs.get("env", {}).get("PATH", ""))
            err_fh = kwargs.get("stderr")
            if hasattr(err_fh, "write"):
                err_fh.write(b"/system/bin/am: app_process: not found\n")
            return 127

        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}, clear=False), \
             mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call_127):
            for ts in (1000.0, 1020.0, 1060.0):
                self._run_once(refusal_state, shed_state, now=ts)

        self.assertEqual(m_popen.call_count, 0)
        self.assertEqual(len(seen_paths), 3)
        for path_val in seen_paths:
            self.assertEqual(path_val.split(os.pathsep)[0], "/system/bin")

        self.assertIn("kiosk", refusal_state)
        self.assertIn("exit 127", refusal_state["kiosk"])
        self.assertIn("app_process: not found", refusal_state["kiosk"])

        with open(self.log_path, "r", encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        kiosk_refusals = [ln for ln in lines if "REFUSED /system/bin/am: kiosk launch failed:" in ln]
        self.assertEqual(len(kiosk_refusals), 1, "kiosk exit 127 refusal must be deduped: %r" % lines)
        self.assertFalse(any("kiosk check relaunch" in ln for ln in lines))

        # Recovery on exit 0 clears refusal and logs relaunch (after backoff window expires)
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}, clear=False), \
             mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "call", return_value=0):
            self._run_once(refusal_state, shed_state, now=1140.0)
        self.assertNotIn("kiosk", refusal_state)
        with open(self.log_path, "r", encoding="utf-8") as fh:
            self.assertIn("kiosk check relaunch", fh.read())

    def test_real_shell_wrappers_succeed_under_chroot_path_and_fail_without_system_bin(self):
        fake_sys_bin = os.path.join(self.tmpdir.name, "fake_system_bin")
        os.makedirs(fake_sys_bin, mode=0o700)
        marker = os.path.join(self.tmpdir.name, "wrapper_calls.log")

        helper_bin = os.path.join(fake_sys_bin, "fake_android_cmd")
        _make_script(
            helper_bin,
            0o755,
            content="#!/bin/sh\nprintf '%%s\\n' \"$*\" >> '%s'\nexit 0\n" % marker,
        )
        fake_input = os.path.join(fake_sys_bin, "input")
        _make_script(
            fake_input,
            0o755,
            content="#!/bin/sh\nexec fake_android_cmd input \"$@\"\n",
        )
        fake_am = os.path.join(fake_sys_bin, "am")
        _make_script(
            fake_am,
            0o755,
            content="#!/bin/sh\nexec fake_android_cmd am \"$@\"\n",
        )

        chroot_path = "/usr/bin:/bin:/usr/sbin:/sbin"
        # Confirm direct execution with chroot PATH reproduces exit 127
        direct_rc = subprocess.call(
            [fake_input, "keyevent", "223"],
            env={"PATH": chroot_path},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.assertEqual(direct_rc, 127)

        # Through run_cycle with chroot PATH, helper injects fake_sys_bin so wrappers exit 0
        self._populate_procs(include_kiosk=True)
        self._set_capacity("12\n")
        refusal_state = {}
        shed_state = {}
        with mock.patch.dict(os.environ, {"PATH": chroot_path}, clear=False), \
             mock.patch.object(deck_supervisor, "ANDROID_SYSTEM_BIN", fake_sys_bin), \
             mock.patch.object(deck_supervisor, "INPUT_BIN", fake_input), \
             mock.patch.object(deck_supervisor, "AM_BIN", fake_am), \
             mock.patch.object(deck_supervisor, "_spawn_daemon") as m_spawn:
            self._run_once(refusal_state, shed_state)

        self.assertEqual(m_spawn.call_count, 0)
        self.assertTrue(shed_state["shed_ui"])
        with open(marker, "r", encoding="utf-8") as fh:
            recorded = [ln.strip() for ln in fh if ln.strip()]
        self.assertEqual(
            recorded,
            [
                "input keyevent 223",
                "am force-stop com.local.deckkiosk",
            ],
        )

        # Also test real am start wrapper at 80% battery when kiosk is stopped
        self._populate_procs(include_kiosk=False)
        self._set_capacity("80\n")
        with mock.patch.dict(os.environ, {"PATH": chroot_path}, clear=False), \
             mock.patch.object(deck_supervisor, "ANDROID_SYSTEM_BIN", fake_sys_bin), \
             mock.patch.object(deck_supervisor, "INPUT_BIN", fake_input), \
             mock.patch.object(deck_supervisor, "AM_BIN", fake_am), \
             mock.patch.object(deck_supervisor, "_spawn_daemon") as m_spawn:
            self._run_once(refusal_state, shed_state)

        self.assertEqual(m_spawn.call_count, 0)
        self.assertFalse(shed_state["shed_ui"])
        with open(marker, "r", encoding="utf-8") as fh:
            recorded = [ln.strip() for ln in fh if ln.strip()]
        self.assertEqual(
            recorded[-1],
            "am start -n com.local.deckkiosk/.MainActivity",
        )

        # Also test real wrapper failing with stderr under run_cycle -> shed_ui stays False
        failing_input = os.path.join(fake_sys_bin, "input_fail")
        _make_script(
            failing_input,
            0o755,
            content="#!/bin/sh\nprintf 'binder service unavailable\\n' >&2\nexit 127\n",
        )
        self._populate_procs(include_kiosk=True)
        self._set_capacity("12\n")
        refusal_state2 = {}
        shed_state2 = {}
        with mock.patch.dict(os.environ, {"PATH": chroot_path}, clear=False), \
             mock.patch.object(deck_supervisor, "ANDROID_SYSTEM_BIN", fake_sys_bin), \
             mock.patch.object(deck_supervisor, "INPUT_BIN", failing_input), \
             mock.patch.object(deck_supervisor, "AM_BIN", fake_am), \
             mock.patch.object(deck_supervisor, "_spawn_daemon") as m_spawn:
            self._run_once(refusal_state2, shed_state2)

        self.assertEqual(m_spawn.call_count, 0)
        self.assertFalse(shed_state2["shed_ui"])
        key = "battery_shed_ui:%s keyevent 223" % failing_input
        self.assertIn(key, refusal_state2)
        self.assertIn("exit 127: binder service unavailable", refusal_state2[key])

    def test_kiosk_am_start_timeout_records_deduped_refusal_and_keeps_supervising(self):
        self._populate_procs(exclude_rels=("deck_server.py",), include_kiosk=False)
        self._set_capacity("80\n")
        refusal_state = {}
        shed_state = {}
        calls = []
        timeouts = []
        spawned = []

        def fake_call_timeout(cmd, **kwargs):
            calls.append(cmd)
            timeouts.append(kwargs.get("timeout"))
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            m = mock.MagicMock()
            m.pid = 9201
            return m

        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call_timeout):
            self._run_once(refusal_state, shed_state, now=2000.0)
            # Subsequent cycles with deck_server running still time out on am start
            self._populate_procs(include_kiosk=False)
            self._run_once(refusal_state, shed_state, now=2020.0)
            self._run_once(refusal_state, shed_state, now=2060.0)

        self.assertEqual(
            spawned,
            [["/usr/bin/python3", "-u", os.path.join(self.deck, "deck_server.py")]],
        )
        self.assertEqual(
            calls,
            [["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"]] * 3,
        )
        self.assertEqual(timeouts, [deck_supervisor.ANDROID_CMD_TIMEOUT] * 3)
        self.assertIn("kiosk", refusal_state)
        self.assertIn("timed out", refusal_state["kiosk"])

        with open(self.log_path, "r", encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        kiosk_refusals = [ln for ln in lines if "REFUSED /system/bin/am: kiosk launch failed:" in ln]
        self.assertEqual(
            len(kiosk_refusals),
            1,
            "kiosk timeout refusal must be deduplicated across cycles, got: %r" % lines,
        )

        # Once am start succeeds (after backoff window), the kiosk refusal state clears
        with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "call", return_value=0) as m_call:
            self._run_once(refusal_state, shed_state, now=2140.0)
        self.assertEqual(m_popen.call_count, 0)
        self.assertEqual(m_call.call_count, 1)
        self.assertNotIn("kiosk", refusal_state)


class TestDeckSupervisorSensorDaemon(unittest.TestCase):
    def setUp(self):
        deck_supervisor._TARGET_STATE.clear()
        deck_supervisor._TRACKED_CHILDREN.clear()
        self.addCleanup(deck_supervisor._TARGET_STATE.clear)
        self.addCleanup(deck_supervisor._TRACKED_CHILDREN.clear)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.uid = os.getuid()
        self.deck = os.path.join(self.tmpdir.name, "deck")
        self.log_dir = os.path.join(self.deck, "logs")
        self.log_path = os.path.join(self.log_dir, "deck.log")
        self.kmsg_path = os.path.join(self.tmpdir.name, "kmsg")
        self.proc_root = os.path.join(self.tmpdir.name, "proc")
        self.cap_path = os.path.join(self.tmpdir.name, "battery_capacity")
        self.input_devices = os.path.join(self.tmpdir.name, "input_devices")
        self.input_dev_dir = os.path.join(self.tmpdir.name, "dev_input")
        os.makedirs(self.input_dev_dir, mode=0o700)
        os.makedirs(self.log_dir, mode=0o700)
        os.chmod(self.deck, 0o700)
        os.chmod(self.log_dir, 0o700)
        os.makedirs(self.proc_root, mode=0o700)

        self.core_paths = [
            os.path.join(self.deck, rel) for rel in deck_supervisor.CORE_DAEMON_REL
        ]
        for path in self.core_paths:
            _make_script(path, 0o700, content="#!/usr/bin/env python3\n")
        self.sensor_script = os.path.join(self.deck, "sensor_daemon.py")
        _make_script(self.sensor_script, 0o700, content="#!/usr/bin/env python3\n")
        self.ble_script = os.path.join(self.deck, "ble_poll.sh")
        _make_script(self.ble_script, 0o700, content="#!/bin/sh\n")
        with open(self.cap_path, "w", encoding="utf-8") as fh:
            fh.write("80\n")

    def _write_input_devices(self, text):
        with open(self.input_devices, "w", encoding="utf-8") as fh:
            fh.write(text)

    def _make_event_node(self, name, mode=0o600):
        path = os.path.join(self.input_dev_dir, name)
        with open(path, "wb") as fh:
            fh.write(b"")
        os.chmod(path, mode)
        self.addCleanup(
            lambda p=path: os.chmod(p, 0o600) if os.path.exists(p) else None
        )
        return path

    def _populate_procs(self, include_sensor=False, exclude_rels=(), include_kiosk=True):
        for entry in list(os.listdir(self.proc_root)):
            pdir = os.path.join(self.proc_root, entry)
            for fn in os.listdir(pdir):
                os.unlink(os.path.join(pdir, fn))
            os.rmdir(pdir)
        procs = {}
        for idx, rel in enumerate(deck_supervisor.CORE_DAEMON_REL, start=100):
            if rel in exclude_rels:
                continue
            procs[str(idx)] = ["/usr/bin/python3", "-u", os.path.join(self.deck, rel)]
        procs["400"] = ["/system/bin/sh", self.ble_script]
        if include_sensor:
            procs["450"] = ["/usr/bin/python3", "-u", self.sensor_script]
        if include_kiosk:
            procs["500"] = [deck_supervisor.KIOSK_PKG]
        _make_fake_proc(self.proc_root, procs)

    def _run_once(
        self,
        refusal_state,
        shed_state=None,
        input_devices_path=None,
        input_dev_dir=None,
        enable_sensor_daemon=None,
        target_state=None,
    ):
        deck_supervisor.run_cycle(
            deck_dir=self.deck,
            log_path=self.log_path,
            kmsg_path=self.kmsg_path,
            proc_root=self.proc_root,
            expected_uid=self.uid,
            legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
            refusal_state=refusal_state,
            run_periodic=False,
            kiosk_wait=0,
            enable_wifi_motion_lab=False,
            battery_capacity_path=self.cap_path,
            shed_state={} if shed_state is None else shed_state,
            enable_sensor_daemon=enable_sensor_daemon,
            input_devices_path=(
                self.input_devices if input_devices_path is None else input_devices_path
            ),
            input_dev_dir=(
                self.input_dev_dir if input_dev_dir is None else input_dev_dir
            ),
            target_state=target_state,
        )

    def test_has_evdev_sensors_matching_and_non_matching(self):
        missing = os.path.join(self.tmpdir.name, "missing_input_devices")
        self.assertFalse(
            deck_supervisor.has_evdev_sensors(missing, input_dev_dir=self.input_dev_dir)
        )

        self._make_event_node("event1")
        self._write_input_devices(
            'I: Bus=0018 Vendor=0001 Product=0001 Version=0100\n'
            'N: Name="Goodix Capacitive TouchScreen"\n'
            'H: Handlers=event1\n\n'
        )
        self.assertFalse(
            deck_supervisor.has_evdev_sensors(
                self.input_devices, input_dev_dir=self.input_dev_dir
            )
        )

        # Matching name without an event* handler must not match
        self._write_input_devices(
            'N: Name="bmi160_accel"\n'
            'H: Handlers=mouse0\n\n'
        )
        self.assertFalse(
            deck_supervisor.has_evdev_sensors(
                self.input_devices, input_dev_dir=self.input_dev_dir
            )
        )

        # Matching name + event* handler with missing node under input_dev_dir must not match
        self._write_input_devices(
            'N: Name="bmi160_accel"\n'
            'H: Handlers=kbd event3\n\n'
        )
        self.assertFalse(
            deck_supervisor.has_evdev_sensors(
                self.input_devices, input_dev_dir=self.input_dev_dir
            )
        )

        self._make_event_node("event3")
        for pat in ("accel", "gyro", "light", "als", "magn", "compass", "prox", "prs"):
            self._write_input_devices(
                'N: Name="qcom-%s-sensor"\n'
                'H: Handlers=kbd event3\n\n' % pat.upper()
            )
            self.assertTrue(
                deck_supervisor.has_evdev_sensors(
                    self.input_devices, input_dev_dir=self.input_dev_dir
                ),
                "expected pattern %r to match" % pat,
            )

    def test_has_evdev_sensors_unreadable_and_multi_handler_fallback(self):
        # Unreadable event node must not match (non-root sandbox uid)
        if os.geteuid() != 0:
            self._make_event_node("event7", mode=0o000)
            self._write_input_devices(
                'N: Name="bmi160_accel"\n'
                'H: Handlers=event7\n\n'
            )
            self.assertFalse(
                deck_supervisor.has_evdev_sensors(
                    self.input_devices, input_dev_dir=self.input_dev_dir
                )
            )

        # Multiple event* handlers on one line: first missing/unreadable, second readable
        self._make_event_node("event8", mode=0o600)
        self._write_input_devices(
            'N: Name="bmi160_accel"\n'
            'H: Handlers=event7 event8\n\n'
        )
        self.assertTrue(
            deck_supervisor.has_evdev_sensors(
                self.input_devices, input_dev_dir=self.input_dev_dir
            )
        )

        # First sensor entry has missing node; second sensor entry has readable node
        self._write_input_devices(
            'N: Name="bmi160_accel"\n'
            'H: Handlers=event99\n\n'
            'N: Name="stk3x1x_prox"\n'
            'H: Handlers=event8\n\n'
        )
        self.assertTrue(
            deck_supervisor.has_evdev_sensors(
                self.input_devices, input_dev_dir=self.input_dev_dir
            )
        )

    def test_missing_event_node_prevents_sensor_daemon_launch(self):
        self._write_input_devices(
            'N: Name="bmi160-accelerometer"\n'
            'H: Handlers=event9\n\n'
        )
        self._populate_procs(include_sensor=False)
        refusal_state = {}
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DECK_ENABLE_SENSOR_DAEMON", None)
            with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen:
                self._run_once(refusal_state)
        self.assertEqual(m_popen.call_count, 0)

    def test_sensor_present_launches_and_recovers_after_crash(self):
        self._make_event_node("event2")
        self._write_input_devices(
            'N: Name="bmi160-accelerometer"\n'
            'H: Handlers=event2\n\n'
        )
        self._populate_procs(include_sensor=False)
        refusal_state = {}
        spawned = []

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            m = mock.MagicMock()
            m.pid = 6100 + len(spawned)
            return m

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DECK_ENABLE_SENSOR_DAEMON", None)
            with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen), \
                 mock.patch.object(deck_supervisor.subprocess, "call") as m_call:
                self._run_once(refusal_state)

        self.assertEqual(spawned, [["/usr/bin/python3", "-u", self.sensor_script]])
        self.assertEqual(m_call.call_count, 0)
        with open(self.log_path, "r", encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        relaunch_lines = [ln for ln in lines if "relaunched %s" % self.sensor_script in ln]
        self.assertEqual(len(relaunch_lines), 1)

        # Steady state while running: 0 spawns
        self._populate_procs(include_sensor=True)
        spawned.clear()
        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen):
            self._run_once(refusal_state)
        self.assertEqual(spawned, [])

        # Crash recovery: sensor_daemon disappears from /proc -> relaunched again
        self._populate_procs(include_sensor=False)
        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen):
            self._run_once(refusal_state)
        self.assertEqual(spawned, [["/usr/bin/python3", "-u", self.sensor_script]])

    def test_sensor_absent_spawns_zero_and_deduplicates_skip_log(self):
        self._populate_procs(include_sensor=False)
        refusal_state = {}
        missing_path = os.path.join(self.tmpdir.name, "no_input_devices")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DECK_ENABLE_SENSOR_DAEMON", None)
            with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
                 mock.patch.object(deck_supervisor.subprocess, "call") as m_call:
                for _ in range(5):
                    self._run_once(refusal_state, input_devices_path=missing_path)

        self.assertEqual(m_popen.call_count, 0)
        self.assertEqual(m_call.call_count, 0)
        with open(self.log_path, "r", encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        sensor_refusals = [ln for ln in lines if "REFUSED" in ln and "sensor_daemon.py" in ln]
        self.assertEqual(
            len(sensor_refusals),
            1,
            "expected at most 1 deduplicated skip line, got: %r" % lines,
        )

    def test_opt_in_env_and_trusted_flag_override_and_untrusted_rejected(self):
        self._write_input_devices('N: Name="Power Button"\nH: Handlers=event0\n\n')
        self._populate_procs(include_sensor=False)
        spawned = []

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            m = mock.MagicMock()
            m.pid = 6200 + len(spawned)
            return m

        # 1. Untrusted world-writable flag file is ignored
        flag_path = os.path.join(self.deck, ".enable_sensor_daemon")
        _make_script(flag_path, 0o777, content="1\n")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DECK_ENABLE_SENSOR_DAEMON", None)
            with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen):
                self._run_once({}, target_state={})
        self.assertEqual(spawned, [])

        # 2. Trusted 0600 flag file enables launch even without hardware sensors
        os.chmod(flag_path, 0o600)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DECK_ENABLE_SENSOR_DAEMON", None)
            with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen):
                self._run_once({}, target_state={})
        self.assertEqual(spawned, [["/usr/bin/python3", "-u", self.sensor_script]])
        os.unlink(flag_path)

        # 3. DECK_ENABLE_SENSOR_DAEMON=1 enables launch; untrusted sensor_daemon.py is refused
        spawned.clear()
        os.chmod(self.sensor_script, 0o777)
        with mock.patch.dict(os.environ, {"DECK_ENABLE_SENSOR_DAEMON": "1"}), \
             mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen):
            self._run_once({}, target_state={})
        self.assertEqual(spawned, [])
        os.chmod(self.sensor_script, 0o700)

        with mock.patch.dict(os.environ, {"DECK_ENABLE_SENSOR_DAEMON": "1"}), \
             mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen):
            self._run_once({}, target_state={})
        self.assertEqual(spawned, [["/usr/bin/python3", "-u", self.sensor_script]])

        # 4. DECK_ENABLE_SENSOR_DAEMON=0 disables launch even when hardware sensors exist
        self._make_event_node("event4")
        self._write_input_devices('N: Name="als_light"\nH: Handlers=event4\n\n')
        spawned.clear()
        with mock.patch.dict(os.environ, {"DECK_ENABLE_SENSOR_DAEMON": "0"}), \
             mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen):
            self._run_once({}, target_state={})
        self.assertEqual(spawned, [])

    def test_battery_shedding_sigterms_sensor_daemon_and_restores_at_22(self):
        self.assertIn("sensor_daemon.py", deck_supervisor.SHED_DAEMON_REL)
        self._make_event_node("event5")
        self._write_input_devices('N: Name="stk3x1x_prox"\nH: Handlers=event5\n\n')
        self._populate_procs(include_sensor=True)
        with open(self.cap_path, "w", encoding="utf-8") as fh:
            fh.write("7\n")

        refusal_state = {}
        shed_state = {}
        killed = []

        def fake_kill(pid, sig):
            killed.append((pid, sig))

        with mock.patch.object(deck_supervisor.os, "kill", side_effect=fake_kill), \
             mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
             mock.patch.object(deck_supervisor.subprocess, "call", return_value=0):
            self._run_once(refusal_state, shed_state=shed_state)

        self.assertTrue(shed_state["shed_daemons"])
        self.assertIn((450, signal.SIGTERM), killed)
        self.assertEqual(m_popen.call_count, 0)

        # While shed (7% and 21%), sensor_daemon.py is not relaunched
        self._populate_procs(
            include_sensor=False,
            exclude_rels=deck_supervisor.SHED_DAEMON_REL,
            include_kiosk=False,
        )
        for cap_val in ("7\n", "21\n"):
            with open(self.cap_path, "w", encoding="utf-8") as fh:
                fh.write(cap_val)
            with mock.patch.object(deck_supervisor.subprocess, "Popen") as m_popen, \
                 mock.patch.object(deck_supervisor.subprocess, "call") as m_call:
                self._run_once(refusal_state, shed_state=shed_state)
            self.assertEqual(m_popen.call_count, 0)
            self.assertEqual(m_call.call_count, 0)

        # At 22%, sensor_daemon.py is restored
        with open(self.cap_path, "w", encoding="utf-8") as fh:
            fh.write("22\n")
        spawned = []

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            m = mock.MagicMock()
            m.pid = 6300 + len(spawned)
            return m

        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(deck_supervisor.subprocess, "call", return_value=0):
            self._run_once(refusal_state, shed_state=shed_state)

        self.assertFalse(shed_state["shed_daemons"])
        self.assertIn(["/usr/bin/python3", "-u", self.sensor_script], spawned)


class TestDeckSupervisorHardening(unittest.TestCase):
    def setUp(self):
        deck_supervisor._TARGET_STATE.clear()
        deck_supervisor._TRACKED_CHILDREN.clear()
        self.addCleanup(deck_supervisor._TARGET_STATE.clear)
        self.addCleanup(deck_supervisor._TRACKED_CHILDREN.clear)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.uid = os.getuid()
        self.deck = os.path.join(self.tmpdir.name, "deck")
        self.log_dir = os.path.join(self.deck, "logs")
        self.log_path = os.path.join(self.log_dir, "deck.log")
        self.health_path = os.path.join(self.log_dir, "supervisor-health.json")
        self.kmsg_path = os.path.join(self.tmpdir.name, "kmsg")
        with open(self.kmsg_path, "w", encoding="utf-8"):
            pass
        self.proc_root = os.path.join(self.tmpdir.name, "proc")
        self.cap_path = os.path.join(self.tmpdir.name, "battery_capacity")
        os.makedirs(self.log_dir, mode=0o700)
        os.chmod(self.deck, 0o700)
        os.chmod(self.log_dir, 0o700)
        os.makedirs(self.proc_root, mode=0o700)
        with open(self.cap_path, "w", encoding="utf-8") as fh:
            fh.write("80\n")

        self.server_script = os.path.join(self.deck, "deck_server.py")
        self.worker_script = os.path.join(self.deck, "rf_collector.py")
        _make_script(self.server_script, 0o700, content="#!/usr/bin/env python3\n")
        _make_script(self.worker_script, 0o700, content="#!/usr/bin/env python3\n")

    def _set_procs(self, procs):
        for entry in list(os.listdir(self.proc_root)):
            pdir = os.path.join(self.proc_root, entry)
            for fn in os.listdir(pdir):
                os.unlink(os.path.join(pdir, fn))
            os.rmdir(pdir)
        _make_fake_proc(self.proc_root, procs)

    def _run(
        self,
        now,
        daemons=None,
        target_state=None,
        refusal_state=None,
        tracked_children=None,
        health_state_path=None,
        server_probe=None,
        probe_fail_threshold=3,
        run_periodic=False,
    ):
        deck_supervisor.run_cycle(
            deck_dir=self.deck,
            daemons=[self.worker_script] if daemons is None else daemons,
            log_path=self.log_path,
            kmsg_path=self.kmsg_path,
            proc_root=self.proc_root,
            expected_uid=self.uid,
            legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
            refusal_state={} if refusal_state is None else refusal_state,
            now=now,
            run_periodic=run_periodic,
            kiosk_wait=0,
            enable_wifi_motion_lab=False,
            battery_capacity_path=self.cap_path,
            shed_state={},
            enable_sensor_daemon=False,
            target_state=target_state,
            tracked_children=tracked_children,
            health_state_path=self.health_path if health_state_path is None else health_state_path,
            server_probe=server_probe,
            probe_fail_threshold=probe_fail_threshold,
        )

    def test_daemon_crash_loop_exponential_backoff_caps_states_and_recovery(self):
        self._set_procs({"500": [deck_supervisor.KIOSK_PKG]})
        target_state = {}
        refusal_state = {}
        tracked_children = []
        spawned_at = []

        def fake_popen(cmd, **kwargs):
            m = mock.MagicMock()
            m.pid = 3000 + len(spawned_at)
            m.poll.return_value = 1
            spawned_at.append(cmd)
            return m

        expected_steps = [
            # (failure_num, expected_delay, expected_status)
            (1, 20.0, "RETRYING"),
            (2, 40.0, "RETRYING"),
            (3, 80.0, "DEGRADED"),
            (4, 160.0, "DEGRADED"),
            (5, 300.0, "DEGRADED"),
            (6, 300.0, "HUNG"),
            (7, 300.0, "HUNG"),
        ]

        t = 1000.0
        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen):
            for idx, (fail_num, exp_delay, exp_status) in enumerate(expected_steps, start=1):
                # Launch attempt at timestamp t
                self._run(
                    now=t,
                    target_state=target_state,
                    refusal_state=refusal_state,
                    tracked_children=tracked_children,
                )
                self.assertEqual(len(spawned_at), idx)

                # Next cycle (+20s): daemon is still absent -> records crash failure & enters backoff
                t += 20.0
                self._run(
                    now=t,
                    target_state=target_state,
                    refusal_state=refusal_state,
                    tracked_children=tracked_children,
                )
                self.assertEqual(len(spawned_at), idx, "must not respawn immediately on crash detection")
                entry = target_state[self.worker_script]
                self.assertEqual(entry["failures"], fail_num)
                self.assertEqual(entry["backoff_secs"], exp_delay)
                self.assertEqual(entry["status"], exp_status)
                self.assertEqual(entry["next_retry_at"], t + exp_delay)

                # Mid-backoff cycle must skip launch
                self._run(
                    now=t + exp_delay - 1.0,
                    target_state=target_state,
                    refusal_state=refusal_state,
                    tracked_children=tracked_children,
                )
                self.assertEqual(len(spawned_at), idx, "must skip spawn while in backoff")

                # Advance to retry timestamp for next iteration
                t += exp_delay

            # Recovery: daemon stays alive in /proc -> resets to HEALTHY
            self._set_procs(
                {
                    "200": ["/usr/bin/python3", "-u", self.worker_script],
                    "500": [deck_supervisor.KIOSK_PKG],
                }
            )
            self._run(
                now=t,
                target_state=target_state,
                refusal_state=refusal_state,
                tracked_children=tracked_children,
            )

        entry = target_state[self.worker_script]
        self.assertEqual(entry["status"], "HEALTHY")
        self.assertEqual(entry["failures"], 0)
        self.assertEqual(entry["backoff_secs"], 0.0)
        self.assertEqual(entry["next_retry_at"], 0.0)
        with open(self.log_path, "r", encoding="utf-8") as fh:
            log_text = fh.read()
        self.assertIn("health HEALTHY->RETRYING", log_text)
        self.assertIn("health RETRYING->DEGRADED", log_text)
        self.assertIn("health DEGRADED->HUNG", log_text)
        self.assertIn("health HUNG->HEALTHY", log_text)

    def test_supervisor_health_file_atomic_persistence_and_trust_checks(self):
        self._set_procs(
            {
                "200": ["/usr/bin/python3", "-u", self.worker_script],
                "500": [deck_supervisor.KIOSK_PKG],
            }
        )
        target_state = {}
        self._run(now=1765000000.0, target_state=target_state)

        self.assertTrue(os.path.isfile(self.health_path))
        st = os.lstat(self.health_path)
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
        leftovers = [f for f in os.listdir(self.log_dir) if ".tmp." in f]
        self.assertEqual(leftovers, [])

        with open(self.health_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(data["status"], "HEALTHY")
        self.assertIn(self.worker_script, data["targets"])
        self.assertEqual(data["targets"][self.worker_script]["status"], "HEALTHY")
        self.assertEqual(data["targets"]["kiosk"]["status"], "HEALTHY")

        # Symlink target must be refused without touching decoy
        decoy = os.path.join(self.tmpdir.name, "decoy.json")
        with open(decoy, "w", encoding="utf-8") as fh:
            fh.write("untouched\n")
        sym_health = os.path.join(self.log_dir, "sym-health.json")
        os.symlink(decoy, sym_health)
        ok = deck_supervisor.write_supervisor_health(
            target_state,
            health_path=sym_health,
            expected_uid=self.uid,
            kmsg_path=self.kmsg_path,
        )
        self.assertFalse(ok)
        with open(decoy, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "untouched\n")

        # World-writable parent dir must be refused
        bad_dir = os.path.join(self.tmpdir.name, "bad_dir")
        os.makedirs(bad_dir, mode=0o777)
        os.chmod(bad_dir, 0o777)
        ok = deck_supervisor.write_supervisor_health(
            target_state,
            health_path=os.path.join(bad_dir, "health.json"),
            expected_uid=self.uid,
            kmsg_path=self.kmsg_path,
        )
        self.assertFalse(ok)
        self.assertFalse(os.path.exists(os.path.join(bad_dir, "health.json")))

    def test_spawned_children_retained_and_reaped_without_zombies(self):
        tracked_children = []
        proc = deck_supervisor._spawn_daemon(
            [sys.executable, "-c", "import sys; sys.exit(0)"],
            log_path=self.log_path,
            kmsg_path=self.kmsg_path,
            expected_uid=self.uid,
            tracked_children=tracked_children,
        )
        child_pid = proc.pid
        self.assertEqual(len(tracked_children), 1)
        self.assertIs(tracked_children[0], proc)

        # Wait briefly until the short-lived child exits (without reaping it ourselves)
        deadline = time.monotonic() + 3.0
        reaped = []
        while time.monotonic() < deadline:
            reaped = deck_supervisor.reap_children(tracked_children)
            if child_pid in reaped:
                break
            time.sleep(0.02)

        self.assertIn(child_pid, reaped)
        self.assertEqual(tracked_children, [])
        # Confirm child is completely reaped (not a zombie)
        with self.assertRaises(ChildProcessError):
            os.waitpid(child_pid, os.WNOHANG)

    def test_probe_deck_server_real_http_server_and_failure_modes(self):
        mode = {"status": 200, "delay": 0.0}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if mode["delay"] > 0:
                    time.sleep(mode["delay"])
                try:
                    self.send_response(mode["status"])
                    self.end_headers()
                    self.wfile.write(b'{"version":"1"}')
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, format, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        url = "http://127.0.0.1:%d/api/version" % port

        with mock.patch.object(deck_supervisor, "_read_deck_token", return_value=""):
            ok, err = deck_supervisor.probe_deck_server(url=url, timeout=1.0)
            self.assertTrue(ok, err)

            mode["status"] = 401
            ok, err = deck_supervisor.probe_deck_server(url=url, timeout=1.0)
            self.assertTrue(ok, err)

            mode["status"] = 500
            ok, err = deck_supervisor.probe_deck_server(url=url, timeout=1.0)
            self.assertFalse(ok)
            self.assertIn("500", err)

            mode["status"] = 200
            mode["delay"] = 0.4
            ok, err = deck_supervisor.probe_deck_server(url=url, timeout=0.05)
            self.assertFalse(ok)
            self.assertTrue(err)

    def test_wedged_deck_server_consecutive_probe_failures_terminate_and_backoff_restart(self):
        self._set_procs(
            {
                "100": ["/usr/bin/python3", "-u", self.server_script],
                "500": [deck_supervisor.KIOSK_PKG],
            }
        )
        target_state = {}
        refusal_state = {}
        tracked_children = []
        killed = []
        spawned = []
        probe_state = {"ok": False, "err": "timed out"}

        def fake_probe():
            return probe_state["ok"], probe_state["err"]

        def fake_kill(pid, sig):
            killed.append((pid, sig))

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            m = mock.MagicMock()
            m.pid = 4100 + len(spawned)
            m.poll.return_value = None
            return m

        with mock.patch.object(deck_supervisor.os, "kill", side_effect=fake_kill), \
             mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen):
            # Probes 1 and 2 fail: below threshold (3), no kill yet
            self._run(
                now=1000.0,
                daemons=[self.server_script],
                target_state=target_state,
                refusal_state=refusal_state,
                tracked_children=tracked_children,
                server_probe=fake_probe,
                probe_fail_threshold=3,
            )
            self._run(
                now=1020.0,
                daemons=[self.server_script],
                target_state=target_state,
                refusal_state=refusal_state,
                tracked_children=tracked_children,
                server_probe=fake_probe,
                probe_fail_threshold=3,
            )
            self.assertEqual(killed, [])
            self.assertEqual(spawned, [])
            self.assertEqual(target_state[self.server_script]["probe_failures"], 2)

            # Probe 3 fails: hits threshold -> SIGTERM pid 100 and enters backoff
            self._run(
                now=1040.0,
                daemons=[self.server_script],
                target_state=target_state,
                refusal_state=refusal_state,
                tracked_children=tracked_children,
                server_probe=fake_probe,
                probe_fail_threshold=3,
            )
            self.assertEqual(killed, [(100, signal.SIGTERM)])
            self.assertEqual(spawned, [])
            self.assertEqual(target_state[self.server_script]["status"], "RETRYING")
            self.assertEqual(target_state[self.server_script]["failures"], 1)
            self.assertEqual(target_state[self.server_script]["next_retry_at"], 1060.0)

            # Process exited after SIGTERM; mid-backoff (1050s) does not restart yet
            self._set_procs({"500": [deck_supervisor.KIOSK_PKG]})
            self._run(
                now=1050.0,
                daemons=[self.server_script],
                target_state=target_state,
                refusal_state=refusal_state,
                tracked_children=tracked_children,
                server_probe=fake_probe,
                probe_fail_threshold=3,
            )
            self.assertEqual(spawned, [])

            # Once backoff expires (1060s), supervisor relaunches deck_server.py
            self._run(
                now=1060.0,
                daemons=[self.server_script],
                target_state=target_state,
                refusal_state=refusal_state,
                tracked_children=tracked_children,
                server_probe=fake_probe,
                probe_fail_threshold=3,
            )
            self.assertEqual(spawned, [["/usr/bin/python3", "-u", self.server_script]])

            # New process responds to HTTP probe -> resets to HEALTHY
            probe_state["ok"] = True
            probe_state["err"] = ""
            self._set_procs(
                {
                    "4101": ["/usr/bin/python3", "-u", self.server_script],
                    "500": [deck_supervisor.KIOSK_PKG],
                }
            )
            self._run(
                now=1080.0,
                daemons=[self.server_script],
                target_state=target_state,
                refusal_state=refusal_state,
                tracked_children=tracked_children,
                server_probe=fake_probe,
                probe_fail_threshold=3,
            )
            self.assertEqual(target_state[self.server_script]["status"], "HEALTHY")
            self.assertEqual(target_state[self.server_script]["failures"], 0)
            self.assertEqual(target_state[self.server_script]["probe_failures"], 0)

    def test_async_periodic_sntp_and_daily_export_do_not_block_run_cycle(self):
        self._set_procs(
            {
                "200": ["/usr/bin/python3", "-u", self.worker_script],
                "500": [deck_supervisor.KIOSK_PKG],
            }
        )
        sntp_started = threading.Event()
        export_started = threading.Event()
        release = threading.Event()
        sntp_calls = []
        export_calls = []

        def slow_sntp(log_fn=None):
            sntp_calls.append(1)
            sntp_started.set()
            release.wait(timeout=5.0)
            return True

        def slow_export():
            export_calls.append(1)
            export_started.set()
            release.wait(timeout=5.0)
            return True

        midnight_ts = time.mktime((2026, 12, 18, 0, 3, 0, 0, 0, -1))
        self.addCleanup(release.set)
        self.addCleanup(deck_supervisor.wait_periodic_jobs, 2.0)

        with mock.patch.object(deck_supervisor, "last_sntp", 0.0), \
             mock.patch.object(deck_supervisor, "last_export_day", None), \
             mock.patch.object(deck_supervisor, "last_export_attempt", None), \
             mock.patch.object(deck_supervisor, "sntp", side_effect=slow_sntp), \
             mock.patch.object(deck_supervisor, "daily_export", side_effect=slow_export):
            t0 = time.monotonic()
            self._run(now=midnight_ts, target_state={}, run_periodic=True)
            # Second cycle while both workers are still blocked: must not block or spawn duplicates
            self._run(now=midnight_ts + 2000.0, target_state={}, run_periodic=True)
            elapsed = time.monotonic() - t0

            self.assertLess(elapsed, 1.0, "run_cycle must not block on slow sntp/daily_export")
            self.assertTrue(sntp_started.wait(timeout=2.0))
            self.assertTrue(export_started.wait(timeout=2.0))
            self.assertEqual(len(sntp_calls), 1, "at most one sntp worker may run at a time")
            self.assertEqual(len(export_calls), 1, "at most one daily_export worker may run at a time")

            release.set()
            self.assertTrue(deck_supervisor.wait_periodic_jobs(timeout=2.0))
            self.assertEqual(deck_supervisor.last_export_day, "20261218")

    def test_maybe_daily_export_respects_injected_now_timestamp(self):
        noon_ts = time.mktime((2026, 12, 19, 12, 30, 0, 0, 0, -1))
        midnight_ts = time.mktime((2026, 12, 20, 0, 4, 0, 0, 0, -1))

        with mock.patch.object(deck_supervisor, "last_export_day", None), \
             mock.patch.object(deck_supervisor, "last_export_attempt", None), \
             mock.patch.object(deck_supervisor, "daily_export", return_value=True) as m_exp:
            # 12:30 local time is outside the 00:00-00:10 window
            self.assertFalse(deck_supervisor.maybe_daily_export(now=noon_ts))
            self.assertEqual(m_exp.call_count, 0)
            self.assertIsNone(deck_supervisor.last_export_day)

            # 00:04 local time on 2026-12-20 triggers export and records that injected date
            self.assertTrue(deck_supervisor.maybe_daily_export(now=midnight_ts))
            self.assertEqual(m_exp.call_count, 1)
            self.assertEqual(deck_supervisor.last_export_day, "20261220")

    def test_kiosk_nonzero_exit_and_missing_post_launch_pid_trigger_backoff(self):
        self._set_procs({"200": ["/usr/bin/python3", "-u", self.worker_script]})
        target_state = {}
        refusal_state = {}
        seen_paths = []
        rc_box = {"rc": 127}

        def fake_call(cmd, **kwargs):
            seen_paths.append(kwargs.get("env", {}).get("PATH", ""))
            return rc_box["rc"]

        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=False), \
             mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call):
            # Failure 1: non-zero exit records failure & enters 20s backoff
            self._run(now=5000.0, target_state=target_state, refusal_state=refusal_state)
            self.assertEqual(len(seen_paths), 1)
            self.assertEqual(seen_paths[0].split(os.pathsep)[0], "/system/bin")
            self.assertEqual(target_state["kiosk"]["failures"], 1)
            self.assertEqual(target_state["kiosk"]["status"], "RETRYING")
            self.assertEqual(target_state["kiosk"]["next_retry_at"], 5020.0)

            # Mid-backoff (5010s): must skip am start
            self._run(now=5010.0, target_state=target_state, refusal_state=refusal_state)
            self.assertEqual(len(seen_paths), 1)

            # At 5020s: am returns 0, but kiosk PID is still missing -> failure #2 & 40s backoff
            rc_box["rc"] = 0
            self._run(now=5020.0, target_state=target_state, refusal_state=refusal_state)
            self.assertEqual(len(seen_paths), 2)
            self.assertEqual(target_state["kiosk"]["failures"], 2)
            self.assertIn("pid missing", target_state["kiosk"]["last_error"])
            self.assertEqual(target_state["kiosk"]["next_retry_at"], 5060.0)

            # Mid-backoff (5040s): skipped
            self._run(now=5040.0, target_state=target_state, refusal_state=refusal_state)
            self.assertEqual(len(seen_paths), 2)

            # Kiosk appears in /proc -> recovers to HEALTHY
            self._set_procs(
                {
                    "200": ["/usr/bin/python3", "-u", self.worker_script],
                    "500": [deck_supervisor.KIOSK_PKG],
                }
            )
            self._run(now=5050.0, target_state=target_state, refusal_state=refusal_state)
            self.assertEqual(target_state["kiosk"]["status"], "HEALTHY")
            self.assertEqual(target_state["kiosk"]["failures"], 0)


if __name__ == "__main__":
    unittest.main()
