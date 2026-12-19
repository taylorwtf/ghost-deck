import io
import os
import stat
import sys
import tempfile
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

    def test_internal_log_refuses_world_writable_paths_and_falls_back_to_kmsg(self):
        # 1. World-writable log directory (0777)
        unsafe_dir = os.path.join(self.tmpdir.name, "world_dir")
        os.mkdir(unsafe_dir, 0o700)
        os.chmod(unsafe_dir, 0o777)
        dir_log = os.path.join(unsafe_dir, "deck.log")
        kmsg_path = os.path.join(self.tmpdir.name, "kmsg_dir")

        with mock.patch.object(deck_supervisor, "LOG", dir_log), \
             mock.patch.object(deck_supervisor, "KMSG", kmsg_path), \
             mock.patch.object(deck_supervisor, "EXPECTED_UID", os.getuid()):
            ok = deck_supervisor._log("world writable dir test")

        self.assertFalse(ok)
        self.assertFalse(os.path.exists(dir_log))
        with open(kmsg_path, "r", encoding="utf-8") as kf:
            self.assertIn("[ghost-deck] [SUP] world writable dir test", kf.read())

        # 2. Trusted dir (0700) containing a world-writable log file (0666)
        safe_dir = os.path.join(self.tmpdir.name, "safe_dir")
        os.mkdir(safe_dir, 0o700)
        os.chmod(safe_dir, 0o700)
        unsafe_log = os.path.join(safe_dir, "deck.log")
        with open(unsafe_log, "w", encoding="utf-8") as fh:
            fh.write("")
        os.chmod(unsafe_log, 0o666)
        kmsg_file = os.path.join(self.tmpdir.name, "kmsg_file")

        with mock.patch.object(deck_supervisor, "LOG", unsafe_log), \
             mock.patch.object(deck_supervisor, "KMSG", kmsg_file), \
             mock.patch.object(deck_supervisor, "EXPECTED_UID", os.getuid()):
            ok = deck_supervisor._log("world writable file test")

        self.assertFalse(ok)
        with open(unsafe_log, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "")
        with open(kmsg_file, "r", encoding="utf-8") as kf:
            self.assertIn("[ghost-deck] [SUP] world writable file test", kf.read())

    def test_internal_log_refuses_wrong_uid_and_falls_back_to_kmsg(self):
        log_dir = os.path.join(self.tmpdir.name, "uid_dir")
        os.mkdir(log_dir, 0o700)
        os.chmod(log_dir, 0o700)
        log_path = os.path.join(log_dir, "deck.log")
        kmsg_path = os.path.join(self.tmpdir.name, "kmsg_uid")

        with mock.patch.object(deck_supervisor, "LOG", log_path), \
             mock.patch.object(deck_supervisor, "KMSG", kmsg_path), \
             mock.patch.object(deck_supervisor, "EXPECTED_UID", os.getuid() + 1):
            ok = deck_supervisor._log("wrong uid test")

        self.assertFalse(ok)
        self.assertFalse(os.path.exists(log_path))
        with open(kmsg_path, "r", encoding="utf-8") as kf:
            self.assertIn("[ghost-deck] [SUP] wrong uid test", kf.read())

    def test_internal_log_writes_to_trusted_path_when_uid_and_mode_match(self):
        log_dir = os.path.join(self.tmpdir.name, "trusted_dir")
        os.mkdir(log_dir, 0o700)
        os.chmod(log_dir, 0o700)
        log_path = os.path.join(log_dir, "deck.log")
        kmsg_path = os.path.join(self.tmpdir.name, "kmsg_trusted")

        with mock.patch.object(deck_supervisor, "LOG", log_path), \
             mock.patch.object(deck_supervisor, "KMSG", kmsg_path), \
             mock.patch.object(deck_supervisor, "EXPECTED_UID", os.getuid()):
            ok = deck_supervisor._log("trusted log test")

        self.assertTrue(ok)
        with open(log_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "[SUP] trusted log test\n")
        self.assertFalse(os.path.exists(kmsg_path))


if __name__ == "__main__":
    unittest.main()
