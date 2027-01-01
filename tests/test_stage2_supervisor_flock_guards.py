#!/usr/bin/env python3
"""Tests for shared flock coordination between boot/stage2-service.sh,
deck/deck_supervisor.py, and the five overlapping core daemons."""

import errno
import fcntl
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
LTE_DIR = os.path.join(DECK_DIR, "lte")
for _p in (DECK_DIR, LTE_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import deck_supervisor  # noqa: E402
import lte_decode  # noqa: E402
import lte_watch  # noqa: E402
import rf_collector  # noqa: E402
import rf_watchdog  # noqa: E402
import state_io  # noqa: E402
import usb_pull  # noqa: E402


class TestSharedFlockHelpers(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_flock_helpers_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_canonical_lock_paths_under_root_deck_run(self):
        expected = {
            "deck_supervisor": "/root/deck/run/deck_supervisor.lock",
            "lte_watch": "/root/deck/run/lte_watch.lock",
            "rf_collector": "/root/deck/run/rf_collector.lock",
            "rf_watchdog": "/root/deck/run/rf_watchdog.lock",
            "usb_pull": "/root/deck/run/usb_pull.lock",
            "lte_decode": "/root/deck/run/lte_decode.lock",
            "kiosk": "/root/deck/run/kiosk.lock",
        }
        for name, path in expected.items():
            with self.subTest(daemon=name):
                self.assertEqual(state_io.daemon_lock_path(name), path)
        self.assertEqual(deck_supervisor.LOCK, "/root/deck/run/deck_supervisor.lock")
        self.assertEqual(lte_watch.LOCK, "/root/deck/run/lte_watch.lock")
        self.assertEqual(rf_collector.LOCK, "/root/deck/run/rf_collector.lock")
        self.assertEqual(rf_watchdog.LOCK, "/root/deck/run/rf_watchdog.lock")
        self.assertEqual(usb_pull.LOCK, "/root/deck/run/usb_pull.lock")
        self.assertEqual(lte_decode.LOCK, "/root/deck/run/lte_decode.lock")

    def test_acquire_daemon_lock_creates_0700_dir_and_0600_file_and_probes(self):
        run_dir = os.path.join(self.tmpdir, "run")
        lock_path = state_io.daemon_lock_path("lte_watch", run_dir=run_dir)
        self.assertFalse(state_io.is_lock_held(lock_path))
        self.assertFalse(os.path.exists(lock_path))

        lf = state_io.acquire_daemon_lock(lock_path, create_dir=True)
        self.assertIsNotNone(lf)
        try:
            self.assertEqual(stat.S_IMODE(os.lstat(run_dir).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(lock_path).st_mode), 0o600)
            with open(lock_path, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), str(os.getpid()))
            self.assertTrue(state_io.is_lock_held(lock_path))
            self.assertIsNone(state_io.acquire_daemon_lock(lock_path, create_dir=True))
        finally:
            lf.close()

        self.assertFalse(state_io.is_lock_held(lock_path))

    def test_symlink_lock_dir_and_lockfile_refused_with_eloop(self):
        real_dir = os.path.join(self.tmpdir, "real_run")
        os.makedirs(real_dir, mode=0o700)
        sym_dir = os.path.join(self.tmpdir, "sym_run")
        os.symlink(real_dir, sym_dir)

        with self.assertRaises(OSError) as ctx:
            state_io.acquire_daemon_lock(os.path.join(sym_dir, "lte_watch.lock"), create_dir=True)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)

        with self.assertRaises(OSError) as ctx:
            state_io.is_lock_held(os.path.join(sym_dir, "lte_watch.lock"))
        self.assertEqual(ctx.exception.errno, errno.ELOOP)

        canary = os.path.join(self.tmpdir, "canary.txt")
        with open(canary, "w", encoding="utf-8") as fh:
            fh.write("INTACT\n")
        sym_lock = os.path.join(real_dir, "lte_watch.lock")
        os.symlink(canary, sym_lock)

        with self.assertRaises(OSError) as ctx:
            state_io.acquire_daemon_lock(sym_lock, create_dir=True)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        with self.assertRaises(OSError) as ctx:
            state_io.is_lock_held(sym_lock)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        with open(canary, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "INTACT\n")

    def test_launch_lock_bounded_timeout_when_contended(self):
        lpath = state_io.launch_lock_path(os.path.join(self.tmpdir, "run"))
        holder = state_io.acquire_daemon_lock(lpath, create_dir=True)
        self.assertIsNotNone(holder)
        try:
            t0 = time.monotonic()
            with state_io.launch_lock(lpath, timeout=0.15, poll_interval=0.03) as acquired:
                self.assertIsNone(acquired)
            self.assertLess(time.monotonic() - t0, 1.0)
        finally:
            holder.close()

        with state_io.launch_lock(lpath, timeout=0.5) as acquired:
            self.assertIsNotNone(acquired)
            self.assertTrue(state_io.is_lock_held(lpath))
        self.assertFalse(state_io.is_lock_held(lpath))


class TestSixDaemonsSingletonContention(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_six_daemons_")
        self.run_dir = os.path.join(self.tmpdir, "run")
        os.makedirs(self.run_dir, mode=0o700)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run_contended_child(self, module_name, entry_fn, extra_setup=""):
        lock_path = state_io.daemon_lock_path(module_name, run_dir=self.run_dir)
        holder = state_io.acquire_daemon_lock(lock_path, create_dir=True)
        self.assertIsNotNone(holder)
        try:
            code = (
                f"import sys; sys.path.insert(0, {DECK_DIR!r}); sys.path.insert(0, {LTE_DIR!r}); "
                f"import {module_name} as m; "
                f"m.LOCK = {lock_path!r}; "
                f"{extra_setup}"
                f"m.{entry_fn}()"
            )
            res = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=f"{module_name}: {res.stderr}")
            self.assertIn("another instance holds", res.stdout)
            with open(lock_path, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), str(os.getpid()))
        finally:
            holder.close()

    def test_all_six_processes_exit_cleanly_on_contention_without_mutating_state(self):
        # 1. lte_watch: must not touch diag.sock or lte_state.json
        sock_dir = os.path.join(self.tmpdir, "run_lte_watch")
        os.makedirs(sock_dir, mode=0o700)
        sock_path = os.path.join(sock_dir, "diag.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        lte_state = os.path.join(self.tmpdir, "lte_state.json")
        with open(lte_state, "w", encoding="utf-8") as fh:
            json.dump({"status": "SENTINEL_ACTIVE", "bytes": 42}, fh)
        try:
            self._run_contended_child(
                "lte_watch",
                "main",
                extra_setup=(
                    f"m.STATE = {lte_state!r}; m.SOCK_PATH = {sock_path!r}; "
                    f"m.RING = {os.path.join(self.tmpdir, 'never_ring')!r}; "
                ),
            )
            self.assertTrue(os.path.exists(sock_path), "diag.sock must not be unlinked on contention")
            with open(lte_state, "r", encoding="utf-8") as fh:
                self.assertEqual(json.load(fh), {"status": "SENTINEL_ACTIVE", "bytes": 42})
            self.assertFalse(os.path.exists(os.path.join(self.tmpdir, "never_ring")))
        finally:
            srv.close()

        # 2. rf_collector: must not touch rf.db or deck_state.json
        rf_db = os.path.join(self.tmpdir, "never_rf.db")
        deck_state = os.path.join(self.tmpdir, "deck_state.json")
        with open(deck_state, "w", encoding="utf-8") as fh:
            json.dump({"sentinel": "collector"}, fh)
        self._run_contended_child(
            "rf_collector",
            "main",
            extra_setup=f"m.DB = {rf_db!r}; m.OUT = {deck_state!r}; ",
        )
        self.assertFalse(os.path.exists(rf_db))
        with open(deck_state, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"sentinel": "collector"})

        # 3. rf_watchdog: must not touch watchdog.json or watchdog_state.json
        wd_base = os.path.join(self.tmpdir, "watchdog.json")
        wd_out = os.path.join(self.tmpdir, "watchdog_state.json")
        with open(wd_base, "w", encoding="utf-8") as fh:
            json.dump({"sentinel": "base"}, fh)
        with open(wd_out, "w", encoding="utf-8") as fh:
            json.dump({"sentinel": "out"}, fh)
        self._run_contended_child(
            "rf_watchdog",
            "main",
            extra_setup=f"m.BASE = {wd_base!r}; m.OUT = {wd_out!r}; ",
        )
        with open(wd_base, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"sentinel": "base"})
        with open(wd_out, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"sentinel": "out"})

        # 4. usb_pull: must not create OUT dir or touch usb_pull_state.json
        usb_out = os.path.join(self.tmpdir, "never_usb_ring")
        self._run_contended_child(
            "usb_pull",
            "main",
            extra_setup=f"m.OUT = {usb_out!r}; ",
        )
        self.assertFalse(os.path.exists(usb_out))

        # 5. lte_decode: loop() must exit 0 without touching lte_state.json
        self._run_contended_child(
            "lte_decode",
            "loop",
            extra_setup=f"m.LTE_STATE = {lte_state!r}; ",
        )
        with open(lte_state, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"status": "SENTINEL_ACTIVE", "bytes": 42})

        # 6. deck_supervisor: main() must exit 0 on contention
        self._run_contended_child("deck_supervisor", "main")

    def test_lte_watch_open_diag_handles_flock_oserror_instead_of_ignoring(self):
        fake_diag = os.path.join(self.tmpdir, "fake_diag")
        with open(fake_diag, "wb") as fh:
            fh.write(b"\x00")
        # Hold flock on fake_diag so open_diag() encounters EWOULDBLOCK
        holder = open(fake_diag, "r+b")
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with mock.patch.object(lte_watch, "DIAG", fake_diag), \
                 mock.patch.object(lte_watch.subprocess, "run") as mock_run, \
                 mock.patch.object(lte_watch.time, "sleep"):
                fd = lte_watch.open_diag()
            self.assertIsNone(fd)
            mock_run.assert_not_called()
        finally:
            holder.close()

    def test_rf_collector_and_rf_watchdog_use_atomic_write_json(self):
        for rel in ("rf_collector.py", "rf_watchdog.py"):
            with open(os.path.join(DECK_DIR, rel), "r", encoding="utf-8") as fh:
                src = fh.read()
            self.assertIn("atomic_write_json", src, rel)
            self.assertNotIn('OUT + ".tmp"', src, rel)
            self.assertNotIn('BASE + ".tmp"', src, rel)


class TestSupervisorAndStage2Coordination(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_coord_test_")
        self.ch = os.path.join(self.tmpdir, "chroot")
        self.deck_dir = os.path.join(self.ch, "root", "deck")
        self.run_dir = os.path.join(self.deck_dir, "run")
        self.log_dir = os.path.join(self.deck_dir, "logs")
        self.log_path = os.path.join(self.log_dir, "deck.log")
        self.proc_root = os.path.join(self.tmpdir, "proc")
        self.cap_path = os.path.join(self.tmpdir, "battery_capacity")
        os.makedirs(os.path.join(self.deck_dir, "lte"), mode=0o700)
        os.makedirs(self.log_dir, mode=0o700)
        os.makedirs(self.proc_root, mode=0o700)
        os.chmod(self.ch, 0o755)
        os.chmod(os.path.join(self.ch, "root"), 0o755)
        os.chmod(self.deck_dir, 0o700)
        for rel in deck_supervisor.CORE_DAEMON_REL:
            p = os.path.join(self.deck_dir, rel)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("#!/usr/bin/env python3\n")
            os.chmod(p, 0o700)
        with open(self.cap_path, "w", encoding="utf-8") as fh:
            fh.write("80\n")
        self.uid = os.getuid()

    def tearDown(self):
        deck_supervisor._release_all_shed_locks()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _add_fake_proc(self, pid, argv):
        pdir = os.path.join(self.proc_root, str(pid))
        os.makedirs(pdir, exist_ok=True)
        with open(os.path.join(pdir, "cmdline"), "wb") as fh:
            fh.write(b"\0".join(a.encode("utf-8") for a in argv) + b"\0")

    def test_supervisor_skips_daemons_whose_flock_is_held_even_if_proc_misses_wrapper(self):
        # Hold flock for lte_watch and rf_collector (simulating Stage 2 / in-flight wrapper)
        held = []
        try:
            for name in ("lte_watch", "rf_collector"):
                lf = state_io.acquire_daemon_lock(
                    state_io.daemon_lock_path(name, run_dir=self.run_dir),
                    create_dir=True,
                )
                self.assertIsNotNone(lf)
                held.append(lf)

            spawned = []
            fake_proc = mock.Mock(pid=4242)
            with mock.patch.object(
                deck_supervisor, "_spawn_daemon", side_effect=lambda cmd, *a, **kw: (spawned.append(cmd), fake_proc)[1]
            ), mock.patch.object(
                deck_supervisor, "_run_android_cmd", return_value=(True, 0, "")
            ):
                deck_supervisor.run_cycle(
                    deck_dir=self.deck_dir,
                    daemons=[
                        os.path.join(self.deck_dir, "lte/lte_watch.py"),
                        os.path.join(self.deck_dir, "rf_collector.py"),
                        os.path.join(self.deck_dir, "rf_watchdog.py"),
                    ],
                    log_path=self.log_path,
                    proc_root=self.proc_root,
                    expected_uid=self.uid,
                    refusal_state={},
                    run_periodic=False,
                    kiosk_wait=0,
                    battery_capacity_path=self.cap_path,
                    shed_state={},
                    enable_sensor_daemon=False,
                    enable_wifi_motion_lab=False,
                    run_dir=self.run_dir,
                )
            spawned_scripts = [os.path.basename(cmd[-1]) for cmd in spawned]
            self.assertEqual(spawned_scripts, ["rf_watchdog.py"])
        finally:
            for lf in held:
                lf.close()

    def test_supervisor_evicts_hq_ftm_before_spawning_lte_watch(self):
        self._add_fake_proc(55555, ["/vendor/bin/hq_ftm"])
        events = []

        def fake_kill(pid, sig):
            events.append(("kill", pid, sig))
            pdir = os.path.join(self.proc_root, str(pid))
            shutil.rmtree(pdir, ignore_errors=True)

        fake_proc = mock.Mock(pid=4343)

        def fake_spawn(cmd, *a, **kw):
            events.append(("spawn", os.path.basename(cmd[-1])))
            return fake_proc

        with mock.patch.object(deck_supervisor.os, "kill", side_effect=fake_kill), \
             mock.patch.object(deck_supervisor, "_spawn_daemon", side_effect=fake_spawn), \
             mock.patch.object(deck_supervisor, "_run_android_cmd", return_value=(True, 0, "")):
            deck_supervisor.run_cycle(
                deck_dir=self.deck_dir,
                daemons=[os.path.join(self.deck_dir, "lte/lte_watch.py")],
                log_path=self.log_path,
                proc_root=self.proc_root,
                expected_uid=self.uid,
                refusal_state={},
                run_periodic=False,
                kiosk_wait=0,
                battery_capacity_path=self.cap_path,
                shed_state={},
                enable_sensor_daemon=False,
                enable_wifi_motion_lab=False,
                run_dir=self.run_dir,
            )

        self.assertEqual(
            events,
            [("kill", 55555, signal.SIGTERM), ("spawn", "lte_watch.py")],
        )

    def test_supervisor_skips_kiosk_when_kiosk_lock_is_held(self):
        kiosk_lf = state_io.acquire_daemon_lock(
            state_io.daemon_lock_path("kiosk", run_dir=self.run_dir),
            create_dir=True,
        )
        self.assertIsNotNone(kiosk_lf)
        try:
            with mock.patch.object(deck_supervisor, "_run_android_cmd", return_value=(True, 0, "")) as mock_am:
                deck_supervisor.run_cycle(
                    deck_dir=self.deck_dir,
                    daemons=[],
                    log_path=self.log_path,
                    proc_root=self.proc_root,
                    expected_uid=self.uid,
                    refusal_state={},
                    run_periodic=False,
                    kiosk_wait=0,
                    battery_capacity_path=self.cap_path,
                    shed_state={},
                    enable_sensor_daemon=False,
                    enable_wifi_motion_lab=False,
                    run_dir=self.run_dir,
                )
            mock_am.assert_not_called()
        finally:
            kiosk_lf.close()

    def test_stage2_s2_launch_py_and_kiosk_coordinate_with_supervisor_locks_and_shedding(self):
        mock_bin = os.path.join(self.tmpdir, "mock_bin")
        os.makedirs(mock_bin, mode=0o755)
        chroot_log = os.path.join(self.tmpdir, "chroot.log")
        am_log = os.path.join(self.tmpdir, "am.log")

        def _write_exec(name, body):
            p = os.path.join(mock_bin, name)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(body)
            os.chmod(p, 0o755)

        _write_exec("chroot", f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {chroot_log!r}\nexit 0\n")
        _write_exec("am", f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {am_log!r}\nexit 0\n")
        _write_exec("setsid", "#!/bin/sh\nexec \"$@\"\n")
        _write_exec("pgrep", "#!/bin/sh\nexit 1\n")

        # Hold lte_watch.lock from Python (simulating live lte_watch daemon)
        lw_lock = state_io.acquire_daemon_lock(
            state_io.daemon_lock_path("lte_watch", run_dir=self.run_dir),
            create_dir=True,
        )
        # Hold battery_shed_ui.lock & battery_shed_daemons.lock via supervisor battery shedding
        shed_state = {}
        with open(self.cap_path, "w", encoding="utf-8") as fh:
            fh.write("6\n")
        with mock.patch.object(deck_supervisor, "_run_android_cmd", return_value=(True, 0, "")):
            deck_supervisor.run_cycle(
                deck_dir=self.deck_dir,
                daemons=[],
                log_path=self.log_path,
                proc_root=self.proc_root,
                expected_uid=self.uid,
                refusal_state={},
                run_periodic=False,
                kiosk_wait=0,
                battery_capacity_path=self.cap_path,
                shed_state=shed_state,
                enable_sensor_daemon=False,
                enable_wifi_motion_lab=False,
                run_dir=self.run_dir,
            )
        self.assertTrue(shed_state["shed_ui"])
        self.assertTrue(shed_state["shed_daemons"])
        # Raise capacity to 18% (still inside hysteresis band; supervisor still holds shed locks)
        with open(self.cap_path, "w", encoding="utf-8") as fh:
            fh.write("18\n")

        try:
            stage2_script = os.path.join(REPO_ROOT, "boot", "stage2-service.sh")
            sh_snippet = f"""
set -u
export PATH="{mock_bin}:$PATH"
export DECK_STAGE2_LIB_ONLY=1
export CH="{self.ch}"
export DECK_RUN_DIR="{self.run_dir}"
export STAGE2_DECK_LOG="{self.log_path}"
export STAGE2_BATTERY_CAPACITY_PATH="{self.cap_path}"
export BOOT_HEALTH_EXPECTED_UID="{self.uid}"
. "{stage2_script}"
verify_trusted_script() {{ return 0; }}
_s2_prepare_deck_log() {{ return 0; }}
_s2_launch_py "lte_watch" "/root/deck/lte/lte_watch.py" 1
_s2_launch_py "rf_collector" "/root/deck/rf_collector.py" 1
if _s2_battery_is_shed daemons; then
  stage2_log "lte_decode skipped (battery shedding active)"
else
  _s2_launch_py "lte_decode" "/root/deck/lte_decode.py" 1
fi
_s2_launch_kiosk
wait
"""
            res = subprocess.run(
                ["sh", "-c", sh_snippet],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("lte_watch already locked; skipping", res.stdout)
            self.assertIn("lte_decode skipped (battery shedding active)", res.stdout)
            self.assertIn("kiosk skipped (battery shedding active)", res.stdout)
            # Wait briefly for backgrounded rf_collector chroot mock to flush
            deadline = time.monotonic() + 2.0
            while not os.path.exists(chroot_log) and time.monotonic() < deadline:
                time.sleep(0.05)
            with open(chroot_log, "r", encoding="utf-8") as fh:
                launched = fh.read()
            self.assertIn("rf_collector.py", launched)
            self.assertNotIn("lte_watch.py", launched)
            self.assertNotIn("lte_decode.py", launched)
            self.assertFalse(os.path.exists(am_log))
        finally:
            lw_lock.close()
            deck_supervisor._release_all_shed_locks()


if __name__ == "__main__":
    unittest.main()
