#!/usr/bin/env python3
"""Regression tests for hardened deck_server file I/O and shared state_io/trusted_io helpers."""

import concurrent.futures
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import state_io  # noqa: E402
import trusted_io  # noqa: E402


def _stat_with_uid(st_res, uid):
    return os.stat_result(
        (
            st_res.st_mode,
            st_res.st_ino,
            st_res.st_dev,
            st_res.st_nlink,
            uid,
            uid,
            st_res.st_size,
            st_res.st_atime,
            st_res.st_mtime,
            st_res.st_ctime,
        )
    )


class TestStateIoHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_state_io_hardening_")
        os.chmod(self.tmpdir, 0o700)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_atomic_write_text_enforces_mode_and_cleans_tmp(self):
        target = os.path.join(self.tmpdir, "secret.txt")
        old_umask = os.umask(0o000)
        try:
            state_io.atomic_write_text(target, "top-secret\n", mode=0o600)
        finally:
            os.umask(old_umask)

        self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o600)
        with open(target, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "top-secret\n")
        self.assertEqual([f for f in os.listdir(self.tmpdir) if f.endswith(".tmp")], [])

        # Failure cleans up temp file
        with mock.patch("state_io.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                state_io.atomic_write_text(target, "new-secret\n", mode=0o600)
        self.assertEqual([f for f in os.listdir(self.tmpdir) if f.endswith(".tmp")], [])

    def test_atomic_write_text_replaces_symlink_without_modifying_target(self):
        victim = os.path.join(self.tmpdir, "victim.txt")
        with open(victim, "w", encoding="utf-8") as fh:
            fh.write("ORIGINAL")
        link = os.path.join(self.tmpdir, "secret.key")
        os.symlink(victim, link)

        state_io.atomic_write_text(link, "NEW_SECRET\n", mode=0o600)

        self.assertFalse(os.path.islink(link))
        self.assertEqual(stat.S_IMODE(os.lstat(link).st_mode), 0o600)
        with open(victim, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "ORIGINAL")
        with open(link, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "NEW_SECRET\n")

    def test_rotating_jsonl_writer_mode_symlink_fifo_refusal_and_rotation(self):
        log_path = os.path.join(self.tmpdir, "actlog.jsonl")
        writer = state_io.RotatingJsonlWriter(log_path, max_bytes=200, backup_count=1, keep_open=False)
        for i in range(12):
            writer.write_record({"seq": i, "msg": "x" * 25})
        self.assertEqual(stat.S_IMODE(os.lstat(log_path).st_mode), 0o600)
        self.assertTrue(os.path.isfile(log_path + ".1"))

        # Symlink target must be refused for both keep_open=False and keep_open=True
        victim = os.path.join(self.tmpdir, "victim_log.txt")
        with open(victim, "w", encoding="utf-8") as fh:
            fh.write("KEEP\n")
        sym_log = os.path.join(self.tmpdir, "sym.jsonl")
        os.symlink(victim, sym_log)
        for keep_open in (False, True):
            sw = state_io.RotatingJsonlWriter(sym_log, max_bytes=128, backup_count=1, keep_open=keep_open)
            with self.assertRaises(OSError):
                sw.write_record({"evil": True})
            sw.close()
        with open(victim, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "KEEP\n")

        # FIFO must be refused without blocking
        fifo_path = os.path.join(self.tmpdir, "log.fifo")
        os.mkfifo(fifo_path, 0o600)
        fw = state_io.RotatingJsonlWriter(fifo_path, max_bytes=128, backup_count=1, keep_open=False)
        with self.assertRaises(PermissionError):
            fw.write_record({"fifo": True})


class TestTrustedTextIo(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_trusted_text_")
        os.chmod(self.tmpdir, 0o700)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_read_trusted_text_enforces_group_world_read_and_symlink_and_cap(self):
        secret = os.path.join(self.tmpdir, "secret")
        state_io.atomic_write_text(secret, "alpha-secret\n", mode=0o600)
        self.assertEqual(
            trusted_io.read_trusted_text(secret, max_bytes=64, require_root_owner=False, reject_group_world_read=True),
            "alpha-secret\n",
        )

        # Group/world-readable modes rejected when reject_group_world_read=True
        for mode in (0o640, 0o604, 0o644):
            os.chmod(secret, mode)
            with self.assertRaises(PermissionError):
                trusted_io.read_trusted_text(
                    secret, max_bytes=64, require_root_owner=False, reject_group_world_read=True
                )
            # Still allowed when reject_group_world_read=False (not group/world-writable)
            self.assertEqual(
                trusted_io.read_trusted_text(
                    secret, max_bytes=64, require_root_owner=False, reject_group_world_read=False
                ),
                "alpha-secret\n",
            )

        os.chmod(secret, 0o600)
        # Symlink rejected
        link = os.path.join(self.tmpdir, "secret_link")
        os.symlink(secret, link)
        with self.assertRaises(OSError):
            trusted_io.read_trusted_text(link, max_bytes=64, require_root_owner=False, reject_group_world_read=True)

        # Oversized rejected
        with self.assertRaises(ValueError):
            trusted_io.read_trusted_text(secret, max_bytes=4, require_root_owner=False, reject_group_world_read=True)

    def test_check_parent_owner_false_allows_android_shell_dir_but_enforces_file_owner(self):
        acks = os.path.join(self.tmpdir, "acks.json")
        state_io.atomic_write_text(acks, '{"a1": "ACK"}', mode=0o600)
        os.chmod(self.tmpdir, 0o751)  # Android /data/local style mode

        real_lstat = os.lstat
        real_fstat = os.fstat

        # Parent owned by shell (uid 2000), file owned by root (uid 0)
        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch("os.lstat", side_effect=lambda p: _stat_with_uid(real_lstat(p), 2000)),
            mock.patch("os.fstat", side_effect=lambda fd: _stat_with_uid(real_fstat(fd), 0)),
        ):
            with self.assertRaises(PermissionError):
                trusted_io.read_trusted_json(acks, check_parent_owner=True)
            data = trusted_io.read_trusted_json(acks, check_parent_owner=False)
            self.assertEqual(data, {"a1": "ACK"})

        # Parent owned by shell (uid 2000), file ALSO owned by shell (uid 2000) -> still rejected!
        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch("os.lstat", side_effect=lambda p: _stat_with_uid(real_lstat(p), 2000)),
            mock.patch("os.fstat", side_effect=lambda fd: _stat_with_uid(real_fstat(fd), 2000)),
        ):
            with self.assertRaises(PermissionError):
                trusted_io.read_trusted_json(acks, check_parent_owner=False)


class TestDeckServerFileIoHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_server_io_")
        os.chmod(self.tmpdir, 0o700)
        self._orig = {
            "DECK_DIR": deck_server.DECK_DIR,
            "HA_TOKEN_FILE": deck_server.HA_TOKEN_FILE,
            "DECK_TOKEN_FILE": deck_server.DECK_TOKEN_FILE,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "ACKS_FILE": deck_server.ACKS_FILE,
            "ACTLOG_JSONL": deck_server.ACTLOG_JSONL,
            "STAGE2_SERVICE_SH": deck_server.STAGE2_SERVICE_SH,
        }
        deck_server.DECK_DIR = self.tmpdir
        deck_server.HA_TOKEN_FILE = os.path.join(self.tmpdir, "ha_token")
        deck_server.DECK_TOKEN_FILE = os.path.join(self.tmpdir, "deck_token")
        deck_server.ACKS_FILE = os.path.join(self.tmpdir, "acks.json")
        deck_server.ACTLOG_JSONL = os.path.join(self.tmpdir, "actlog.jsonl")
        deck_server.STAGE2_SERVICE_SH = os.path.join(self.tmpdir, "service.sh")
        self._orig_env_deck_tok = os.environ.pop("DECK_AUTH_TOKEN", None)
        self._orig_env_xai = os.environ.pop("XAI_API_KEY", None)

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        if self._orig_env_deck_tok is not None:
            os.environ["DECK_AUTH_TOKEN"] = self._orig_env_deck_tok
        else:
            os.environ.pop("DECK_AUTH_TOKEN", None)
        if self._orig_env_xai is not None:
            os.environ["XAI_API_KEY"] = self._orig_env_xai
        else:
            os.environ.pop("XAI_API_KEY", None)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_read_ha_token_rejects_symlink_and_permissive_mode(self):
        real_tok = os.path.join(self.tmpdir, "real_ha_token")
        state_io.atomic_write_text(real_tok, "ha-secret-123\n", mode=0o600)

        # Symlink rejected
        os.symlink(real_tok, deck_server.HA_TOKEN_FILE)
        with self.assertLogs("deck_server", level="WARNING") as cm:
            self.assertEqual(deck_server._read_ha_token(), "")
        self.assertTrue(any("HA token" in msg for msg in cm.output))
        os.unlink(deck_server.HA_TOKEN_FILE)

        # 0o644 rejected
        state_io.atomic_write_text(deck_server.HA_TOKEN_FILE, "ha-secret-123\n", mode=0o644)
        with self.assertLogs("deck_server", level="WARNING"):
            self.assertEqual(deck_server._read_ha_token(), "")

        # 0o600 accepted
        os.chmod(deck_server.HA_TOKEN_FILE, 0o600)
        self.assertEqual(deck_server._read_ha_token(), "ha-secret-123")

    def test_init_and_get_active_auth_token_reject_permissive_and_symlink(self):
        deck_server.AUTH_TOKEN = None
        tf = deck_server.DECK_TOKEN_FILE
        state_io.atomic_write_text(tf, "weak-perms-token\n", mode=0o644)

        with self.assertLogs("deck_server", level="ERROR") as cm:
            with self.assertRaises(RuntimeError):
                deck_server.init_auth_token(bind_host="127.0.0.1", token_file=tf)
        self.assertTrue(any("failed trust check" in msg for msg in cm.output))

        with self.assertLogs("deck_server", level="WARNING"):
            self.assertIsNone(deck_server.get_active_auth_token())

        # Symlink rejected
        real_tf = os.path.join(self.tmpdir, "real_deck_token")
        state_io.atomic_write_text(real_tf, "valid-token-value\n", mode=0o600)
        os.unlink(tf)
        os.symlink(real_tf, tf)
        with self.assertLogs("deck_server", level="ERROR"):
            with self.assertRaises(RuntimeError):
                deck_server.init_auth_token(bind_host="127.0.0.1", token_file=tf)

        # Fresh loopback provision writes 0o600 atomically
        os.unlink(tf)
        old_umask = os.umask(0o000)
        try:
            tok = deck_server.init_auth_token(bind_host="127.0.0.1", token_file=tf)
        finally:
            os.umask(old_umask)
        self.assertGreaterEqual(len(tok), 32)
        self.assertEqual(stat.S_IMODE(os.lstat(tf).st_mode), 0o600)

    def test_op_generate_and_op_list_harden_xai_key_io(self):
        handler = object.__new__(deck_server.H)
        key_file = os.path.join(self.tmpdir, "xai.key")

        # Persists xai.key atomically with 0o600 even under permissive umask
        old_umask = os.umask(0o000)
        try:
            with mock.patch("urllib.request.urlopen", side_effect=OSError("offline")):
                res = handler._op_generate({"prompt": "cyberpunk scout", "api_key": "xai-test-key", "save_key": True})
        finally:
            os.umask(old_umask)
        self.assertFalse(res["ok"])
        self.assertTrue(os.path.isfile(key_file))
        self.assertEqual(stat.S_IMODE(os.lstat(key_file).st_mode), 0o600)

        # Logs warning if persisting xai.key fails instead of silently swallowing
        with (
            mock.patch("state_io.atomic_write_text", side_effect=OSError("ro fs")),
            mock.patch("urllib.request.urlopen", side_effect=OSError("offline")),
            self.assertLogs("deck_server", level="WARNING") as cm,
        ):
            handler._op_generate({"prompt": "cyberpunk scout", "api_key": "xai-test-key-2", "save_key": True})
        self.assertTrue(any("Failed to persist xAI key file" in msg for msg in cm.output))

        # _op_list and _op_generate reject permissive 0o644 xai.key
        os.chmod(key_file, 0o644)
        with self.assertLogs("deck_server", level="WARNING"):
            listing = handler._op_list()
        self.assertFalse(listing["grok_ready"])
        with self.assertLogs("deck_server", level="WARNING"):
            gen_res = handler._op_generate({"prompt": "cyberpunk scout"})
        self.assertTrue(gen_res.get("needs_key"))

        # _op_list accepts 0o600 xai.key
        os.chmod(key_file, 0o600)
        self.assertTrue(handler._op_list()["grok_ready"])

    def test_acks_read_rejects_symlink_writable_and_oversized(self):
        real_acks = os.path.join(self.tmpdir, "real_acks.json")
        state_io.atomic_write_text(real_acks, '{"a1": "ACK"}', mode=0o600)

        # Symlink rejected -> returns {} and logs warning
        os.symlink(real_acks, deck_server.ACKS_FILE)
        with self.assertLogs("deck_server", level="WARNING"):
            self.assertEqual(deck_server.acks_get(), {})
        os.unlink(deck_server.ACKS_FILE)

        # Group/world-writable rejected
        state_io.atomic_write_text(deck_server.ACKS_FILE, '{"a1": "ACK"}', mode=0o666)
        with self.assertLogs("deck_server", level="WARNING"):
            self.assertEqual(deck_server.acks_get(), {})

        # Oversized (> ACKS_MAX_READ_BYTES) rejected
        big = json.dumps({"k": "A" * (deck_server.ACKS_MAX_READ_BYTES + 1024)})
        state_io.atomic_write_text(deck_server.ACKS_FILE, big, mode=0o600)
        with self.assertLogs("deck_server", level="WARNING"):
            self.assertEqual(deck_server.acks_get(), {})

    def test_append_actlog_refuses_symlink(self):
        victim = os.path.join(self.tmpdir, "victim_actlog.txt")
        with open(victim, "w", encoding="utf-8") as fh:
            fh.write("DO_NOT_TOUCH\n")
        os.symlink(victim, deck_server.ACTLOG_JSONL)

        with self.assertRaises(OSError):
            deck_server.append_actlog({"action": "ping", "ok": True})
        with open(victim, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "DO_NOT_TOUCH\n")

    def test_persist_decode_atomic_mode_preserving_idempotent_and_concurrent(self):
        sp = deck_server.STAGE2_SERVICE_SH
        deck_server.AUTH_TOKEN = "persist-decode-test-token"
        state_io.atomic_write_text(sp, "#!/system/bin/sh\necho boot\n", mode=0o750)

        # Concurrent calls must serialize and append exactly once
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(
                    deck_server.do_action,
                    {"action": "persist_decode"},
                    auth_token=deck_server.AUTH_TOKEN,
                )
                for _ in range(4)
            ]
            results = [f.result() for f in futs]

        self.assertTrue(all(r.get("ok") for r in results), results)
        self.assertEqual(sum(1 for r in results if r.get("updated")), 1)
        self.assertEqual(stat.S_IMODE(os.lstat(sp).st_mode), 0o750)
        with open(sp, "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertEqual(content.count("pgrep -f lte_decode"), 1)
        self.assertEqual([f for f in os.listdir(self.tmpdir) if f.endswith(".tmp")], [])

        # Non-executable original mode defaults to 0o755
        state_io.atomic_write_text(sp, "#!/system/bin/sh\necho fresh\n", mode=0o644)
        res = deck_server.do_action({"action": "persist_decode"}, auth_token=deck_server.AUTH_TOKEN)
        self.assertEqual(res, {"ok": True, "updated": True})
        self.assertEqual(stat.S_IMODE(os.lstat(sp).st_mode), 0o755)

        # Symlink service.sh is refused without modifying target
        victim = os.path.join(self.tmpdir, "victim_service.sh")
        state_io.atomic_write_text(victim, "#!/system/bin/sh\necho victim\n", mode=0o755)
        os.unlink(sp)
        os.symlink(victim, sp)
        res = deck_server.do_action({"action": "persist_decode"}, auth_token=deck_server.AUTH_TOKEN)
        self.assertFalse(res.get("ok"))
        with open(victim, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "#!/system/bin/sh\necho victim\n")


if __name__ == "__main__":
    unittest.main()
