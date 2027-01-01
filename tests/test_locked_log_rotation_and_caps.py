#!/usr/bin/env python3
"""Tests for locked cross-process log rotation, stale-lock recovery,
per-writer storage caps, and talk_ptt WAV quota pruning."""

import fcntl
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
BOOT_DIR = os.path.join(REPO_ROOT, "boot")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server
import deck_supervisor
import gnss_log
import modem_log
import sensor_daemon
import soak_sample
import talk_ptt
from state_io import RotatingJsonlWriter


def _assert_valid_jsonl(testcase, path):
    with open(path, "r", encoding="utf-8") as fh:
        lines = [ln for ln in fh.read().splitlines() if ln.strip()]
    testcase.assertGreater(len(lines), 0, f"Expected non-empty JSONL at {path}")
    return [json.loads(ln) for ln in lines]


class TestLockedLogRotationRace(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_rot_race_")
        self.addCleanup(shutil.rmtree, self.tmpdir, True)

    def test_concurrent_rotation_99deck_stage2_and_supervisor_60_trials(self):
        """60 concurrent trials across boot/99-deck.sh, boot/stage2-service.sh,
        and deck/deck_supervisor.py must yield 0 zero-byte .1 backups and 0 lost .2 backups."""
        trials = 60
        zero_byte_b1 = 0
        lost_b2 = 0
        inode_mismatches = 0
        leftover_locks = 0

        script_99 = os.path.join(BOOT_DIR, "99-deck.sh")
        script_s2 = os.path.join(BOOT_DIR, "stage2-service.sh")
        py_cmd = (
            "import sys; sys.path.insert(0, %r); "
            "import deck_supervisor; "
            "deck_supervisor.rotate_log(sys.argv[1], max_bytes=1024, max_backups=3)"
            % DECK_DIR
        )

        for trial in range(trials):
            tdir = os.path.join(self.tmpdir, f"t{trial}")
            os.makedirs(tdir, mode=0o700)
            log_path = os.path.join(tdir, "deck.log")
            b1_path = log_path + ".1"
            b2_path = log_path + ".2"
            lock_dir = log_path + ".rotate.lock"

            cur_payload = f"CURRENT_TRIAL_{trial}_" + ("A" * 4096) + "\n"
            prev_payload = f"PREVIOUS_TRIAL_{trial}_" + ("B" * 2048) + "\n"

            with open(log_path, "w", encoding="utf-8") as fh:
                fh.write(cur_payload)
            with open(b1_path, "w", encoding="utf-8") as fh:
                fh.write(prev_payload)
            orig_ino = os.stat(log_path).st_ino

            sh_99 = (
                f'DECK_BOOT_LIB_ONLY=1; . "{script_99}"; '
                f'rotate_log "{log_path}" 1024 3 30 5'
            )
            sh_s2 = (
                f'DECK_STAGE2_LIB_ONLY=1; . "{script_s2}"; '
                f'rotate_log "{log_path}" 1024 3 30 5'
            )

            p_py = subprocess.Popen(
                [sys.executable, "-c", py_cmd, log_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            p_99 = subprocess.Popen(
                ["sh", "-c", sh_99],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            p_s2 = subprocess.Popen(
                ["sh", "-c", sh_s2],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            for proc in (p_py, p_99, p_s2):
                out, err = proc.communicate(timeout=15)
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"Trial {trial} worker failed rc={proc.returncode}: {err.decode('utf-8', 'replace')}",
                )

            if os.stat(log_path).st_ino != orig_ino:
                inode_mismatches += 1
            if not os.path.isfile(b1_path) or os.path.getsize(b1_path) == 0:
                zero_byte_b1 += 1
            else:
                with open(b1_path, "r", encoding="utf-8") as fh:
                    self.assertIn(f"CURRENT_TRIAL_{trial}_", fh.read())

            if not os.path.isfile(b2_path) or os.path.getsize(b2_path) == 0:
                lost_b2 += 1
            else:
                with open(b2_path, "r", encoding="utf-8") as fh:
                    self.assertIn(f"PREVIOUS_TRIAL_{trial}_", fh.read())

            if os.path.exists(lock_dir):
                leftover_locks += 1

        self.assertEqual(zero_byte_b1, 0, f"Observed {zero_byte_b1}/{trials} zero-byte .1 backups")
        self.assertEqual(lost_b2, 0, f"Observed {lost_b2}/{trials} lost .2 backups")
        self.assertEqual(inode_mismatches, 0, f"Observed {inode_mismatches} inode changes")
        self.assertEqual(leftover_locks, 0, f"Observed {leftover_locks} leftover lock dirs")

    def test_stale_lock_reclaimed_by_deck_supervisor(self):
        log_path = os.path.join(self.tmpdir, "deck.log")
        lock_dir = log_path + ".rotate.lock"
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write("X" * 2048)

        os.mkdir(lock_dir, 0o700)
        old_ts = int(time.time()) - 120
        with open(os.path.join(lock_dir, "owner"), "w", encoding="utf-8") as fh:
            fh.write(f"999999 {old_ts}\n")
        os.utime(lock_dir, (old_ts, old_ts))

        rotated = deck_supervisor.rotate_log(
            log_path,
            max_bytes=512,
            max_backups=3,
            lock_stale_secs=10,
            lock_wait_secs=2,
        )
        self.assertTrue(rotated)
        self.assertEqual(os.path.getsize(log_path), 0)
        self.assertEqual(os.path.getsize(log_path + ".1"), 2048)
        self.assertFalse(os.path.exists(lock_dir))

    def test_stale_lock_reclaimed_by_99deck_boot_log_without_wedging(self):
        ch = os.path.join(self.tmpdir, "ch")
        log_dir = os.path.join(ch, "root", "deck", "logs")
        os.makedirs(log_dir, mode=0o700)
        os.chmod(ch, 0o755)
        os.chmod(os.path.join(ch, "root"), 0o700)
        os.chmod(os.path.join(ch, "root", "deck"), 0o700)
        host_log = os.path.join(log_dir, "deck.log")
        kmsg = os.path.join(self.tmpdir, "kmsg")
        with open(kmsg, "w", encoding="utf-8") as fh:
            fh.write("")
        with open(host_log, "w", encoding="utf-8") as fh:
            fh.write("OLD_BOOT_DATA_" + ("Y" * 512) + "\n")
        os.chmod(host_log, 0o600)

        lock_dir = host_log + ".rotate.lock"
        os.mkdir(lock_dir, 0o700)
        old_ts = int(time.time()) - 120
        with open(os.path.join(lock_dir, "owner"), "w", encoding="utf-8") as fh:
            fh.write(f"999999 {old_ts}\n")
        os.utime(lock_dir, (old_ts, old_ts))

        uid = os.getuid()
        script_99 = os.path.join(BOOT_DIR, "99-deck.sh")
        cmd = (
            f'DECK_BOOT_LIB_ONLY=1; . "{script_99}"; '
            f'CH="{ch}"; DECK_DIR="$CH/root/deck"; LOG_DIR="$DECK_DIR/logs"; '
            f'HOST_LOG="{host_log}"; KMSG="{kmsg}"; '
            f'LOG_MAX_BYTES=128; LOG_MAX_BACKUPS=3; '
            f'LOG_ROTATE_LOCK_STALE_SECS=10; LOG_ROTATE_LOCK_WAIT_SECS=2; '
            f'boot_log "[BOOT] recovered after stale lock" "{uid}"'
        )
        res = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse(os.path.exists(lock_dir))
        self.assertTrue(os.path.isfile(host_log + ".1"))
        with open(host_log + ".1", "r", encoding="utf-8") as fh:
            self.assertIn("OLD_BOOT_DATA_", fh.read())
        with open(host_log, "r", encoding="utf-8") as fh:
            self.assertIn("recovered after stale lock", fh.read())

    def test_symlink_lock_dir_refused_fail_closed(self):
        log_path = os.path.join(self.tmpdir, "deck.log")
        victim = os.path.join(self.tmpdir, "victim_dir")
        os.mkdir(victim, 0o700)
        sentinel = os.path.join(victim, "keep.txt")
        with open(sentinel, "w", encoding="utf-8") as fh:
            fh.write("keep")
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write("Z" * 1024)
        os.symlink(victim, log_path + ".rotate.lock")

        rotated = deck_supervisor.rotate_log(
            log_path, max_bytes=128, max_backups=3, lock_stale_secs=1, lock_wait_secs=0
        )
        self.assertFalse(rotated)
        self.assertTrue(os.path.isfile(sentinel))

    def _get_dead_pid(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=5)
        return proc.pid

    def test_owner_file_records_pid_monotonic_token_with_0600_mode(self):
        log_path = os.path.join(self.tmpdir, "owner_fmt.log")
        handle = deck_supervisor._acquire_rotate_lock(log_path, stale_secs=30, wait_secs=1)
        self.assertIsNotNone(handle)
        lock_dir, token = handle
        try:
            owner_path = os.path.join(lock_dir, "owner")
            self.assertTrue(os.path.isfile(owner_path))
            self.assertFalse(os.path.islink(owner_path))
            mode = os.stat(owner_path).st_mode & 0o777
            self.assertEqual(mode, 0o600)
            with open(owner_path, "r", encoding="utf-8") as fh:
                parts = fh.read().strip().split()
            self.assertEqual(len(parts), 4)
            self.assertEqual(int(parts[0]), os.getpid())
            self.assertGreaterEqual(int(parts[1]), 0)
            self.assertEqual(parts[2], token)
            expected_boot_id = deck_supervisor._read_boot_id() or "-"
            self.assertEqual(parts[3], expected_boot_id)
        finally:
            released = deck_supervisor._release_rotate_lock(
                lock_dir, expected_pid=os.getpid(), expected_token=token
            )
            self.assertTrue(released)
            self.assertFalse(os.path.exists(lock_dir))

    def test_forward_wall_clock_step_does_not_reclaim_active_lock(self):
        log_path = os.path.join(self.tmpdir, "fwd_step.log")
        lock_dir = log_path + ".rotate.lock"
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write("F" * 2048)

        os.mkdir(lock_dir, 0o700)
        mono_now = int(deck_supervisor._read_monotonic_uptime())
        owner_content = f"{os.getpid()} {mono_now} active_tok_fwd\n"
        with open(os.path.join(lock_dir, "owner"), "w", encoding="utf-8") as fh:
            fh.write(owner_content)
        # Simulate a +24h forward SNTP wall-clock step relative to lock_dir mtime
        old_wall = time.time() - 86400
        os.utime(lock_dir, (old_wall, old_wall))

        with mock.patch.object(deck_supervisor.time, "time", return_value=time.time() + 100000):
            self.assertFalse(deck_supervisor._rotate_lock_is_stale(lock_dir, 30))
            rotated = deck_supervisor.rotate_log(
                log_path, max_bytes=512, max_backups=3, lock_stale_secs=30, lock_wait_secs=0
            )
        self.assertFalse(rotated)
        self.assertTrue(os.path.isdir(lock_dir))
        with open(os.path.join(lock_dir, "owner"), "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), owner_content)
        self.assertEqual(os.path.getsize(log_path), 2048)

    def test_backward_clock_step_with_dead_pid_and_future_ts_reclaims_immediately(self):
        log_path = os.path.join(self.tmpdir, "bwd_dead.log")
        lock_dir = log_path + ".rotate.lock"
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write("D" * 2048)

        dead_pid = self._get_dead_pid()
        os.mkdir(lock_dir, 0o700)
        future_mono = int(deck_supervisor._read_monotonic_uptime()) + 99999
        with open(os.path.join(lock_dir, "owner"), "w", encoding="utf-8") as fh:
            fh.write(f"{dead_pid} {future_mono} dead_tok\n")
        future_wall = time.time() + 99999
        os.utime(lock_dir, (future_wall, future_wall))

        t0 = time.monotonic()
        rotated = deck_supervisor.rotate_log(
            log_path, max_bytes=512, max_backups=3, lock_stale_secs=30, lock_wait_secs=5
        )
        elapsed = time.monotonic() - t0
        self.assertTrue(rotated)
        self.assertLess(elapsed, 0.5, f"Dead-PID lock took too long to reclaim: {elapsed:.3f}s")
        self.assertEqual(os.path.getsize(log_path), 0)
        self.assertEqual(os.path.getsize(log_path + ".1"), 2048)
        self.assertFalse(os.path.exists(lock_dir))

    def test_zombie_pid_lock_reclaimed_immediately(self):
        log_path = os.path.join(self.tmpdir, "zombie.log")
        lock_dir = log_path + ".rotate.lock"
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write("Z" * 2048)

        # Spawn a child and do not wait() so it remains a zombie in /proc/<pid>/stat
        zproc = subprocess.Popen([sys.executable, "-c", "pass"])
        self.addCleanup(zproc.wait)
        stat_path = f"/proc/{zproc.pid}/stat"
        became_zombie = False
        for _ in range(100):
            try:
                with open(stat_path, "r", encoding="utf-8") as fh:
                    txt = fh.read()
                rparen = txt.rfind(")")
                if rparen != -1 and txt[rparen + 1 :].split()[0] == "Z":
                    became_zombie = True
                    break
            except OSError:
                break
            time.sleep(0.02)
        self.assertTrue(became_zombie, "Helper child did not enter zombie state")

        os.mkdir(lock_dir, 0o700)
        future_mono = int(deck_supervisor._read_monotonic_uptime()) + 99999
        with open(os.path.join(lock_dir, "owner"), "w", encoding="utf-8") as fh:
            fh.write(f"{zproc.pid} {future_mono} zombie_tok\n")

        self.assertFalse(deck_supervisor._pid_is_alive(zproc.pid))
        self.assertTrue(deck_supervisor._rotate_lock_is_stale(lock_dir, 30))

        t0 = time.monotonic()
        rotated = deck_supervisor.rotate_log(
            log_path, max_bytes=512, max_backups=3, lock_stale_secs=30, lock_wait_secs=5
        )
        elapsed = time.monotonic() - t0
        self.assertTrue(rotated)
        self.assertLess(elapsed, 0.5)
        self.assertEqual(os.path.getsize(log_path), 0)
        self.assertEqual(os.path.getsize(log_path + ".1"), 2048)
        self.assertFalse(os.path.exists(lock_dir))

    def test_release_verifies_ownership_and_leaves_foreign_lock_intact(self):
        log_path = os.path.join(self.tmpdir, "ownership.log")
        handle = deck_supervisor._acquire_rotate_lock(log_path, stale_secs=30, wait_secs=1)
        self.assertIsNotNone(handle)
        lock_dir, tok_a = handle

        # Simulate Process B reclaiming lock_dir and installing its own lock + owner token
        reclaimed = lock_dir + ".sim_reclaim"
        os.rename(lock_dir, reclaimed)
        shutil.rmtree(reclaimed)
        os.mkdir(lock_dir, 0o700)
        foreign_owner = f"{os.getpid()} {int(deck_supervisor._read_monotonic_uptime())} foreign_tok_b\n"
        with open(os.path.join(lock_dir, "owner"), "w", encoding="utf-8") as fh:
            fh.write(foreign_owner)

        # Process A's release must NOT delete Process B's lock
        released = deck_supervisor._release_rotate_lock(
            lock_dir, expected_pid=os.getpid(), expected_token=tok_a
        )
        self.assertFalse(released)
        self.assertTrue(os.path.isdir(lock_dir))
        with open(os.path.join(lock_dir, "owner"), "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), foreign_owner)

        # Symlinked owner file must also refuse release fail-closed
        os.unlink(os.path.join(lock_dir, "owner"))
        decoy = os.path.join(self.tmpdir, "decoy_owner")
        with open(decoy, "w", encoding="utf-8") as fh:
            fh.write(f"{os.getpid()} 1 {tok_a}\n")
        os.symlink(decoy, os.path.join(lock_dir, "owner"))
        self.assertFalse(
            deck_supervisor._release_rotate_lock(
                lock_dir, expected_pid=os.getpid(), expected_token=tok_a
            )
        )
        self.assertTrue(os.path.isdir(lock_dir))
        self.assertTrue(os.path.isfile(decoy))

    def test_legacy_two_field_owner_backward_compatibility(self):
        lock_dir = os.path.join(self.tmpdir, "legacy.rotate.lock")
        os.mkdir(lock_dir, 0o700)
        owner_path = os.path.join(lock_dir, "owner")

        # Dead PID with future epoch -> reclaimed immediately
        dead_pid = self._get_dead_pid()
        with open(owner_path, "w", encoding="utf-8") as fh:
            fh.write(f"{dead_pid} {int(time.time()) + 99999}\n")
        self.assertTrue(deck_supervisor._rotate_lock_is_stale(lock_dir, 30))

        # Live PID with old epoch -> respected (not reclaimed prematurely)
        with open(owner_path, "w", encoding="utf-8") as fh:
            fh.write(f"{os.getpid()} 1\n")
        self.assertFalse(deck_supervisor._rotate_lock_is_stale(lock_dir, 30))

        # Indeterminate PID -> falls back to directory mtime age
        with open(owner_path, "w", encoding="utf-8") as fh:
            fh.write("notapid 1\n")
        now_wall = time.time()
        os.utime(lock_dir, (now_wall, now_wall))
        self.assertFalse(deck_supervisor._rotate_lock_is_stale(lock_dir, 30))
        os.utime(lock_dir, (now_wall - 120, now_wall - 120))
        self.assertTrue(deck_supervisor._rotate_lock_is_stale(lock_dir, 30))

    def test_unreadable_proc_uptime_falls_back_to_time_monotonic(self):
        log_path = os.path.join(self.tmpdir, "no_uptime.log")
        with mock.patch.object(deck_supervisor, "PROC_UPTIME_PATH", "/nonexistent/proc/uptime"):
            val = deck_supervisor._read_monotonic_uptime()
            self.assertGreaterEqual(val, 0.0)
            handle = deck_supervisor._acquire_rotate_lock(log_path, stale_secs=30, wait_secs=1)
            self.assertIsNotNone(handle)
            lock_dir, tok = handle
            self.assertTrue(
                deck_supervisor._release_rotate_lock(
                    lock_dir, expected_pid=os.getpid(), expected_token=tok
                )
            )
            self.assertFalse(os.path.exists(lock_dir))

    def test_prior_boot_id_mismatch_reclaims_immediately_even_when_owner_mono_less_than_cur(self):
        """Early-boot crash loop: different boot_id with reused live PID and owner_mono < cur_mono."""
        log_path = os.path.join(self.tmpdir, "early_boot_crash.log")
        lock_dir = log_path + ".rotate.lock"
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write("E" * 2048)

        boot_id_file = os.path.join(self.tmpdir, "boot_id")
        with open(boot_id_file, "w", encoding="utf-8") as fh:
            fh.write("22222222-2222-2222-2222-222222222222\n")
        uptime_file = os.path.join(self.tmpdir, "uptime")
        with open(uptime_file, "w", encoding="utf-8") as fh:
            fh.write("15.00 10.00\n")

        os.mkdir(lock_dir, 0o700)
        with open(os.path.join(lock_dir, "owner"), "w", encoding="utf-8") as fh:
            fh.write(f"{os.getpid()} 10 prior_tok 11111111-1111-1111-1111-111111111111\n")

        with mock.patch.object(deck_supervisor, "PROC_BOOT_ID_PATH", boot_id_file), mock.patch.object(
            deck_supervisor, "PROC_UPTIME_PATH", uptime_file
        ):
            self.assertTrue(deck_supervisor._rotate_lock_is_stale(lock_dir, 30))
            t0 = time.monotonic()
            rotated = deck_supervisor.rotate_log(
                log_path, max_bytes=512, max_backups=3, lock_stale_secs=30, lock_wait_secs=5
            )
            elapsed = time.monotonic() - t0

        self.assertTrue(rotated)
        self.assertLess(elapsed, 0.5, f"Prior-boot lock took too long to reclaim: {elapsed:.3f}s")
        self.assertEqual(os.path.getsize(log_path), 0)
        self.assertEqual(os.path.getsize(log_path + ".1"), 2048)
        self.assertFalse(os.path.exists(lock_dir))

    def test_prior_boot_3field_monotonic_regression_reclaims_immediately(self):
        """Legacy 3-field lock from long-uptime prior boot with reused live PID and owner_mono > cur_mono + 1."""
        log_path = os.path.join(self.tmpdir, "mono_reset.log")
        lock_dir = log_path + ".rotate.lock"
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write("M" * 2048)

        uptime_file = os.path.join(self.tmpdir, "uptime_reset")
        with open(uptime_file, "w", encoding="utf-8") as fh:
            fh.write("15.00 10.00\n")

        os.mkdir(lock_dir, 0o700)
        with open(os.path.join(lock_dir, "owner"), "w", encoding="utf-8") as fh:
            fh.write(f"{os.getpid()} 86400 prior_3field_tok\n")
        old_wall = time.time() - 86400 * 365
        os.utime(lock_dir, (old_wall, old_wall))

        with mock.patch.object(deck_supervisor, "PROC_UPTIME_PATH", uptime_file):
            self.assertTrue(deck_supervisor._rotate_lock_is_stale(lock_dir, 30))
            t0 = time.monotonic()
            rotated = deck_supervisor.rotate_log(
                log_path, max_bytes=512, max_backups=3, lock_stale_secs=30, lock_wait_secs=5
            )
            elapsed = time.monotonic() - t0

        self.assertTrue(rotated)
        self.assertLess(elapsed, 0.5, f"Monotonic-reset lock took too long to reclaim: {elapsed:.3f}s")
        self.assertEqual(os.path.getsize(log_path), 0)
        self.assertEqual(os.path.getsize(log_path + ".1"), 2048)
        self.assertFalse(os.path.exists(lock_dir))

    def test_same_boot_active_lock_with_1s_skew_is_respected(self):
        """Same-boot active lock with matching boot_id and owner_mono == cur_mono + 1 is not reclaimed."""
        log_path = os.path.join(self.tmpdir, "skew_1s.log")
        lock_dir = log_path + ".rotate.lock"
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write("S" * 2048)

        boot_id_file = os.path.join(self.tmpdir, "boot_id_same")
        with open(boot_id_file, "w", encoding="utf-8") as fh:
            fh.write("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\n")
        uptime_file = os.path.join(self.tmpdir, "uptime_same")
        with open(uptime_file, "w", encoding="utf-8") as fh:
            fh.write("15.00 10.00\n")

        os.mkdir(lock_dir, 0o700)
        owner_content = f"{os.getpid()} 16 same_boot_tok aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\n"
        with open(os.path.join(lock_dir, "owner"), "w", encoding="utf-8") as fh:
            fh.write(owner_content)
        old_wall = time.time() - 86400
        os.utime(lock_dir, (old_wall, old_wall))

        with mock.patch.object(deck_supervisor, "PROC_BOOT_ID_PATH", boot_id_file), mock.patch.object(
            deck_supervisor, "PROC_UPTIME_PATH", uptime_file
        ):
            self.assertFalse(deck_supervisor._rotate_lock_is_stale(lock_dir, 30))
            rotated = deck_supervisor.rotate_log(
                log_path, max_bytes=512, max_backups=3, lock_stale_secs=30, lock_wait_secs=0
            )

        self.assertFalse(rotated)
        self.assertTrue(os.path.isdir(lock_dir))
        with open(os.path.join(lock_dir, "owner"), "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), owner_content)
        self.assertEqual(os.path.getsize(log_path), 2048)

    def test_unreadable_boot_id_writes_dash_and_falls_back_cleanly(self):
        """When PROC_BOOT_ID_PATH is unreadable, write '-' and fall back to PID, monotonic reset, and age."""
        log_path = os.path.join(self.tmpdir, "no_boot_id.log")
        uptime_file = os.path.join(self.tmpdir, "uptime_noboot")
        with open(uptime_file, "w", encoding="utf-8") as fh:
            fh.write("100.00 50.00\n")

        with mock.patch.object(
            deck_supervisor, "PROC_BOOT_ID_PATH", "/nonexistent/proc/sys/kernel/random/boot_id"
        ), mock.patch.object(deck_supervisor, "PROC_UPTIME_PATH", uptime_file):
            handle = deck_supervisor._acquire_rotate_lock(log_path, stale_secs=30, wait_secs=1)
            self.assertIsNotNone(handle)
            lock_dir, tok = handle
            owner_path = os.path.join(lock_dir, "owner")
            mode = os.stat(owner_path).st_mode & 0o777
            self.assertEqual(mode, 0o600)
            with open(owner_path, "r", encoding="utf-8") as fh:
                parts = fh.read().strip().split()
            self.assertEqual(len(parts), 4)
            self.assertEqual(parts[3], "-")
            # Fresh same-boot lock with '-' is respected
            self.assertFalse(deck_supervisor._rotate_lock_is_stale(lock_dir, 30))
            # Monotonic regression still reclaims when boot_id is '-'
            with open(owner_path, "w", encoding="utf-8") as fh:
                fh.write(f"{os.getpid()} 5000 {tok} -\n")
            self.assertTrue(deck_supervisor._rotate_lock_is_stale(lock_dir, 30))
            # Staleness age still reclaims when boot_id is '-'
            with open(owner_path, "w", encoding="utf-8") as fh:
                fh.write(f"{os.getpid()} 50 {tok} -\n")
            self.assertTrue(deck_supervisor._rotate_lock_is_stale(lock_dir, 30))
            # Dead PID still reclaims when boot_id is '-'
            dead_pid = self._get_dead_pid()
            with open(owner_path, "w", encoding="utf-8") as fh:
                fh.write(f"{dead_pid} 100 {tok} -\n")
            self.assertTrue(deck_supervisor._rotate_lock_is_stale(lock_dir, 30))
            # Restore valid owner for ownership-verified release
            with open(owner_path, "w", encoding="utf-8") as fh:
                fh.write(f"{os.getpid()} 100 {tok} -\n")
            self.assertTrue(
                deck_supervisor._release_rotate_lock(
                    lock_dir, expected_pid=os.getpid(), expected_token=tok
                )
            )
            self.assertFalse(os.path.exists(lock_dir))


class TestPerWriterStorageCaps(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_caps_test_")
        self.addCleanup(shutil.rmtree, self.tmpdir, True)

    def test_shared_rotating_writer_aggregate_cap_and_thread_safety(self):
        log_path = os.path.join(self.tmpdir, "shared.jsonl")
        writer = RotatingJsonlWriter(
            log_path,
            max_total_bytes=1200,
            backup_count=2,
            keep_open=False,
            compact=True,
        )
        errors = []

        def worker(tid):
            try:
                for i in range(25):
                    writer.append({"t": tid, "i": i, "pad": "p" * 40})
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertLessEqual(writer.total_bytes(), 1200)
        _assert_valid_jsonl(self, log_path)

    def test_sensor_daemon_rotates_under_byte_cap(self):
        log_path = os.path.join(self.tmpdir, "sensors.jsonl")
        cap = 500
        writer = sensor_daemon.open_log_writer(path=log_path, max_bytes=cap, backup_count=1)
        try:
            for i in range(40):
                sensor_daemon.emit(
                    writer,
                    {"ts": 1000.0 + i, "type": "sensor_tick", "accel": {"n": i, "max_abs": 1.2, "last": i}},
                )
        finally:
            writer.close()

        self.assertTrue(os.path.isfile(log_path))
        self.assertTrue(os.path.isfile(log_path + ".1"))
        self.assertFalse(os.path.exists(log_path + ".2"))
        self.assertLessEqual(os.path.getsize(log_path), cap)
        self.assertLessEqual(os.path.getsize(log_path + ".1"), cap)
        self.assertLessEqual(writer.total_bytes(), cap * 2)
        rows = _assert_valid_jsonl(self, log_path)
        self.assertEqual(rows[-1]["accel"]["n"], 39)

    def test_gnss_and_modem_daemons_rotate_under_byte_cap(self):
        gnss_path = os.path.join(self.tmpdir, "gnss.jsonl")
        modem_path = os.path.join(self.tmpdir, "modem.jsonl")
        cap = 450

        gw = gnss_log.open_log_writer(path=gnss_path, max_bytes=cap, backup_count=1)
        mw = modem_log.open_log_writer(path=modem_path, max_bytes=cap, backup_count=1)
        try:
            for i in range(30):
                gnss_log.emit(gw, {"type": "nofix", "seq": i, "src": "dumpsys_location"})
                modem_log.emit(mw, {"type": "snapshot", "seq": i, "note": "m" * 30})
        finally:
            gw.close()
            mw.close()

        for p, w in ((gnss_path, gw), (modem_path, mw)):
            self.assertTrue(os.path.isfile(p))
            self.assertTrue(os.path.isfile(p + ".1"))
            self.assertLessEqual(os.path.getsize(p), cap)
            self.assertLessEqual(os.path.getsize(p + ".1"), cap)
            self.assertLessEqual(w.total_bytes(), cap * 2)
            _assert_valid_jsonl(self, p)

    def test_talk_ptt_rotates_talk_and_alerts_jsonl(self):
        talk_path = os.path.join(self.tmpdir, "talk.jsonl")
        alerts_path = os.path.join(self.tmpdir, "alerts.jsonl")
        cap = 450
        for i in range(30):
            talk_ptt.append_talk_jsonl(
                {"ts": 100.0 + i, "type": "talk", "seq": i, "wav": f"/data/local/talk/talk_{i}.wav"},
                path=talk_path,
                max_bytes=cap,
                backup_count=1,
            )
            talk_ptt.append_alerts_jsonl(
                {"ts": 100.0 + i, "type": "talk", "seq": i, "detail": "ptt release " + ("d" * 25)},
                path=alerts_path,
                max_bytes=cap,
                backup_count=1,
            )

        for p in (talk_path, alerts_path):
            self.assertTrue(os.path.isfile(p))
            self.assertTrue(os.path.isfile(p + ".1"))
            self.assertLessEqual(os.path.getsize(p), cap)
            self.assertLessEqual(os.path.getsize(p + ".1"), cap)
            rows = _assert_valid_jsonl(self, p)
            self.assertEqual(rows[-1]["seq"], 29)

    def test_deck_server_actlog_rotates_under_byte_cap(self):
        actlog_path = os.path.join(self.tmpdir, "actlog.jsonl")
        cap = 500
        for i in range(30):
            deck_server.append_actlog(
                {"ts": 200.0 + i, "action": "ping", "seq": i, "result": {"ok": True, "pad": "r" * 20}},
                path=actlog_path,
                max_bytes=cap,
                backup_count=1,
            )

        self.assertTrue(os.path.isfile(actlog_path))
        self.assertTrue(os.path.isfile(actlog_path + ".1"))
        self.assertLessEqual(os.path.getsize(actlog_path), cap)
        self.assertLessEqual(os.path.getsize(actlog_path + ".1"), cap)
        rows = _assert_valid_jsonl(self, actlog_path)
        self.assertEqual(rows[-1]["seq"], 29)

    def test_soak_sample_rotates_under_byte_cap(self):
        soak_path = os.path.join(self.tmpdir, "soak.log")
        cap = 300
        for i in range(30):
            soak_sample.write_sample(
                f"2026-12-19 10:00:{i:02d} TOTPIL=12345K avail=512M 100=1234K",
                path=soak_path,
                max_bytes=cap,
                backup_count=2,
            )

        self.assertTrue(os.path.isfile(soak_path))
        self.assertTrue(os.path.isfile(soak_path + ".1"))
        self.assertTrue(os.path.isfile(soak_path + ".2"))
        self.assertFalse(os.path.exists(soak_path + ".3"))
        self.assertLessEqual(os.path.getsize(soak_path), cap)
        self.assertLessEqual(os.path.getsize(soak_path + ".1"), cap)
        self.assertLessEqual(os.path.getsize(soak_path + ".2"), cap)

    def test_bcb_hygiene_rotates_bcb_log_file_under_lock(self):
        log_dir = os.path.join(self.tmpdir, "bcb_logs")
        os.makedirs(log_dir, mode=0o700)
        bcb_log_file = os.path.join(log_dir, "bcb.log")
        uid = os.getuid()
        bcb_script = os.path.join(BOOT_DIR, "bcb_hygiene.sh")

        cmd = (
            f'BCB_HYGIENE_LIB_ONLY=1; BCB_EXPECTED_UID="{uid}"; '
            f'BCB_LOG_FILE="{bcb_log_file}"; BCB_KMSG_PATH=""; '
            f'BCB_LOG_MAX_BYTES=128; BCB_LOG_MAX_BACKUPS=2; '
            f'. "{bcb_script}"; '
            f'i=1; while [ "$i" -le 12 ]; do '
            f'  bcb_log "entry_$i AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"; '
            f'  i=$((i + 1)); '
            f'done'
        )
        res = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(os.path.isfile(bcb_log_file))
        self.assertTrue(os.path.isfile(bcb_log_file + ".1"))
        self.assertTrue(os.path.isfile(bcb_log_file + ".2"))
        self.assertFalse(os.path.exists(bcb_log_file + ".3"))
        self.assertFalse(os.path.exists(bcb_log_file + ".rotate.lock"))
        self.assertLessEqual(os.path.getsize(bcb_log_file), 256)
        self.assertLessEqual(os.path.getsize(bcb_log_file + ".1"), 256)


class TestTalkPttWavQuota(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_wav_quota_")
        self.addCleanup(shutil.rmtree, self.tmpdir, True)

    def _make_wav(self, name, size_bytes, mtime):
        path = os.path.join(self.tmpdir, name)
        with open(path, "wb") as fh:
            fh.write(b"\x00" * size_bytes)
        os.utime(path, (mtime, mtime))
        return path

    def test_prunes_oldest_completed_wavs_to_byte_cap_and_protects_active(self):
        base_t = 1700000000
        w1 = self._make_wav("talk_1001.wav", 400, base_t + 1)
        w2 = self._make_wav("talk_1002.wav", 400, base_t + 2)
        w3 = self._make_wav("talk_1003.wav", 400, base_t + 3)
        active_w = self._make_wav("talk_1004.wav", 400, base_t + 4)
        other = self._make_wav("notes.txt", 900, base_t)

        # Total WAVs = 1600 B, cap = 800 B -> must prune w1 and w2, keep w3 and active_w
        pruned = talk_ptt.prune_talk_wavs(
            talk_dir=self.tmpdir,
            max_bytes=800,
            max_files=50,
            active_path=active_w,
        )
        self.assertEqual(pruned, [w1, w2])
        self.assertFalse(os.path.exists(w1))
        self.assertFalse(os.path.exists(w2))
        self.assertTrue(os.path.isfile(w3))
        self.assertTrue(os.path.isfile(active_w))
        self.assertTrue(os.path.isfile(other))

        # Even if cap is smaller than active_w alone, active_w must NEVER be deleted
        pruned2 = talk_ptt.prune_talk_wavs(
            talk_dir=self.tmpdir,
            max_bytes=100,
            max_files=1,
            active_path=active_w,
        )
        self.assertEqual(pruned2, [w3])
        self.assertFalse(os.path.exists(w3))
        self.assertTrue(os.path.isfile(active_w))

    def test_prunes_by_file_count_cap(self):
        base_t = 1700000000
        wavs = [self._make_wav(f"talk_{1000 + i}.wav", 100, base_t + i) for i in range(5)]
        pruned = talk_ptt.prune_talk_wavs(
            talk_dir=self.tmpdir,
            max_bytes=100000,
            max_files=2,
            active_path=None,
        )
        self.assertEqual(pruned, wavs[:3])
        for p in wavs[:3]:
            self.assertFalse(os.path.exists(p))
        for p in wavs[3:]:
            self.assertTrue(os.path.isfile(p))

    def test_start_and_stop_rec_prune_old_wavs_and_rotate_logs(self):
        talk_dir = os.path.join(self.tmpdir, "talk")
        os.makedirs(talk_dir)
        base_t = 1700000000
        old1 = os.path.join(talk_dir, "talk_100.wav")
        old2 = os.path.join(talk_dir, "talk_101.wav")
        for idx, p in enumerate((old1, old2)):
            with open(p, "wb") as fh:
                fh.write(b"\x01" * 300)
            os.utime(p, (base_t + idx, base_t + idx))

        fake_proc = mock.MagicMock()

        def fake_popen(cmd, **_kwargs):
            # Simulate tinycap creating the active WAV file
            with open(cmd[1], "wb") as fh:
                fh.write(b"\x02" * 300)
            return fake_proc

        orig = {
            "TALK_DIR": talk_ptt.TALK_DIR,
            "TALK_JSONL": talk_ptt.TALK_JSONL,
            "ALERTS": talk_ptt.ALERTS,
            "ALSA_LOCK": talk_ptt.ALSA_LOCK,
            "TALK_MAX_BYTES": talk_ptt.TALK_MAX_BYTES,
            "TALK_MAX_FILES": talk_ptt.TALK_MAX_FILES,
        }
        try:
            talk_ptt.TALK_DIR = talk_dir
            talk_ptt.TALK_JSONL = os.path.join(self.tmpdir, "talk.jsonl")
            talk_ptt.ALERTS = os.path.join(self.tmpdir, "alerts.jsonl")
            talk_ptt.ALSA_LOCK = os.path.join(self.tmpdir, "alsa.lock")
            talk_ptt.TALK_MAX_BYTES = 500
            talk_ptt.TALK_MAX_FILES = 10

            with mock.patch.object(talk_ptt.subprocess, "Popen", side_effect=fake_popen):
                talk_ptt.start_rec(200.0)
                active_wav = talk_ptt.rec_path
                self.assertTrue(os.path.isfile(active_wav))
                talk_ptt.stop_rec(202.0, "ts-up")

            self.assertFalse(os.path.exists(old1))
            self.assertFalse(os.path.exists(old2))
            self.assertTrue(os.path.isfile(active_wav))
            _assert_valid_jsonl(self, talk_ptt.TALK_JSONL)
            _assert_valid_jsonl(self, talk_ptt.ALERTS)
        finally:
            for k, v in orig.items():
                setattr(talk_ptt, k, v)

    def test_append_alerts_jsonl_returns_false_on_flock_timeout(self):
        alerts_path = os.path.join(self.tmpdir, "alerts.jsonl")
        lock_path = alerts_path + ".lock"
        stderr_buf = io.StringIO()

        with open(lock_path, "a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with mock.patch.object(talk_ptt.sys, "stderr", stderr_buf):
                    ok = talk_ptt.append_alerts_jsonl(
                        {"ts": 100.0, "type": "talk", "detail": "contended"},
                        path=alerts_path,
                        lock_timeout=0.05,
                    )
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

        self.assertFalse(ok)
        self.assertIn("alerts ledger write failed", stderr_buf.getvalue())
        self.assertFalse(os.path.exists(alerts_path))

        # Once the lock is released, subsequent writes succeed and return True.
        self.assertTrue(
            talk_ptt.append_alerts_jsonl(
                {"ts": 101.0, "type": "talk", "detail": "recovered"},
                path=alerts_path,
                lock_timeout=0.2,
            )
        )
        rows = _assert_valid_jsonl(self, alerts_path)
        self.assertEqual(rows[-1]["detail"], "recovered")

    def test_append_talk_jsonl_returns_false_on_oserror_even_with_broken_stderr(self):
        # Directory path triggers a real IsADirectoryError (OSError) when opened for append.
        bad_path = os.path.join(self.tmpdir, "not_a_file")
        os.makedirs(bad_path)

        class _BrokenStderr:
            def write(self, _msg):
                raise ValueError("I/O operation on closed file")

        with mock.patch.object(talk_ptt.sys, "stderr", _BrokenStderr()):
            ok = talk_ptt.append_talk_jsonl({"ts": 100.0, "type": "init"}, path=bad_path)

        self.assertFalse(ok)

    def test_stop_rec_under_alerts_lock_timeout_and_shutdown_prunes_and_releases_locks(self):
        for why in ("ts-up", "shutdown"):
            with self.subTest(why=why):
                case_dir = os.path.join(self.tmpdir, f"lock_timeout_{why}")
                talk_dir = os.path.join(case_dir, "talk")
                os.makedirs(talk_dir)
                base_t = 1700001000
                old_wavs = []
                for idx in range(4):
                    p = os.path.join(talk_dir, f"talk_{100 + idx}.wav")
                    with open(p, "wb") as fh:
                        fh.write(b"\x01" * 200)
                    os.utime(p, (base_t + idx, base_t + idx))
                    old_wavs.append(p)

                fake_proc = mock.MagicMock()

                def fake_popen(cmd, **_kwargs):
                    with open(cmd[1], "wb") as fh:
                        fh.write(b"\x02" * 200)
                    return fake_proc

                alerts_path = os.path.join(case_dir, "alerts.jsonl")
                alerts_lock_path = alerts_path + ".lock"
                talk_path = os.path.join(case_dir, "talk.jsonl")
                alsa_lock_path = os.path.join(case_dir, "alsa.lock")

                orig = {
                    "TALK_DIR": talk_ptt.TALK_DIR,
                    "TALK_JSONL": talk_ptt.TALK_JSONL,
                    "ALERTS": talk_ptt.ALERTS,
                    "ALSA_LOCK": talk_ptt.ALSA_LOCK,
                    "ALERTS_LOCK_TIMEOUT": talk_ptt.ALERTS_LOCK_TIMEOUT,
                    "TALK_MAX_BYTES": talk_ptt.TALK_MAX_BYTES,
                    "TALK_MAX_FILES": talk_ptt.TALK_MAX_FILES,
                }
                stderr_buf = io.StringIO()
                try:
                    talk_ptt.TALK_DIR = talk_dir
                    talk_ptt.TALK_JSONL = talk_path
                    talk_ptt.ALERTS = alerts_path
                    talk_ptt.ALSA_LOCK = alsa_lock_path
                    talk_ptt.ALERTS_LOCK_TIMEOUT = 0.05
                    talk_ptt.TALK_MAX_BYTES = 100000
                    talk_ptt.TALK_MAX_FILES = 2

                    with open(alerts_lock_path, "a+", encoding="utf-8") as lock_fh:
                        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        try:
                            with mock.patch.object(talk_ptt.subprocess, "Popen", side_effect=fake_popen), \
                                    mock.patch.object(talk_ptt.sys, "stderr", stderr_buf):
                                talk_ptt.start_rec(300.0)
                                active_wav = talk_ptt.rec_path
                                self.assertTrue(os.path.isfile(active_wav))
                                talk_ptt.stop_rec(302.0, why)
                        finally:
                            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

                    # Daemon state and ALSA lock must be cleanly released.
                    self.assertFalse(talk_ptt.active)
                    self.assertIsNone(talk_ptt.rec_proc)
                    self.assertIsNone(talk_ptt.rec_path)
                    self.assertIsNone(talk_ptt.alsa_lock_fh)
                    with open(alsa_lock_path, "r+", encoding="utf-8") as check_fh:
                        fcntl.flock(check_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(check_fh.fileno(), fcntl.LOCK_UN)

                    # talk.jsonl was written and WAV files were pruned to cap (2 files).
                    rows = _assert_valid_jsonl(self, talk_path)
                    self.assertEqual(rows[-1]["why"], why)
                    remaining = sorted(
                        n for n in os.listdir(talk_dir) if n.startswith("talk_") and n.endswith(".wav")
                    )
                    self.assertLessEqual(len(remaining), 2)
                    self.assertTrue(os.path.isfile(active_wav))
                    self.assertIn("alerts ledger write failed", stderr_buf.getvalue())
                finally:
                    talk_ptt._release_alsa_lock()
                    for k, v in orig.items():
                        setattr(talk_ptt, k, v)

    def test_stop_rec_isolates_talk_jsonl_oserror_and_missing_wav(self):
        case_dir = os.path.join(self.tmpdir, "talk_oserror")
        talk_dir = os.path.join(case_dir, "talk")
        bad_talk_jsonl = os.path.join(case_dir, "talk_jsonl_dir")
        os.makedirs(talk_dir)
        os.makedirs(bad_talk_jsonl)
        base_t = 1700002000
        old_wavs = []
        for idx in range(3):
            p = os.path.join(talk_dir, f"talk_{200 + idx}.wav")
            with open(p, "wb") as fh:
                fh.write(b"\x01" * 200)
            os.utime(p, (base_t + idx, base_t + idx))
            old_wavs.append(p)

        fake_proc = mock.MagicMock()

        def fake_popen(cmd, **_kwargs):
            # Intentionally do NOT create cmd[1] so os.path.getsize() hits OSError/missing file.
            return fake_proc

        alerts_path = os.path.join(case_dir, "alerts.jsonl")
        alsa_lock_path = os.path.join(case_dir, "alsa.lock")

        orig = {
            "TALK_DIR": talk_ptt.TALK_DIR,
            "TALK_JSONL": talk_ptt.TALK_JSONL,
            "ALERTS": talk_ptt.ALERTS,
            "ALSA_LOCK": talk_ptt.ALSA_LOCK,
            "TALK_MAX_BYTES": talk_ptt.TALK_MAX_BYTES,
            "TALK_MAX_FILES": talk_ptt.TALK_MAX_FILES,
        }
        stderr_buf = io.StringIO()
        try:
            talk_ptt.TALK_DIR = talk_dir
            talk_ptt.TALK_JSONL = bad_talk_jsonl
            talk_ptt.ALERTS = alerts_path
            talk_ptt.ALSA_LOCK = alsa_lock_path
            talk_ptt.TALK_MAX_BYTES = 100000
            talk_ptt.TALK_MAX_FILES = 1

            with mock.patch.object(talk_ptt.subprocess, "Popen", side_effect=fake_popen), \
                    mock.patch.object(talk_ptt.sys, "stderr", stderr_buf):
                talk_ptt.start_rec(400.0)
                talk_ptt.stop_rec(401.5, "fp-gap")

            # alerts.jsonl still written with bytes=0 despite talk.jsonl OSError.
            rows = _assert_valid_jsonl(self, alerts_path)
            self.assertEqual(len(rows), 1)
            self.assertIn("bytes=0", rows[0]["detail"])
            self.assertIn("talk ledger write failed", stderr_buf.getvalue())

            # Old WAV files still pruned down to max_files=1.
            remaining = [
                n for n in os.listdir(talk_dir) if n.startswith("talk_") and n.endswith(".wav")
            ]
            self.assertEqual(len(remaining), 1)
            self.assertTrue(os.path.isfile(old_wavs[-1]))
            self.assertFalse(talk_ptt.active)
            self.assertIsNone(talk_ptt.alsa_lock_fh)
        finally:
            talk_ptt._release_alsa_lock()
            for k, v in orig.items():
                setattr(talk_ptt, k, v)


if __name__ == "__main__":
    unittest.main()
