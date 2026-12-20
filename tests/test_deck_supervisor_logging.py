import errno
import fcntl
import io
import os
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


class TestDeckSupervisorLogging(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def test_default_log_path_is_unified(self):
        self.assertEqual(deck_supervisor.LOG, "/root/deck/logs/deck.log")
        self.assertEqual(deck_supervisor.LOG_MAX_BYTES, 2 * 1024 * 1024)
        self.assertEqual(deck_supervisor.LOG_MAX_BACKUPS, 3)

    def test_ensure_log_dir_creates_missing_dir_with_0700(self):
        log_dir = os.path.join(self.tmpdir.name, "nested", "logs")
        log_path = os.path.join(log_dir, "deck.log")
        self.assertFalse(os.path.exists(log_dir))

        returned = deck_supervisor.ensure_log_dir(log_path)
        self.assertEqual(returned, log_path)
        self.assertTrue(os.path.isdir(log_dir))
        self.assertEqual(stat.S_IMODE(os.stat(log_dir).st_mode), 0o700)

    def test_write_log_creates_missing_dir_and_flushes(self):
        log_path = os.path.join(self.tmpdir.name, "missing_dir", "deck.log")
        kmsg_path = os.path.join(self.tmpdir.name, "kmsg")
        ok = deck_supervisor.write_log(
            "[SUP] started",
            log_path=log_path,
            max_bytes=4096,
            max_backups=3,
            kmsg_path=kmsg_path,
        )
        self.assertTrue(ok)
        with open(log_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "[SUP] started\n")

    def test_rotate_log_copy_truncate_preserves_inode_and_caps_backups(self):
        log_dir = os.path.join(self.tmpdir.name, "logs")
        log_path = os.path.join(log_dir, "deck.log")
        deck_supervisor.ensure_log_dir(log_path)

        # Simulate a long-lived daemon holding an open O_APPEND file descriptor
        with open(log_path, "a", encoding="utf-8") as daemon_fd:
            orig_inode = os.stat(log_path).st_ino
            for i in range(6):
                daemon_fd.write("DAEMON_EVENT_%d_%s\n" % (i, "X" * 80))
                daemon_fd.flush()
                rotated = deck_supervisor.rotate_log(
                    log_path, max_bytes=64, max_backups=3
                )
                self.assertTrue(rotated)
                self.assertEqual(os.stat(log_path).st_ino, orig_inode)
                self.assertEqual(os.path.getsize(log_path), 0)

            # Subsequent write through the same open FD lands at offset 0 of deck.log
            daemon_fd.write("AFTER_ROTATION\n")
            daemon_fd.flush()

        with open(log_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "AFTER_ROTATION\n")

        self.assertTrue(os.path.isfile(log_path + ".1"))
        self.assertTrue(os.path.isfile(log_path + ".2"))
        self.assertTrue(os.path.isfile(log_path + ".3"))
        self.assertFalse(os.path.exists(log_path + ".4"))

    def test_write_log_falls_back_to_kmsg_when_log_path_is_symlink(self):
        real_target = os.path.join(self.tmpdir.name, "real.log")
        with open(real_target, "w", encoding="utf-8") as fh:
            fh.write("")
        sym_log = os.path.join(self.tmpdir.name, "sym.log")
        os.symlink(real_target, sym_log)
        kmsg_path = os.path.join(self.tmpdir.name, "kmsg")

        ok = deck_supervisor.write_log(
            "[SUP] symlink refusal test",
            log_path=sym_log,
            kmsg_path=kmsg_path,
        )
        self.assertFalse(ok)
        with open(kmsg_path, "r", encoding="utf-8") as fh:
            self.assertIn("[ghost-deck] [SUP] symlink refusal test", fh.read())

    def test_write_log_falls_back_to_stderr_when_kmsg_unwritable(self):
        # Create a file where the log dir should be so ensure_log_dir raises OSError
        blocker = os.path.join(self.tmpdir.name, "not_a_dir")
        with open(blocker, "w", encoding="utf-8") as fh:
            fh.write("x")
        bad_log = os.path.join(blocker, "deck.log")
        bad_kmsg = os.path.join(blocker, "kmsg")

        buf = io.StringIO()
        with mock.patch.object(sys, "stderr", buf):
            ok = deck_supervisor.write_log(
                "[SUP] stderr fallback test",
                log_path=bad_log,
                kmsg_path=bad_kmsg,
            )
        self.assertFalse(ok)
        self.assertIn("[SUP] stderr fallback test", buf.getvalue())

    def test_open_daemon_log_falls_back_without_raising(self):
        blocker = os.path.join(self.tmpdir.name, "blocker")
        with open(blocker, "w", encoding="utf-8") as fh:
            fh.write("x")
        bad_log = os.path.join(blocker, "deck.log")
        kmsg_path = os.path.join(self.tmpdir.name, "kmsg")

        fh = deck_supervisor.open_daemon_log(log_path=bad_log, kmsg_path=kmsg_path)
        self.assertIsNone(fh)
        with open(kmsg_path, "r", encoding="utf-8") as kf:
            self.assertIn("[ghost-deck] [SUP] failed to open log", kf.read())

    def test_deck_server_persist_decode_uses_unified_log_path(self):
        server_path = os.path.join(DECK_DIR, "deck_server.py")
        with open(server_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("/data/local/deck.log", src)
        self.assertIn("/data/local/linux/root/deck/logs/deck.log", src)

    def test_rotate_log_non_blocking_when_lock_held_and_preserves_0600(self):
        log_dir = os.path.join(self.tmpdir.name, "logs_lock")
        log_path = os.path.join(log_dir, "deck.log")
        lock_path = log_path + ".lock"
        deck_supervisor.ensure_log_dir(log_path)

        payload = "A" * 256 + "\n"
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write(payload)

        holder_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            t0 = time.monotonic()
            rotated = deck_supervisor.rotate_log(
                log_path, max_bytes=64, max_backups=3
            )
            elapsed = time.monotonic() - t0
            self.assertFalse(rotated)
            self.assertLess(elapsed, 1.0)
            self.assertEqual(os.path.getsize(log_path), len(payload))
            self.assertFalse(os.path.exists(log_path + ".1"))
        finally:
            os.close(holder_fd)

        rotated = deck_supervisor.rotate_log(log_path, max_bytes=64, max_backups=3)
        self.assertTrue(rotated)
        self.assertEqual(os.path.getsize(log_path), 0)
        self.assertEqual(os.path.getsize(log_path + ".1"), len(payload))
        self.assertEqual(stat.S_IMODE(os.stat(lock_path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(log_path + ".1").st_mode), 0o600)

    def test_rotate_log_refuses_symlink_lock_file(self):
        log_dir = os.path.join(self.tmpdir.name, "logs_symlock")
        log_path = os.path.join(log_dir, "deck.log")
        deck_supervisor.ensure_log_dir(log_path)

        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write("B" * 256)
        target = os.path.join(self.tmpdir.name, "lock_target")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("untouched")
        os.symlink(target, log_path + ".lock")

        rotated = deck_supervisor.rotate_log(log_path, max_bytes=64, max_backups=3)
        self.assertFalse(rotated)
        self.assertEqual(os.path.getsize(log_path), 256)
        self.assertFalse(os.path.exists(log_path + ".1"))

    def test_rotate_log_rechecks_size_after_acquiring_lock(self):
        log_dir = os.path.join(self.tmpdir.name, "logs_recheck")
        log_path = os.path.join(log_dir, "deck.log")
        deck_supervisor.ensure_log_dir(log_path)

        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write("C" * 256)
        with open(log_path + ".1", "w", encoding="utf-8") as fh:
            fh.write("EXISTING_ARCHIVE")

        real_flock = fcntl.flock

        def truncate_on_lock(fd, op):
            real_flock(fd, op)
            os.truncate(log_path, 0)

        with mock.patch.object(fcntl, "flock", side_effect=truncate_on_lock):
            rotated = deck_supervisor.rotate_log(
                log_path, max_bytes=64, max_backups=3
            )

        self.assertFalse(rotated)
        with open(log_path + ".1", "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "EXISTING_ARCHIVE")

    def test_open_daemon_log_survives_rotate_oserror(self):
        log_dir = os.path.join(self.tmpdir.name, "logs_resilient")
        log_path = os.path.join(log_dir, "deck.log")
        kmsg_path = os.path.join(self.tmpdir.name, "kmsg_resilient")
        deck_supervisor.ensure_log_dir(log_path)
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write("existing\n")

        with mock.patch.object(
            deck_supervisor,
            "rotate_log",
            side_effect=OSError(errno.ENOENT, "simulated race"),
        ):
            fh = deck_supervisor.open_daemon_log(
                log_path=log_path, max_bytes=64, max_backups=3, kmsg_path=kmsg_path
            )
        self.assertIsNotNone(fh)
        try:
            fh.write("daemon_alive\n")
            fh.flush()
        finally:
            fh.close()

        with open(log_path, "r", encoding="utf-8") as rf:
            self.assertEqual(rf.read(), "existing\ndaemon_alive\n")
        with open(kmsg_path, "r", encoding="utf-8") as kf:
            self.assertIn("[SUP] log rotation failed", kf.read())

    def test_concurrent_python_and_shell_rotation_50_trials(self):
        log_dir = os.path.join(self.tmpdir.name, "logs_race_50")
        log_path = os.path.join(log_dir, "deck.log")
        kmsg_path = os.path.join(self.tmpdir.name, "kmsg_race_50")
        deck_supervisor.ensure_log_dir(log_path)

        two_mib = 2 * 1024 * 1024
        payload = b"R" * two_mib

        py_rotator_code = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "import deck_supervisor; "
            "deck_supervisor.rotate_log(sys.argv[2], max_bytes=int(sys.argv[3]), max_backups=3)"
        )
        py_open_code = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "import deck_supervisor; "
            "fh = deck_supervisor.open_daemon_log("
            "log_path=sys.argv[2], max_bytes=int(sys.argv[3]), "
            "max_backups=3, kmsg_path=sys.argv[4]); "
            "sys.exit(0 if fh is not None else 2)"
        )
        sh_scripts = [
            ("DECK_BOOT_LIB_ONLY", os.path.join(REPO_ROOT, "boot", "99-deck.sh")),
            (
                "DECK_STAGE2_LIB_ONLY",
                os.path.join(REPO_ROOT, "boot", "stage2-service.sh"),
            ),
            (
                "DECK_WATCHDOG_LIB_ONLY",
                os.path.join(REPO_ROOT, "deck", "deck_watchdog.sh"),
            ),
        ]

        corrupted_archives = 0
        none_opens = 0
        inode_mismatches = 0

        # Pre-create deck.log once so we can verify inode preservation across all 50 trials
        with open(log_path, "wb") as fh:
            fh.write(b"")
        os.chmod(log_path, 0o600)
        orig_inode = os.stat(log_path).st_ino

        for _ in range(50):
            # Seed 2 MiB in-place (preserving inode) plus existing .1/.2 backups
            with open(log_path, "r+b") as fh:
                fh.seek(0)
                fh.write(payload)
                fh.truncate(two_mib)
            with open(log_path + ".1", "wb") as fh:
                fh.write(b"PREV1" * 16)
            with open(log_path + ".2", "wb") as fh:
                fh.write(b"PREV2" * 16)

            procs = [
                subprocess.Popen(
                    [sys.executable, "-c", py_rotator_code, DECK_DIR, log_path, str(two_mib)]
                ),
                subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        py_open_code,
                        DECK_DIR,
                        log_path,
                        str(two_mib),
                        kmsg_path,
                    ]
                ),
            ]
            for env_var, script_path in sh_scripts:
                procs.append(
                    subprocess.Popen(
                        [
                            "sh",
                            "-c",
                            '%s=1; . "$1"; rotate_log "$2" "$3" 3' % env_var,
                            "_",
                            script_path,
                            log_path,
                            str(two_mib),
                        ]
                    )
                )

            rcs = [p.wait(timeout=15) for p in procs]
            if rcs[1] != 0:
                none_opens += 1

            bak1 = log_path + ".1"
            if (
                not os.path.isfile(bak1)
                or os.path.getsize(bak1) != two_mib
                or os.path.getsize(log_path) != 0
            ):
                corrupted_archives += 1
            if os.stat(log_path).st_ino != orig_inode:
                inode_mismatches += 1

        self.assertEqual(corrupted_archives, 0)
        self.assertEqual(none_opens, 0)
        self.assertEqual(inode_mismatches, 0)
        self.assertEqual(stat.S_IMODE(os.stat(log_path + ".lock").st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(log_path + ".1").st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
