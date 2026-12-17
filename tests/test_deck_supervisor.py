#!/usr/bin/env python3
"""Unit tests for the hardened deck/deck_supervisor.py and boot consolidation."""

import http.server
import os
import shutil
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

import deck_supervisor as sup_mod


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


class TestManifestAndStaticConsolidation(unittest.TestCase):
    def test_manifest_covers_all_11_core_daemons_and_ble_poll(self):
        core_paths = [s.rel_path for s in sup_mod.CORE_PYTHON_DAEMONS]
        expected = [
            "deck_server.py",
            "rf_collector.py",
            "rf_watchdog.py",
            "lte/lte_watch.py",
            "lte_decode.py",
            "usb_pull.py",
            "talk_ptt.py",
            "modem_log.py",
            "gnss_log.py",
            "sensor_daemon.py",
            "rndis_keep.py",
        ]
        self.assertEqual(core_paths, expected)
        self.assertEqual(len(sup_mod.CORE_PYTHON_DAEMONS), 11)
        for rel in core_paths:
            self.assertTrue(
                os.path.isfile(os.path.join(DECK_DIR, rel)),
                f"Manifest daemon missing in repo: {rel}",
            )

        opt_names = [s.name for s in sup_mod.OPTIONAL_DAEMONS]
        self.assertIn("ble_poll", opt_names)
        ble_spec = [s for s in sup_mod.OPTIONAL_DAEMONS if s.name == "ble_poll"][0]
        self.assertEqual(ble_spec.rel_path, "ble_poll.sh")
        self.assertTrue(ble_spec.optional)

    def test_offline_first_no_sntp(self):
        self.assertFalse(hasattr(sup_mod, "sntp"))
        with open(os.path.join(DECK_DIR, "deck_supervisor.py"), "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("129.6.1.1", src)
        self.assertNotIn("def sntp", src)
        self.assertEqual(sup_mod.LOG_PATH, "/root/deck/logs/deck.log")

    def test_retired_scripts_removed_and_boot_scripts_clean(self):
        for retired in ("deck_watchdog.sh", "launch_loggers.sh", "launch_keep.sh"):
            self.assertFalse(
                os.path.exists(os.path.join(DECK_DIR, retired)),
                f"Retired script still exists: {retired}",
            )

        with open(os.path.join(REPO_ROOT, "boot", "stage2-service.sh"), "r", encoding="utf-8") as fh:
            stage2 = fh.read()
        self.assertIn("hq_ftm", stage2)
        self.assertIn("wifi/sockets", stage2)
        for forbidden in (
            "lte_watch.py",
            "rf_collector.py",
            "rf_watchdog.py",
            "usb_pull.py",
            "lte_decode.py",
            "launch_keep.sh",
            "chroot /data/local/linux",
        ):
            self.assertNotIn(forbidden, stage2)

        with open(os.path.join(DECK_DIR, "rs.sh"), "r", encoding="utf-8") as fh:
            rs = fh.read()
        self.assertIn("deck_cycle.py", rs)
        self.assertNotIn("setsid", rs)
        self.assertNotIn("pkill", rs)


class TestTrustChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sup_trust_test_")
        self.uid = os.getuid()
        self.good_dir = os.path.join(self.tmp, "deck")
        os.mkdir(self.good_dir, 0o700)
        os.chmod(self.good_dir, 0o700)
        self.good_script = os.path.join(self.good_dir, "demo.py")
        with open(self.good_script, "w", encoding="utf-8") as fh:
            fh.write("#!/usr/bin/env python3\n")
        os.chmod(self.good_script, 0o700)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_valid_0700_script_passes(self):
        ok, err = sup_mod.verify_trusted_script(self.good_script, expected_uid=self.uid, base_dir=self.good_dir)
        self.assertTrue(ok, err)

    def test_uid_mismatch_rejected(self):
        wrong_uid = 0 if self.uid != 0 else 65534
        ok, err = sup_mod.verify_trusted_script(self.good_script, expected_uid=wrong_uid)
        self.assertFalse(ok)
        self.assertIn(f"expected {wrong_uid}", err)

    def test_symlink_script_rejected(self):
        sym = os.path.join(self.good_dir, "sym.py")
        os.symlink(self.good_script, sym)
        ok, err = sup_mod.verify_trusted_script(sym, expected_uid=self.uid)
        self.assertFalse(ok)
        self.assertIn("symlink", err)

    def test_symlink_parent_dir_rejected(self):
        sym_dir = os.path.join(self.tmp, "sym_deck")
        os.symlink(self.good_dir, sym_dir)
        ok, err = sup_mod.verify_trusted_script(os.path.join(sym_dir, "demo.py"), expected_uid=self.uid)
        self.assertFalse(ok)
        self.assertIn("symlink", err)

    def test_nested_subdir_ancestor_check(self):
        lte_dir = os.path.join(self.good_dir, "lte")
        os.mkdir(lte_dir, 0o700)
        os.chmod(lte_dir, 0o700)
        nested = os.path.join(lte_dir, "lte_watch.py")
        with open(nested, "w", encoding="utf-8") as fh:
            fh.write("#!/usr/bin/env python3\n")
        os.chmod(nested, 0o700)

        ok, err = sup_mod.verify_trusted_script(nested, expected_uid=self.uid, base_dir=self.good_dir)
        self.assertTrue(ok, err)

        # Making ancestor base_dir world-writable must fail closed.
        os.chmod(self.good_dir, 0o777)
        try:
            ok, err = sup_mod.verify_trusted_script(nested, expected_uid=self.uid, base_dir=self.good_dir)
            self.assertFalse(ok)
            self.assertIn("unsafe mode", err)
        finally:
            os.chmod(self.good_dir, 0o700)

    def test_group_and_world_writable_script_rejected(self):
        for mode in (0o770, 0o720, 0o702, 0o777):
            os.chmod(self.good_script, mode)
            ok, err = sup_mod.verify_trusted_script(self.good_script, expected_uid=self.uid)
            self.assertFalse(ok, f"mode {mode:04o} should fail")
            self.assertIn("unsafe mode", err)
        os.chmod(self.good_script, 0o700)

    def test_group_and_world_writable_parent_rejected(self):
        for mode in (0o770, 0o702):
            os.chmod(self.good_dir, mode)
            ok, err = sup_mod.verify_trusted_script(self.good_script, expected_uid=self.uid)
            self.assertFalse(ok, f"parent mode {mode:04o} should fail")
            self.assertIn("unsafe mode", err)
        os.chmod(self.good_dir, 0o700)

    def test_missing_and_directory_as_script_rejected(self):
        ok, _ = sup_mod.verify_trusted_script(os.path.join(self.good_dir, "nope.py"), expected_uid=self.uid)
        self.assertFalse(ok)
        subdir = os.path.join(self.good_dir, "sub.py")
        os.mkdir(subdir, 0o700)
        ok, err = sup_mod.verify_trusted_script(subdir, expected_uid=self.uid)
        self.assertFalse(ok)
        self.assertIn("not a regular file", err)

    def test_log_trust_checks(self):
        log_dir = os.path.join(self.good_dir, "logs")
        os.mkdir(log_dir, 0o700)
        os.chmod(log_dir, 0o700)
        log_file = os.path.join(log_dir, "deck.log")

        ok, err = sup_mod.verify_trusted_log(log_file, expected_uid=self.uid)
        self.assertTrue(ok, err)

        with open(log_file, "w", encoding="utf-8") as fh:
            fh.write("ok\n")
        os.chmod(log_file, 0o600)
        ok, err = sup_mod.verify_trusted_log(log_file, expected_uid=self.uid)
        self.assertTrue(ok, err)

        sym_log = os.path.join(log_dir, "sym.log")
        os.symlink(log_file, sym_log)
        ok, err = sup_mod.verify_trusted_log(sym_log, expected_uid=self.uid)
        self.assertFalse(ok)
        self.assertIn("symlink", err)

        os.chmod(log_file, 0o666)
        ok, err = sup_mod.verify_trusted_log(log_file, expected_uid=self.uid)
        self.assertFalse(ok)
        self.assertIn("unsafe mode", err)
        os.chmod(log_file, 0o600)

    def test_ble_poll_optional_and_legacy_refusal(self):
        ble = os.path.join(self.good_dir, "ble_poll.sh")
        legacy = os.path.join(self.tmp, "legacy_ble_poll.sh")

        # Neither exists -> missing (skip quietly)
        status, _ = sup_mod.check_ble_poll_target(ble, legacy_ble=legacy, expected_uid=self.uid)
        self.assertEqual(status, "missing")

        # Legacy exists -> refused with migration warning
        with open(legacy, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(legacy, 0o700)
        status, err = sup_mod.check_ble_poll_target(ble, legacy_ble=legacy, expected_uid=self.uid)
        self.assertEqual(status, "refused")
        self.assertIn("migrate to", err)

        # Migrated 0700 ble_poll.sh -> ok
        with open(ble, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(ble, 0o700)
        status, err = sup_mod.check_ble_poll_target(ble, legacy_ble=legacy, expected_uid=self.uid)
        self.assertEqual(status, "ok", err)


class TestProcCmdlineMatching(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sup_proc_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _add_proc(self, pid, argv):
        pdir = os.path.join(self.tmp, str(pid))
        os.mkdir(pdir)
        raw = b"\x00".join(a.encode("utf-8") for a in argv) + b"\x00"
        with open(os.path.join(pdir, "cmdline"), "wb") as fh:
            fh.write(raw)

    def test_sh_wrapper_never_masks_dead_daemon(self):
        self._add_proc(101, ["/bin/sh", "-c", "/usr/bin/python3 -u /root/deck/deck_server.py"])
        self.assertFalse(sup_mod.alive("/root/deck/deck_server.py", proc_dir=self.tmp))

    def test_exact_interpreter_match(self):
        self._add_proc(202, ["/usr/bin/python3", "-u", "/root/deck/deck_server.py"])
        self.assertTrue(sup_mod.alive("/root/deck/deck_server.py", proc_dir=self.tmp))
        self.assertFalse(sup_mod.alive("/root/deck/deck_server.py_extra", proc_dir=self.tmp))


class TestSupervisorRuntimeBehavior(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sup_runtime_test_")
        self.uid = os.getuid()
        self.deck_dir = os.path.join(self.tmp, "deck")
        os.mkdir(self.deck_dir, 0o700)
        os.chmod(self.deck_dir, 0o700)
        self.fake_proc = os.path.join(self.tmp, "fake_proc")
        os.mkdir(self.fake_proc, 0o700)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_script(self, rel_path, body):
        full = os.path.join(self.deck_dir, rel_path)
        parent = os.path.dirname(full)
        if not os.path.exists(parent):
            os.makedirs(parent, mode=0o700)
            os.chmod(parent, 0o700)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.chmod(full, 0o700)
        return full

    def test_flock_prevents_duplicate_supervisor_instances(self):
        sup1 = sup_mod.DeckSupervisor(deck_dir=self.deck_dir, manifest=(), expected_uid=self.uid)
        sup2 = sup_mod.DeckSupervisor(deck_dir=self.deck_dir, manifest=(), expected_uid=self.uid)
        ok1, err1 = sup1.acquire_lock()
        self.assertTrue(ok1, err1)
        try:
            ok2, err2 = sup2.acquire_lock()
            self.assertFalse(ok2)
            self.assertIn("holds the lock", err2)
        finally:
            sup1.release_lock()

        # After release, sup2 can acquire.
        ok2_after, err2_after = sup2.acquire_lock()
        self.assertTrue(ok2_after, err2_after)
        sup2.release_lock()

    def test_child_exit_reaped_with_zero_zombies(self):
        self._write_script("quick_exit.py", "import sys\nsys.exit(0)\n")
        spec = sup_mod.DaemonSpec("quick_exit", "quick_exit.py")
        clock = FakeClock(1000.0)
        sup = sup_mod.DeckSupervisor(
            deck_dir=self.deck_dir,
            manifest=(spec,),
            expected_uid=self.uid,
            python_bin=sys.executable,
            proc_dir=self.fake_proc,
            enable_kiosk=False,
            clock=clock,
        )
        res = sup.supervise_daemon(spec)
        self.assertEqual(res, "launched")
        proc = sup.children["quick_exit"]
        pid = proc.pid

        # Wait briefly for the child to exit (becoming a zombie until reaped).
        deadline = time.time() + 5.0
        while time.time() < deadline:
            try:
                with open(f"/proc/{pid}/status", "r", encoding="utf-8") as fh:
                    status_txt = fh.read()
                if "State:\tZ" in status_txt:
                    break
            except FileNotFoundError:
                break
            time.sleep(0.02)

        # Next supervision cycle must reap it.
        clock.advance(20.0)
        reaped = sup.reap_children()
        self.assertTrue(any(p == pid for _, p, _ in reaped), f"Expected pid {pid} in {reaped}")
        self.assertNotIn("quick_exit", sup.children)

        # Verify no zombie remains in /proc.
        self.assertFalse(os.path.exists(f"/proc/{pid}/status"), f"PID {pid} still exists as zombie")

    def test_exponential_backoff_and_healthy_reset(self):
        self._write_script("flaky.py", "import sys\nsys.exit(1)\n")
        spec = sup_mod.DaemonSpec("flaky", "flaky.py")
        clock = FakeClock(1000.0)
        sup = sup_mod.DeckSupervisor(
            deck_dir=self.deck_dir,
            manifest=(spec,),
            expected_uid=self.uid,
            python_bin=sys.executable,
            proc_dir=self.fake_proc,
            backoff_base=20.0,
            backoff_max=300.0,
            healthy_window=120.0,
            enable_kiosk=False,
            clock=clock,
        )

        # Launch #1 at t=1000
        self.assertEqual(sup.supervise_daemon(spec), "launched")
        sup.children["flaky"].wait(timeout=5)

        # Reap + cycle at t=1005 (uptime=5 < 120): failure #1 -> backoff 20s (until 1025)
        clock.advance(5.0)
        sup.reap_children()
        self.assertEqual(sup.states["flaky"].consecutive_failures, 1)
        self.assertEqual(sup.supervise_daemon(spec), "backoff")

        # Advance to t=1025 -> Launch #2
        clock.advance(20.0)
        self.assertEqual(sup.supervise_daemon(spec), "launched")
        sup.children["flaky"].wait(timeout=5)

        # Reap at t=1030 -> failure #2 -> backoff 40s (until 1070)
        clock.advance(5.0)
        sup.reap_children()
        self.assertEqual(sup.states["flaky"].consecutive_failures, 2)
        self.assertEqual(sup.supervise_daemon(spec), "backoff")

        clock.advance(39.0)  # t=1069, still in backoff
        self.assertEqual(sup.supervise_daemon(spec), "backoff")

        clock.advance(1.0)  # t=1070 -> Launch #3
        self.assertEqual(sup.supervise_daemon(spec), "launched")
        sup.children["flaky"].wait(timeout=5)

        # Reap at t=1075 -> failure #3 -> backoff 80s (until 1155)
        clock.advance(5.0)
        sup.reap_children()
        self.assertEqual(sup.states["flaky"].consecutive_failures, 3)
        self.assertEqual(sup.states["flaky"].next_allowed_launch_ts, 1155.0)

        # Now replace script with a healthy long-running daemon and launch after backoff.
        self._write_script("flaky.py", "import time\ntime.sleep(30)\n")
        clock.advance(80.0)  # t=1155
        self.assertEqual(sup.supervise_daemon(spec), "launched")
        proc = sup.children["flaky"]
        try:
            # Sustained healthy execution >= 120s resets backoff counter.
            clock.advance(125.0)
            self.assertEqual(sup.supervise_daemon(spec), "alive")
            self.assertEqual(sup.states["flaky"].consecutive_failures, 0)
            self.assertEqual(sup.states["flaky"].next_allowed_launch_ts, 0.0)
        finally:
            proc.terminate()
            proc.wait(timeout=5)

    def test_transient_loop_exception_logged_without_terminating(self):
        sup = sup_mod.DeckSupervisor(
            deck_dir=self.deck_dir,
            manifest=(),
            expected_uid=self.uid,
            proc_dir=self.fake_proc,
            enable_kiosk=False,
            sleep_fn=lambda _: None,
        )
        calls = {"n": 0}

        def flaky_run_once():
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("simulated transient /proc failure")

        sup.run_once = flaky_run_once
        sup.run_forever(max_cycles=3)
        self.assertEqual(calls["n"], 3)

        with open(sup.log_path, "r", encoding="utf-8") as fh:
            log_txt = fh.read()
        self.assertIn("LOOP ERROR", log_txt)
        self.assertIn("simulated transient /proc failure", log_txt)

    def test_missing_optional_ble_poll_skips_without_log_spam(self):
        ble_spec = sup_mod.DaemonSpec(
            "ble_poll",
            "ble_poll.sh",
            kind="shell",
            optional=True,
            legacy_path=os.path.join(self.tmp, "nonexistent_legacy_ble.sh"),
        )
        sup = sup_mod.DeckSupervisor(
            deck_dir=self.deck_dir,
            manifest=(ble_spec,),
            expected_uid=self.uid,
            proc_dir=self.fake_proc,
            enable_kiosk=False,
        )
        for _ in range(5):
            self.assertEqual(sup.supervise_daemon(ble_spec), "skipped_missing")
        self.assertFalse(os.path.exists(sup.log_path))

    def test_log_rotation_bounds_size_and_rejects_symlink_target(self):
        sup = sup_mod.DeckSupervisor(
            deck_dir=self.deck_dir,
            manifest=(),
            expected_uid=self.uid,
            max_log_bytes=100,
            log_backups=2,
            enable_kiosk=False,
        )
        for i in range(15):
            sup.log(f"[SUP] test log line number {i:03d} with padding to trigger rotation")

        self.assertTrue(os.path.exists(sup.log_path))
        self.assertTrue(os.path.exists(sup.log_path + ".1"))
        self.assertLess(os.path.getsize(sup.log_path), 200)
        self.assertFalse(os.path.exists(sup.log_path + ".3"))

        # Plant a symlink at .1 and verify rotation fails closed without following it.
        victim = os.path.join(self.tmp, "victim.txt")
        with open(victim, "w", encoding="utf-8") as fh:
            fh.write("DO_NOT_TOUCH")
        os.unlink(sup.log_path + ".1")
        os.symlink(victim, sup.log_path + ".1")

        # Grow log past max_log_bytes.
        with open(sup.log_path, "a", encoding="utf-8") as fh:
            fh.write("X" * 200)
        ok, err = sup.rotate_log_if_needed()
        self.assertFalse(ok)
        self.assertIn("symlink", err)
        with open(victim, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "DO_NOT_TOUCH")

    def test_daily_export_sends_authenticated_local_post(self):
        received = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                received["path"] = self.path
                received["auth"] = self.headers.get("Authorization")
                received["body"] = self.rfile.read(length)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *_args):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            tok_file = os.path.join(self.deck_dir, "deck_token")
            with open(tok_file, "w", encoding="utf-8") as fh:
                fh.write("test-secret-token\n")
            with mock.patch.dict(os.environ, {"DECK_AUTH_TOKEN": "", "DECK_TOKEN_FILE": tok_file}):
                ok = sup_mod.daily_export(
                    deck_dir=self.deck_dir,
                    url=f"http://127.0.0.1:{port}/api/action",
                    timeout=5,
                )
            self.assertTrue(ok)
            self.assertEqual(received["path"], "/api/action")
            self.assertEqual(received["auth"], "Bearer test-secret-token")
            self.assertEqual(received["body"], b'{"action":"export"}')
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
