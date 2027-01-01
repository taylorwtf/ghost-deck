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
        with open(kmsg_path, "w", encoding="utf-8"):
            pass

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
        with open(kmsg_path, "w", encoding="utf-8"):
            pass

        fh = deck_supervisor.open_daemon_log(log_path=bad_log, kmsg_path=kmsg_path)
        self.assertIsNone(fh)
        with open(kmsg_path, "r", encoding="utf-8") as kf:
            self.assertIn("[ghost-deck] [SUP] failed to open log", kf.read())

    def test_deck_server_omits_legacy_persist_decode_host_paths(self):
        server_path = os.path.join(DECK_DIR, "deck_server.py")
        with open(server_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("/data/local/deck.log", src)
        self.assertNotIn("/data/local/linux/root/deck/logs/deck.log", src)
        self.assertNotIn("/data/adb/modules/tb-x704v-stage2/service.sh", src)

    def test_rotate_log_creates_backup_with_0600_mode_via_o_nofollow(self):
        log_dir = os.path.join(self.tmpdir.name, "logs_0600")
        log_path = os.path.join(log_dir, "deck.log")
        deck_supervisor.ensure_log_dir(log_path)
        payload = "CRITICAL_EVENT_" + ("A" * 128) + "\n"
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.chmod(log_path, 0o600)

        opened_calls = []
        real_open = os.open

        def spy_open(path, flags, mode=0o777, *args, **kwargs):
            opened_calls.append((path, flags, mode))
            return real_open(path, flags, mode, *args, **kwargs)

        with mock.patch.object(os, "open", side_effect=spy_open):
            rotated = deck_supervisor.rotate_log(log_path, max_bytes=64, max_backups=3)

        self.assertTrue(rotated)
        backup1 = log_path + ".1"
        self.assertTrue(os.path.isfile(backup1))
        self.assertEqual(stat.S_IMODE(os.lstat(backup1).st_mode), 0o600)
        with open(backup1, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), payload)

        tmp_opens = [c for c in opened_calls if ".1.tmp." in c[0]]
        self.assertEqual(len(tmp_opens), 1)
        _p, flags, mode = tmp_opens[0]
        self.assertEqual(mode, 0o600)
        self.assertTrue(flags & os.O_CREAT)
        self.assertTrue(flags & os.O_EXCL)
        if hasattr(os, "O_NOFOLLOW"):
            self.assertTrue(flags & os.O_NOFOLLOW)

    def test_rotate_log_refuses_symlinked_backup1_and_leaves_log_untruncated(self):
        log_dir = os.path.join(self.tmpdir.name, "logs_sym_b1")
        log_path = os.path.join(log_dir, "deck.log")
        deck_supervisor.ensure_log_dir(log_path)
        canary = os.path.join(self.tmpdir.name, "canary.txt")
        with open(canary, "w", encoding="utf-8") as fh:
            fh.write("CANARY_DO_NOT_CLOBBER\n")
        payload = "LIVE_LOG_" + ("B" * 128) + "\n"
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.symlink(canary, log_path + ".1")

        rotated = deck_supervisor.rotate_log(log_path, max_bytes=64, max_backups=3)
        self.assertFalse(rotated)
        with open(log_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), payload)
        with open(canary, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "CANARY_DO_NOT_CLOBBER\n")
        self.assertFalse(os.path.exists(log_path + ".rotate.lock"))

    def test_rotate_log_copy_failure_leaves_deck_log_untruncated(self):
        log_dir = os.path.join(self.tmpdir.name, "logs_enospc")
        log_path = os.path.join(log_dir, "deck.log")
        deck_supervisor.ensure_log_dir(log_path)
        payload = "PRESERVE_ON_ENOSPC_" + ("C" * 128) + "\n"
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write(payload)
        with open(log_path + ".1", "w", encoding="utf-8") as fh:
            fh.write("EXISTING_BACKUP_1\n")

        with mock.patch.object(
            deck_supervisor,
            "_copy_file_nofollow_0600",
            side_effect=OSError(28, "No space left on device"),
        ):
            rotated = deck_supervisor.rotate_log(log_path, max_bytes=64, max_backups=3)

        self.assertFalse(rotated)
        with open(log_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), payload)
        with open(log_path + ".1", "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "EXISTING_BACKUP_1\n")
        self.assertFalse(os.path.exists(log_path + ".2"))
        self.assertFalse(os.path.exists(log_path + ".rotate.lock"))

    def test_kmsg_fallback_rejects_existing_symlink(self):
        real_target = os.path.join(self.tmpdir.name, "real_kmsg")
        with open(real_target, "w", encoding="utf-8") as fh:
            fh.write("SENTINEL\n")
        sym_kmsg = os.path.join(self.tmpdir.name, "sym_kmsg")
        os.symlink(real_target, sym_kmsg)

        buf = io.StringIO()
        with mock.patch.object(sys, "stderr", buf):
            ok = deck_supervisor.kmsg_fallback("[SUP] symlink kmsg", kmsg_path=sym_kmsg)

        self.assertFalse(ok)
        with open(real_target, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "SENTINEL\n")
        self.assertIn("[SUP] symlink kmsg", buf.getvalue())

    def test_kmsg_fallback_rejects_dangling_symlink_without_creating_target(self):
        missing_target = os.path.join(self.tmpdir.name, "dangling_target")
        dangling_kmsg = os.path.join(self.tmpdir.name, "dangling_kmsg")
        os.symlink(missing_target, dangling_kmsg)

        buf = io.StringIO()
        with mock.patch.object(sys, "stderr", buf):
            ok = deck_supervisor.kmsg_fallback("[SUP] dangling kmsg", kmsg_path=dangling_kmsg)

        self.assertFalse(ok)
        self.assertFalse(os.path.lexists(missing_target))
        self.assertIn("[SUP] dangling kmsg", buf.getvalue())

    def test_kmsg_fallback_rejects_missing_target_without_creating_file(self):
        missing_kmsg = os.path.join(self.tmpdir.name, "missing_kmsg")

        buf = io.StringIO()
        with mock.patch.object(sys, "stderr", buf):
            ok = deck_supervisor.kmsg_fallback("[SUP] missing kmsg", kmsg_path=missing_kmsg)

        self.assertFalse(ok)
        self.assertFalse(os.path.lexists(missing_kmsg))
        self.assertIn("[SUP] missing kmsg", buf.getvalue())

    def test_kmsg_fallback_rejects_readerless_fifo_without_blocking(self):
        fifo_kmsg = os.path.join(self.tmpdir.name, "readerless.fifo")
        os.mkfifo(fifo_kmsg)

        buf = io.StringIO()
        with mock.patch.object(sys, "stderr", buf):
            ok = deck_supervisor.kmsg_fallback("[SUP] readerless fifo", kmsg_path=fifo_kmsg)

        self.assertFalse(ok)
        self.assertIn("[SUP] readerless fifo", buf.getvalue())

    def test_kmsg_fallback_rejects_fifo_with_active_reader(self):
        fifo_kmsg = os.path.join(self.tmpdir.name, "active_reader.fifo")
        os.mkfifo(fifo_kmsg)
        reader_fd = os.open(fifo_kmsg, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, reader_fd)

        buf = io.StringIO()
        with mock.patch.object(sys, "stderr", buf):
            ok = deck_supervisor.kmsg_fallback("[SUP] active fifo", kmsg_path=fifo_kmsg)

        self.assertFalse(ok)
        self.assertIn("[SUP] active fifo", buf.getvalue())
        try:
            data = os.read(reader_fd, 4096)
        except BlockingIOError:
            data = b""
        self.assertEqual(data, b"")

    def test_kmsg_fallback_writes_to_existing_regular_file_and_char_device(self):
        reg_kmsg = os.path.join(self.tmpdir.name, "regular_kmsg")
        with open(reg_kmsg, "w", encoding="utf-8"):
            pass

        buf = io.StringIO()
        with mock.patch.object(sys, "stderr", buf):
            ok = deck_supervisor.kmsg_fallback("[SUP] regular file ok\n", kmsg_path=reg_kmsg)

        self.assertTrue(ok)
        with open(reg_kmsg, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "[ghost-deck] [SUP] regular file ok\n")
        self.assertEqual(buf.getvalue(), "")

        if os.path.exists("/dev/null") and stat.S_ISCHR(os.stat("/dev/null").st_mode):
            buf_chr = io.StringIO()
            with mock.patch.object(sys, "stderr", buf_chr):
                ok_chr = deck_supervisor.kmsg_fallback(
                    "[SUP] char device ok", kmsg_path="/dev/null"
                )
            self.assertTrue(ok_chr)
            self.assertEqual(buf_chr.getvalue(), "")

    def test_kmsg_fallback_closes_fd_and_falls_back_on_blocking_io_error(self):
        reg_kmsg = os.path.join(self.tmpdir.name, "blocking_kmsg")
        with open(reg_kmsg, "w", encoding="utf-8"):
            pass

        closed_fds = []
        real_close = os.close

        def spy_close(fd):
            closed_fds.append(fd)
            return real_close(fd)

        buf = io.StringIO()
        with mock.patch.object(os, "write", side_effect=BlockingIOError("would block")), \
             mock.patch.object(os, "close", side_effect=spy_close), \
             mock.patch.object(sys, "stderr", buf):
            ok = deck_supervisor.kmsg_fallback("[SUP] would block", kmsg_path=reg_kmsg)

        self.assertFalse(ok)
        self.assertEqual(len(closed_fds), 1)
        self.assertIn("[SUP] would block", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
