import errno
import os
import signal
import stat
import subprocess
import sys
import tempfile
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

        self.assertIn("/root/deck/deck_supervisor.py", boot_99)
        self.assertNotIn("deck_watchdog.sh", boot_99)
        self.assertNotIn('_s2_launch_py "deck_supervisor"', stage2)


class TestDeckSupervisorLockfile(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="deck_sup_lock_")
        self.addCleanup(self.tmpdir.cleanup)
        self.uid = os.getuid()
        self.deck = os.path.join(self.tmpdir.name, "deck")
        os.makedirs(self.deck, mode=0o700)
        os.chmod(self.deck, 0o700)
        self.run_dir = os.path.join(self.deck, "run")
        self.lock_path = os.path.join(self.run_dir, "deck_supervisor.lock")
        self.log_path = os.path.join(self.deck, "logs", "deck.log")
        self.kmsg_path = os.path.join(self.tmpdir.name, "kmsg")
        self.procs = []

    def tearDown(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def _wait_for_pid_file(self, path, expected_pid, timeout=5.0):
        deadline = time.monotonic() + timeout
        expected = "%d\n" % expected_pid
        while time.monotonic() < deadline:
            if os.path.exists(path):
                with open(path, "r", encoding="ascii") as fh:
                    if fh.read() == expected:
                        return True
            time.sleep(0.05)
        return False

    def _spawn_lock_holder(self, lock_path):
        code = (
            "import os, sys, time; "
            f"sys.path.insert(0, {DECK_DIR!r}); "
            "import deck_supervisor; "
            f"fd = deck_supervisor.acquire_supervisor_lock({lock_path!r}, expected_uid={self.uid}); "
            "assert fd is not None; "
            "time.sleep(30)"
        )
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c", code],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.procs.append(proc)
        return proc

    def test_acquire_creates_0700_dir_0600_lock_writes_pid_and_is_cloexec(self):
        fd = deck_supervisor.acquire_supervisor_lock(
            lock_path=self.lock_path, expected_uid=self.uid
        )
        self.assertIsNotNone(fd)
        try:
            self.assertEqual(stat.S_IMODE(os.lstat(self.run_dir).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(self.lock_path).st_mode), 0o600)
            self.assertFalse(os.get_inheritable(fd), "lock FD must be non-inheritable (O_CLOEXEC)")
            with open(self.lock_path, "r", encoding="ascii") as fh:
                self.assertEqual(fh.read(), "%d\n" % os.getpid())
        finally:
            os.close(fd)

    def test_env_override_deck_supervisor_lock_path(self):
        env_lock = os.path.join(self.deck, "custom_run", "sup.lock")
        with mock.patch.dict(os.environ, {"DECK_SUPERVISOR_LOCK_PATH": env_lock}):
            fd = deck_supervisor.acquire_supervisor_lock(expected_uid=self.uid)
        self.assertIsNotNone(fd)
        try:
            self.assertTrue(os.path.isfile(env_lock))
            with open(env_lock, "r", encoding="ascii") as fh:
                self.assertEqual(fh.read(), "%d\n" % os.getpid())
        finally:
            os.close(fd)

    def test_contention_returns_none_and_main_exits_cleanly_without_truncating_pid(self):
        holder = self._spawn_lock_holder(self.lock_path)
        self.assertTrue(
            self._wait_for_pid_file(self.lock_path, holder.pid),
            "Holder did not write PID to lockfile",
        )

        # In-process contention returns None
        self.assertIsNone(
            deck_supervisor.acquire_supervisor_lock(
                lock_path=self.lock_path, expected_uid=self.uid
            )
        )

        # Separate supervisor process exits 0 cleanly and logs contention
        env = os.environ.copy()
        env["DECK_DIR"] = self.deck
        env["DECK_LOG_FILE"] = self.log_path
        env["DECK_KMSG"] = self.kmsg_path
        env["DECK_EXPECTED_UID"] = str(self.uid)
        env["DECK_SUPERVISOR_LOCK_PATH"] = self.lock_path
        second = subprocess.run(
            [sys.executable, "-u", os.path.join(DECK_DIR, "deck_supervisor.py")],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIsNone(holder.poll(), "Holder process should still be running")

        # Holder PID must remain intact (not truncated)
        with open(self.lock_path, "r", encoding="ascii") as fh:
            self.assertEqual(fh.read(), "%d\n" % holder.pid)
        with open(self.log_path, "r", encoding="utf-8") as fh:
            self.assertIn("already running", fh.read())

    def test_refuses_symlinked_lockfile_and_preserves_target(self):
        os.makedirs(self.run_dir, mode=0o700)
        os.chmod(self.run_dir, 0o700)
        canary = os.path.join(self.tmpdir.name, "canary.txt")
        with open(canary, "w", encoding="utf-8") as fh:
            fh.write("DO-NOT-CLOBBER\n")
        os.symlink(canary, self.lock_path)

        with self.assertRaises(OSError) as ctx:
            deck_supervisor.acquire_supervisor_lock(
                lock_path=self.lock_path, expected_uid=self.uid
            )
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        with open(canary, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "DO-NOT-CLOBBER\n")

        # Dangling symlink is also refused without creating target
        dangling_target = os.path.join(self.tmpdir.name, "dangling_target")
        dangling_link = os.path.join(self.run_dir, "dangling.lock")
        os.symlink(dangling_target, dangling_link)
        with self.assertRaises(OSError) as ctx2:
            deck_supervisor.acquire_supervisor_lock(
                lock_path=dangling_link, expected_uid=self.uid
            )
        self.assertEqual(ctx2.exception.errno, errno.ELOOP)
        self.assertFalse(os.path.exists(dangling_target))

    def test_refuses_untrusted_parent_dir_and_wrong_uid_and_world_writable_lock(self):
        # Symlinked parent directory
        os.makedirs(self.run_dir, mode=0o700)
        os.chmod(self.run_dir, 0o700)
        sym_run = os.path.join(self.deck, "sym_run")
        os.symlink(self.run_dir, sym_run)
        with self.assertRaises(OSError) as ctx:
            deck_supervisor.acquire_supervisor_lock(
                lock_path=os.path.join(sym_run, "deck_supervisor.lock"),
                expected_uid=self.uid,
            )
        self.assertIn("symlink", str(ctx.exception))

        # World-writable parent directory
        os.chmod(self.run_dir, 0o777)
        with self.assertRaises(OSError) as ctx2:
            deck_supervisor.acquire_supervisor_lock(
                lock_path=self.lock_path, expected_uid=self.uid
            )
        self.assertIn("group/world-writable", str(ctx2.exception))
        os.chmod(self.run_dir, 0o700)

        # World-writable existing lockfile
        with open(self.lock_path, "w", encoding="ascii") as fh:
            fh.write("12345\n")
        os.chmod(self.lock_path, 0o666)
        with self.assertRaises(OSError) as ctx3:
            deck_supervisor.acquire_supervisor_lock(
                lock_path=self.lock_path, expected_uid=self.uid
            )
        self.assertIn("group/world-writable", str(ctx3.exception))
        os.chmod(self.lock_path, 0o600)

        # Wrong UID fails closed (when non-root)
        if self.uid != 0:
            with self.assertRaises(OSError) as ctx4:
                deck_supervisor.acquire_supervisor_lock(
                    lock_path=self.lock_path, expected_uid=0
                )
            self.assertIn("expected 0", str(ctx4.exception))

        # main() fails closed (exits non-zero) on untrusted lock path
        os.chmod(self.run_dir, 0o777)
        env = os.environ.copy()
        env["DECK_DIR"] = self.deck
        env["DECK_LOG_FILE"] = self.log_path
        env["DECK_KMSG"] = self.kmsg_path
        env["DECK_EXPECTED_UID"] = str(self.uid)
        env["DECK_SUPERVISOR_LOCK_PATH"] = self.lock_path
        res = subprocess.run(
            [sys.executable, "-u", os.path.join(DECK_DIR, "deck_supervisor.py")],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        os.chmod(self.run_dir, 0o700)
        self.assertNotEqual(res.returncode, 0)

    def test_lock_released_after_holder_exits_or_sigkill(self):
        holder = self._spawn_lock_holder(self.lock_path)
        self.assertTrue(self._wait_for_pid_file(self.lock_path, holder.pid))

        os.kill(holder.pid, signal.SIGKILL)
        holder.wait(timeout=5)

        fd = deck_supervisor.acquire_supervisor_lock(
            lock_path=self.lock_path, expected_uid=self.uid
        )
        self.assertIsNotNone(fd, "Lock should be acquirable after holder SIGKILL")
        try:
            with open(self.lock_path, "r", encoding="ascii") as fh:
                self.assertEqual(fh.read(), "%d\n" % os.getpid())
        finally:
            os.close(fd)


if __name__ == "__main__":
    unittest.main()
