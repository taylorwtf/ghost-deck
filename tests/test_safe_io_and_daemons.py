#!/usr/bin/env python3
"""CWE-59 symlink-defense regression tests for deck/safe_io.py and all 7 affected daemons."""

import errno
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
LAB_DIR = os.path.join(DECK_DIR, "lab")
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)
if LAB_DIR not in sys.path:
    sys.path.insert(0, LAB_DIR)

import safe_io  # noqa: E402
import deck_server  # noqa: E402
import gnss_log  # noqa: E402
import modem_log  # noqa: E402
import sensor_daemon  # noqa: E402
import talk_ptt  # noqa: E402
import acoustic_probe  # noqa: E402
from deck.lab.sensor_probe import DEFAULT_LOCK_FILE  # noqa: E402
from deck.lab.sensor_probe.io_utils import (  # noqa: E402
    LockBusyError,
    SingleInstanceLock,
    append_jsonl,
    atomic_write_json as sensor_atomic_write_json,
    is_lock_held,
)


def _write_canary(directory, name, content="CANARY-DO-NOT-CLOBBER\n"):
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return path, content


def _read_text(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


class TestSafeIoHelpers(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_safe_io_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_open_nofollow_append_refuses_symlink_and_preserves_canary(self):
        canary, sentinel = _write_canary(self.tmpdir, "append_canary.txt")
        link = os.path.join(self.tmpdir, "log.jsonl")
        os.symlink(canary, link)

        with self.assertRaises(OSError) as ctx:
            safe_io.open_nofollow_append(link)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(_read_text(canary), sentinel)

    def test_open_nofollow_append_refuses_fifo(self):
        fifo_path = os.path.join(self.tmpdir, "named_pipe.jsonl")
        os.mkfifo(fifo_path)
        with self.assertRaises(OSError) as ctx:
            safe_io.open_nofollow_append(fifo_path)
        self.assertIn(ctx.exception.errno, (errno.EINVAL, errno.ENXIO))

    def test_atomic_write_json_safe_refuses_target_symlink_and_ignores_tmp_symlink(self):
        target_canary, sentinel = _write_canary(self.tmpdir, "target_canary.txt")
        target_link = os.path.join(self.tmpdir, "state.json")
        os.symlink(target_canary, target_link)

        with self.assertRaises(OSError) as ctx:
            safe_io.atomic_write_json_safe(target_link, {"ok": True})
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(_read_text(target_canary), sentinel)

        # Pre-planted predictable .tmp symlink must not be clobbered
        tmp_canary, tmp_sentinel = _write_canary(self.tmpdir, "tmp_canary.txt")
        real_target = os.path.join(self.tmpdir, "good.json")
        os.symlink(tmp_canary, real_target + ".tmp")

        safe_io.atomic_write_json_safe(real_target, {"ok": True})
        self.assertEqual(_read_text(tmp_canary), tmp_sentinel)
        self.assertEqual(json.loads(_read_text(real_target)), {"ok": True})

    def test_open_nofollow_lock_refuses_symlink_and_creates_0600(self):
        canary, sentinel = _write_canary(self.tmpdir, "lock_canary.txt")
        link = os.path.join(self.tmpdir, "daemon.lock")
        os.symlink(canary, link)

        with self.assertRaises(OSError) as ctx:
            safe_io.open_nofollow_lock(link)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(_read_text(canary), sentinel)

        real_lock = os.path.join(self.tmpdir, "real.lock")
        fh = safe_io.open_nofollow_lock(real_lock)
        self.assertIsNotNone(fh)
        try:
            mode = stat.S_IMODE(os.lstat(real_lock).st_mode)
            self.assertEqual(mode, 0o600)
            self.assertEqual(_read_text(real_lock).strip(), str(os.getpid()))
        finally:
            fh.close()


class TestSensorProbeHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_sensor_probe_cwe59_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_default_lock_file_under_root_deck(self):
        self.assertEqual(DEFAULT_LOCK_FILE, "/root/deck/sensor_probe.lock")
        self.assertTrue(DEFAULT_LOCK_FILE.startswith("/root/deck/"))

    def test_single_instance_lock_refuses_symlink_with_eloop_and_creates_0600(self):
        canary, sentinel = _write_canary(self.tmpdir, "lock_canary.txt")
        lock_link = os.path.join(self.tmpdir, "sensor_probe.lock")
        os.symlink(canary, lock_link)

        lock = SingleInstanceLock(lock_link)
        with self.assertRaises(OSError) as ctx:
            lock.acquire()
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertFalse(lock.locked)
        self.assertEqual(_read_text(canary), sentinel)

        with self.assertRaises(OSError) as ctx:
            is_lock_held(lock_link)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)

        real_lock = os.path.join(self.tmpdir, "real_sensor_probe.lock")
        with SingleInstanceLock(real_lock) as held:
            self.assertTrue(held.locked)
            mode = stat.S_IMODE(os.lstat(real_lock).st_mode)
            self.assertEqual(mode, 0o600)
            with self.assertRaises(LockBusyError):
                SingleInstanceLock(real_lock).acquire()

    def test_append_jsonl_and_atomic_write_json_refuse_symlinks(self):
        canary, sentinel = _write_canary(self.tmpdir, "fusion_canary.txt")
        jsonl_link = os.path.join(self.tmpdir, "sensor_fusion.jsonl")
        os.symlink(canary, jsonl_link)

        with self.assertRaises(OSError) as ctx:
            append_jsonl(jsonl_link, {"ts": 1})
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(_read_text(canary), sentinel)

        state_canary, state_sentinel = _write_canary(self.tmpdir, "state_canary.txt")
        state_link = os.path.join(self.tmpdir, "sensor_state.json")
        os.symlink(state_canary, state_link)

        with self.assertRaises(OSError) as ctx:
            sensor_atomic_write_json(state_link, {"status": "LIVE"})
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(_read_text(state_canary), state_sentinel)


class TestAcousticProbeHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_acoustic_cwe59_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_atomic_write_json_preserves_tmp_symlink_canary_and_refuses_target_symlink(self):
        tmp_canary, tmp_sentinel = _write_canary(self.tmpdir, "acoustic_tmp_canary.txt")
        out_path = os.path.join(self.tmpdir, "lab_acoustic.json")
        os.symlink(tmp_canary, out_path + ".tmp")

        acoustic_probe.atomic_write_json(out_path, {"probe": "inert_marker"})
        self.assertEqual(_read_text(tmp_canary), tmp_sentinel)
        self.assertEqual(json.loads(_read_text(out_path)), {"probe": "inert_marker"})

        target_canary, target_sentinel = _write_canary(self.tmpdir, "acoustic_target_canary.txt")
        target_link = os.path.join(self.tmpdir, "lab_acoustic_link.json")
        os.symlink(target_canary, target_link)

        with self.assertRaises(OSError) as ctx:
            acoustic_probe.atomic_write_json(target_link, {"probe": "inert_marker"})
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(_read_text(target_canary), target_sentinel)

    def test_acquire_alsa_lock_nb_refuses_symlink(self):
        canary, sentinel = _write_canary(self.tmpdir, "alsa_canary.txt")
        lock_link = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        os.symlink(canary, lock_link)

        with self.assertRaises(OSError) as ctx:
            acoustic_probe.acquire_alsa_lock_nb(lock_link)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(_read_text(canary), sentinel)


class TestDeckServerHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_server_cwe59_")
        self.acks_file = os.path.join(self.tmpdir, "acks.json")
        self.actlog_file = os.path.join(self.tmpdir, "actlog.jsonl")
        self.token = "test-cwe59-token-0123456789abcdef"

        self._orig = {
            "ACKS_FILE": deck_server.ACKS_FILE,
            "ACTLOG_JSONL": deck_server.ACTLOG_JSONL,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
        }
        deck_server.ACKS_FILE = self.acks_file
        deck_server.ACTLOG_JSONL = self.actlog_file
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _post_json(self, path, payload):
        req = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_post_ack_ignores_tmp_symlink_and_refuses_target_symlink(self):
        tmp_canary, tmp_sentinel = _write_canary(self.tmpdir, "ack_tmp_canary.txt")
        os.symlink(tmp_canary, self.acks_file + ".tmp")

        status, body = self._post_json("/api/ack", {"id": "alert-1", "state": "ACK"})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["acks"].get("alert-1"), "ACK")
        self.assertEqual(_read_text(tmp_canary), tmp_sentinel)

        # Now point ACKS_FILE itself to a canary symlink: must fail closed with HTTP 400
        target_canary, target_sentinel = _write_canary(self.tmpdir, "ack_target_canary.txt")
        os.unlink(self.acks_file)
        os.symlink(target_canary, self.acks_file)

        status2, body2 = self._post_json("/api/ack", {"id": "alert-2", "state": "ACK"})
        self.assertEqual(status2, 400)
        self.assertFalse(body2["ok"])
        self.assertEqual(_read_text(target_canary), target_sentinel)

    def test_post_action_refuses_actlog_symlink_and_preserves_canary(self):
        canary, sentinel = _write_canary(self.tmpdir, "actlog_canary.txt")
        os.symlink(canary, self.actlog_file)

        status, body = self._post_json("/api/action", {"action": "unknown_noop_action"})
        self.assertEqual(status, 200)
        self.assertIn("ok", body)
        self.assertEqual(_read_text(canary), sentinel)


class TestTalkPttHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_talk_ptt_cwe59_")
        self._orig = {
            "LOCK": talk_ptt.LOCK,
            "ALSA_LOCK": talk_ptt.ALSA_LOCK,
            "TALK_DIR": talk_ptt.TALK_DIR,
            "TALK_JSONL": talk_ptt.TALK_JSONL,
            "ALERTS": talk_ptt.ALERTS,
            "TINYCAP": talk_ptt.TINYCAP,
        }
        talk_ptt.LOCK = os.path.join(self.tmpdir, "talk_ptt.lock")
        talk_ptt.ALSA_LOCK = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        talk_ptt.TALK_DIR = os.path.join(self.tmpdir, "talk")
        talk_ptt.TALK_JSONL = os.path.join(self.tmpdir, "talk.jsonl")
        talk_ptt.ALERTS = os.path.join(self.tmpdir, "alerts.jsonl")
        talk_ptt.active = False
        talk_ptt.rec_proc = None
        talk_ptt.rec_start = None
        talk_ptt.rec_path = None
        talk_ptt._release_alsa_lock()

    def tearDown(self):
        talk_ptt._release_alsa_lock()
        talk_ptt.active = False
        talk_ptt.rec_proc = None
        talk_ptt.rec_start = None
        talk_ptt.rec_path = None
        for k, v in self._orig.items():
            setattr(talk_ptt, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_start_rec_refuses_symlinked_wav_and_preserves_canary(self):
        os.makedirs(talk_ptt.TALK_DIR, exist_ok=True)
        canary, sentinel = _write_canary(self.tmpdir, "wav_canary.txt")
        wav_link = os.path.join(talk_ptt.TALK_DIR, "talk_12345.wav")
        os.symlink(canary, wav_link)

        with self.assertRaises(OSError) as ctx:
            talk_ptt.start_rec(12345.0)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertFalse(talk_ptt.active)
        self.assertIsNone(talk_ptt.alsa_lock_fh)
        self.assertEqual(_read_text(canary), sentinel)

    def test_start_rec_refuses_symlinked_talk_dir(self):
        real_dir = os.path.join(self.tmpdir, "real_talk")
        os.makedirs(real_dir, exist_ok=True)
        os.symlink(real_dir, talk_ptt.TALK_DIR)

        with self.assertRaises(OSError) as ctx:
            talk_ptt.start_rec(22222.0)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertFalse(talk_ptt.active)

    def test_stop_rec_refuses_symlinked_jsonl_and_alerts(self):
        talk_canary, talk_sentinel = _write_canary(self.tmpdir, "talk_jsonl_canary.txt")
        os.symlink(talk_canary, talk_ptt.TALK_JSONL)

        class _DummyProc:
            def send_signal(self, sig):
                pass

            def wait(self, timeout=None):
                return 0

        talk_ptt.rec_proc = _DummyProc()
        talk_ptt.rec_start = 100.0
        talk_ptt.rec_path = os.path.join(self.tmpdir, "nonexistent.wav")
        talk_ptt.active = True

        with self.assertRaises(OSError) as ctx:
            talk_ptt.stop_rec(101.0, "ts-up")
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(_read_text(talk_canary), talk_sentinel)
        self.assertFalse(talk_ptt.active)


class TestLoggerAndSensorDaemonHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_loggers_cwe59_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_gnss_and_modem_main_refuse_symlinked_out_jsonl(self):
        for name in ("gnss_log", "modem_log"):
            with self.subTest(module=name):
                canary, sentinel = _write_canary(self.tmpdir, f"{name}_out_canary.txt")
                lock_path = os.path.join(self.tmpdir, f"{name}.lock")
                out_link = os.path.join(self.tmpdir, f"{name}.jsonl")
                os.symlink(canary, out_link)

                code = (
                    f"import sys; sys.path.insert(0, {DECK_DIR!r}); "
                    f"import {name} as m; "
                    f"m.LOCK = {lock_path!r}; m.OUT = {out_link!r}; "
                    f"m.main()"
                )
                res = subprocess.run(
                    [sys.executable, "-c", code],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("failed to open output", res.stderr)
                self.assertEqual(_read_text(canary), sentinel)

    def test_sensor_daemon_refuses_symlinked_lock_and_jsonl(self):
        lock_canary, lock_sentinel = _write_canary(self.tmpdir, "sensor_lock_canary.txt")
        lock_link = os.path.join(self.tmpdir, "sensor_daemon.lock")
        os.symlink(lock_canary, lock_link)

        with self.assertRaises(OSError) as ctx:
            sensor_daemon.acquire_lock(lock_link)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(_read_text(lock_canary), lock_sentinel)

        out_canary, out_sentinel = _write_canary(self.tmpdir, "sensor_out_canary.txt")
        out_link = os.path.join(self.tmpdir, "sensors.jsonl")
        os.symlink(out_canary, out_link)

        with self.assertRaises(OSError) as ctx:
            sensor_daemon.append_record(out_link, {"ts": 1.0, "type": "sensor_tick"})
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(_read_text(out_canary), out_sentinel)


if __name__ == "__main__":
    unittest.main()
