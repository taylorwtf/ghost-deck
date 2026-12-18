#!/usr/bin/env python3
"""Unit tests for deck/deck_supervisor.py trust guards, /proc/*/cmdline wrapper
immunity, 11-daemon supervision, legacy ble_poll.sh refusal, and repo invariants.
"""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_supervisor  # noqa: E402


EXPECTED_ELEVEN_DAEMONS = [
    "/root/deck/deck_server.py",
    "/root/deck/rf_collector.py",
    "/root/deck/rf_watchdog.py",
    "/root/deck/lte/lte_watch.py",
    "/root/deck/lte_decode.py",
    "/root/deck/usb_pull.py",
    "/root/deck/talk_ptt.py",
    "/root/deck/modem_log.py",
    "/root/deck/gnss_log.py",
    "/root/deck/sensor_daemon.py",
    "/root/deck/rndis_keep.py",
]


class TestDeckSupervisorTrust(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="deck_sup_test_")
        self.uid = os.getuid()
        self.good_dir = os.path.join(self.tmpdir, "good_deck")
        os.makedirs(self.good_dir, mode=0o700)
        os.chmod(self.good_dir, 0o700)

        self.good_script = os.path.join(self.good_dir, "ble_poll.sh")
        with open(self.good_script, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho ok\n")
        os.chmod(self.good_script, 0o700)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_eleven_daemons_and_log_path_constants(self):
        self.assertEqual(deck_supervisor.DAEMONS, EXPECTED_ELEVEN_DAEMONS)
        self.assertEqual(len(deck_supervisor.DAEMONS), 11)
        self.assertEqual(deck_supervisor.LOG_DIR, "/root/deck/logs")
        self.assertEqual(deck_supervisor.LOG, "/root/deck/logs/deck.log")
        self.assertNotIn("/data/local/deck.log", deck_supervisor.LOG)

    def test_valid_0700_script_in_0700_dir_passes(self):
        ok, err = deck_supervisor.verify_trusted_script(self.good_script, expected_uid=self.uid)
        self.assertTrue(ok, err)

    def test_non_root_owned_rejected_by_default_uid_0(self):
        if self.uid == 0:
            self.skipTest("Running as root")
        ok, err = deck_supervisor.verify_trusted_script(self.good_script)
        self.assertFalse(ok)
        self.assertIn("expected 0", err)

    def test_symlinked_script_rejected(self):
        sym_script = os.path.join(self.good_dir, "sym_ble_poll.sh")
        os.symlink(self.good_script, sym_script)
        ok, err = deck_supervisor.verify_trusted_script(sym_script, expected_uid=self.uid)
        self.assertFalse(ok)
        self.assertIn("symlink", err)

    def test_script_in_symlinked_parent_dir_rejected(self):
        sym_dir = os.path.join(self.tmpdir, "sym_deck")
        os.symlink(self.good_dir, sym_dir)
        ok, err = deck_supervisor.verify_trusted_script(
            os.path.join(sym_dir, "ble_poll.sh"), expected_uid=self.uid
        )
        self.assertFalse(ok)
        self.assertIn("symlink", err)

    def test_group_and_world_writable_scripts_rejected(self):
        target = os.path.join(self.good_dir, "writable.py")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("print('x')\n")
        for mode in (0o770, 0o720, 0o702, 0o777):
            os.chmod(target, mode)
            ok, err = deck_supervisor.verify_trusted_script(target, expected_uid=self.uid)
            self.assertFalse(ok, "mode %04o should be rejected" % mode)
            self.assertIn("group/world-writable", err)

    def test_script_in_group_or_world_writable_parent_rejected(self):
        bad_dir = os.path.join(self.tmpdir, "bad_dir")
        os.makedirs(bad_dir, mode=0o700)
        script = os.path.join(bad_dir, "daemon.py")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write("print('ok')\n")
        os.chmod(script, 0o700)

        for mode in (0o770, 0o702):
            os.chmod(bad_dir, mode)
            ok, err = deck_supervisor.verify_trusted_script(script, expected_uid=self.uid)
            self.assertFalse(ok, "parent mode %04o should be rejected" % mode)
            self.assertIn("group/world-writable", err)

    def test_missing_script_and_directory_as_script_rejected(self):
        ok, _ = deck_supervisor.verify_trusted_script(
            os.path.join(self.good_dir, "does_not_exist.py"), expected_uid=self.uid
        )
        self.assertFalse(ok)

        subdir = os.path.join(self.good_dir, "subdir.py")
        os.makedirs(subdir, mode=0o700)
        ok, err = deck_supervisor.verify_trusted_script(subdir, expected_uid=self.uid)
        self.assertFalse(ok)
        self.assertIn("not a regular file", err)

    def test_log_file_trust_checks(self):
        log_dir = os.path.join(self.good_dir, "logs")
        os.makedirs(log_dir, mode=0o700)
        os.chmod(log_dir, 0o700)
        log_file = os.path.join(log_dir, "deck.log")

        ok, err = deck_supervisor.verify_trusted_log(log_file, expected_uid=self.uid)
        self.assertTrue(ok, err)

        with open(log_file, "w", encoding="utf-8") as fh:
            fh.write("boot\n")
        os.chmod(log_file, 0o600)
        ok, err = deck_supervisor.verify_trusted_log(log_file, expected_uid=self.uid)
        self.assertTrue(ok, err)

        sym_log = os.path.join(log_dir, "sym.log")
        os.symlink(log_file, sym_log)
        ok, err = deck_supervisor.verify_trusted_log(sym_log, expected_uid=self.uid)
        self.assertFalse(ok)
        self.assertIn("symlink", err)

        os.chmod(log_file, 0o666)
        ok, err = deck_supervisor.verify_trusted_log(log_file, expected_uid=self.uid)
        self.assertFalse(ok)
        self.assertIn("group/world-writable", err)

        os.chmod(log_file, 0o620)
        ok, err = deck_supervisor.verify_trusted_log(log_file, expected_uid=self.uid)
        self.assertFalse(ok)
        self.assertIn("group/world-writable", err)

    def test_prepare_log_dir_creates_0700_and_rejects_symlink(self):
        log_dir = os.path.join(self.good_dir, "logs")
        ok, err = deck_supervisor.prepare_log_dir(
            deck_dir=self.good_dir, log_dir=log_dir, expected_uid=self.uid
        )
        self.assertTrue(ok, err)
        self.assertEqual(os.lstat(log_dir).st_mode & 0o777, 0o700)

        sym_log_dir = os.path.join(self.good_dir, "sym_logs")
        os.symlink(log_dir, sym_log_dir)
        ok, err = deck_supervisor.prepare_log_dir(
            deck_dir=self.good_dir, log_dir=sym_log_dir, expected_uid=self.uid
        )
        self.assertFalse(ok)
        self.assertIn("symlink", err)

    def test_legacy_ble_poll_refused_with_migration_warning(self):
        legacy_ble = os.path.join(self.tmpdir, "legacy_ble_poll.sh")
        with open(legacy_ble, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho legacy\n")
        os.chmod(legacy_ble, 0o700)

        missing_new = os.path.join(self.good_dir, "missing_ble_poll.sh")
        ok, err = deck_supervisor.check_ble_poll_target(
            ble_script=missing_new, legacy_ble=legacy_ble, expected_uid=self.uid
        )
        self.assertFalse(ok)
        self.assertIn("migrate to", err)
        self.assertIn("/data/local", err)

        ok, err = deck_supervisor.check_ble_poll_target(
            ble_script=self.good_script, legacy_ble=legacy_ble, expected_uid=self.uid
        )
        self.assertTrue(ok, err)


class TestProcCmdlineWrapperImmunity(unittest.TestCase):
    def setUp(self):
        self.proc_root = tempfile.mkdtemp(prefix="fake_proc_")

    def tearDown(self):
        shutil.rmtree(self.proc_root, ignore_errors=True)

    def _add_proc(self, pid, argv):
        pdir = os.path.join(self.proc_root, str(pid))
        os.makedirs(pdir, exist_ok=True)
        raw = b"\0".join(a.encode("utf-8") for a in argv) + b"\0"
        with open(os.path.join(pdir, "cmdline"), "wb") as fh:
            fh.write(raw)

    def test_alive_ignores_sh_c_wrappers_and_prefix_collisions(self):
        target = "/root/deck/deck_server.py"
        self._add_proc(101, ["/bin/sh", "-c", "/usr/bin/python3 -u " + target])
        self._add_proc(102, ["sh", "-c", "chroot /data/local/linux /usr/bin/python3 -u " + target])
        self._add_proc(103, ["/usr/bin/python3", "-u", target + ".bak"])
        self._add_proc(104, ["/usr/bin/python3", "/root/deck/deck_cycle.py", target])

        self.assertFalse(deck_supervisor.alive(target, proc_root=self.proc_root))

        self._add_proc(105, ["/usr/bin/python3", "-u", target])
        self.assertTrue(deck_supervisor.alive(target, proc_root=self.proc_root))

    def test_ble_poll_alive_wrapper_immunity(self):
        ble = "/root/deck/ble_poll.sh"
        self._add_proc(201, ["/bin/sh", "-c", "/system/bin/sh " + ble])
        self._add_proc(202, ["/system/bin/sh", ble + ".bak"])
        self.assertFalse(deck_supervisor.ble_poll_alive(ble_script=ble, proc_root=self.proc_root))

        self._add_proc(203, ["/system/bin/sh", ble])
        self.assertTrue(deck_supervisor.ble_poll_alive(ble_script=ble, proc_root=self.proc_root))

    def test_kiosk_pid_wrapper_immunity(self):
        self._add_proc(301, ["/bin/sh", "-c", "am start -n com.local.deckkiosk/.MainActivity"])
        self.assertIsNone(deck_supervisor.kiosk_pid(proc_root=self.proc_root))

        self._add_proc(302, ["com.local.deckkiosk"])
        self.assertEqual(deck_supervisor.kiosk_pid(proc_root=self.proc_root), 302)


class TestSuperviseOnce(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="deck_sup_loop_")
        self.uid = os.getuid()
        self.deck_dir = os.path.join(self.tmpdir, "deck")
        self.log_dir = os.path.join(self.deck_dir, "logs")
        self.log_path = os.path.join(self.log_dir, "deck.log")
        self.proc_root = os.path.join(self.tmpdir, "proc")
        os.makedirs(self.deck_dir, mode=0o700)
        os.chmod(self.deck_dir, 0o700)
        os.makedirs(self.proc_root, mode=0o700)

        self.d1 = os.path.join(self.deck_dir, "deck_server.py")
        self.d2 = os.path.join(self.deck_dir, "lte_decode.py")
        self.untrusted = os.path.join(self.deck_dir, "bad.py")
        for p, mode in ((self.d1, 0o700), (self.d2, 0o700), (self.untrusted, 0o777)):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("pass\n")
            os.chmod(p, mode)

        # Mark d1 as already alive
        pdir = os.path.join(self.proc_root, "500")
        os.makedirs(pdir)
        with open(os.path.join(pdir, "cmdline"), "wb") as fh:
            fh.write(b"\0".join([b"/usr/bin/python3", b"-u", self.d1.encode("utf-8")]) + b"\0")

        self.legacy_ble = os.path.join(self.tmpdir, "legacy_ble_poll.sh")
        with open(self.legacy_ble, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(self.legacy_ble, 0o700)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_supervise_once_launches_dead_trusted_refuses_untrusted_and_logs(self):
        spawned = []

        class FakeProc:
            def __init__(self, pid):
                self.pid = pid

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            return FakeProc(9000 + len(spawned))

        am_calls = []

        def fake_call(cmd, **kwargs):
            am_calls.append(cmd)
            return 0

        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call), \
             mock.patch.object(deck_supervisor, "sntp") as mock_sntp, \
             mock.patch.object(deck_supervisor, "daily_export"):
            last_sntp, _ = deck_supervisor.supervise_once(
                daemons=[self.d1, self.d2, self.untrusted],
                deck_dir=self.deck_dir,
                log_dir=self.log_dir,
                log_path=self.log_path,
                ble_script=os.path.join(self.deck_dir, "ble_poll.sh"),
                legacy_ble=self.legacy_ble,
                proc_root=self.proc_root,
                expected_uid=self.uid,
                last_sntp=0.0,
                kiosk_sleep=0,
            )

        # d1 was alive -> skipped; d2 was dead & trusted -> spawned; untrusted -> refused
        self.assertEqual(spawned, [["/usr/bin/python3", "-u", self.d2]])
        self.assertEqual(am_calls, [["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"]])
        self.assertTrue(mock_sntp.called)
        self.assertGreater(last_sntp, 0.0)

        with open(self.log_path, "r", encoding="utf-8") as fh:
            log_text = fh.read()
        self.assertIn("[SUP] relaunched %s pid=9001" % self.d2, log_text)
        self.assertIn("[SUP] REFUSED %s:" % self.untrusted, log_text)
        self.assertIn("migrate to", log_text)
        self.assertIn("[SUP] kiosk check relaunch", log_text)


    def test_sntp_best_effort_does_not_raise_on_network_failure(self):
        with mock.patch.object(deck_supervisor.socket, "socket", side_effect=OSError("network down")):
            # Must not raise or block when WAN is unreachable
            deck_supervisor.sntp(
                deck_dir=self.deck_dir,
                log_dir=self.log_dir,
                log_path=self.log_path,
                expected_uid=self.uid,
            )

    def test_daily_export_posts_to_local_api_with_token(self):
        captured = {}

        class FakeResp:
            def read(self):
                return b'{"ok":true}'

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["data"] = req.data
            captured["auth"] = req.get_header("Authorization")
            captured["timeout"] = timeout
            return FakeResp()

        with mock.patch.dict(os.environ, {"DECK_AUTH_TOKEN": "test-tok-123"}), \
             mock.patch.object(deck_supervisor.urllib.request, "urlopen", side_effect=fake_urlopen):
            deck_supervisor.daily_export(deck_dir=self.deck_dir)

        self.assertEqual(captured["url"], "http://127.0.0.1:8400/api/action")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["data"], b'{"action":"export"}')
        self.assertEqual(captured["auth"], "Bearer test-tok-123")


class TestRepoSupervisionInvariants(unittest.TestCase):
    def test_deck_watchdog_is_retired(self):
        self.assertFalse(os.path.exists(os.path.join(REPO_ROOT, "deck", "deck_watchdog.sh")))

    def test_stage2_service_has_no_daemon_or_supervisor_launches(self):
        with open(os.path.join(REPO_ROOT, "boot", "stage2-service.sh"), "r", encoding="utf-8") as fh:
            lines = [ln for ln in fh.readlines() if not ln.lstrip().startswith("#")]
        content = "".join(lines)
        for forbidden in (
            "deck_supervisor.py",
            "lte_watch.py",
            "rf_collector.py",
            "rf_watchdog.py",
            "usb_pull.py",
            "lte_decode.py",
            "launch_keep.sh",
            "com.local.deckkiosk",
            "/data/local/deck.log",
        ):
            self.assertNotIn(forbidden, content, "stage2-service.sh must not contain %s" % forbidden)
        self.assertIn("hq_ftm", content)
        self.assertIn("wifi/sockets", content)

    def test_99_deck_supervises_deck_supervisor_not_watchdog(self):
        with open(os.path.join(REPO_ROOT, "boot", "99-deck.sh"), "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertNotIn("deck_watchdog.sh", content)
        self.assertIn("deck_supervisor.py", content)
        self.assertIn("is_supervisor_running", content)


if __name__ == "__main__":
    unittest.main()
