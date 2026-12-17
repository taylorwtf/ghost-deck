#!/usr/bin/env python3
"""Unit, concurrency, and static checks for deck/atomic_io.py and deck daemon atomic writes."""

import ast
import errno
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import atomic_io  # noqa: E402
import deck_server  # noqa: E402
import lte_decode  # noqa: E402

UPDATED_SCRIPTS = [
    os.path.join(DECK_DIR, "deck_server.py"),
    os.path.join(DECK_DIR, "lte_decode.py"),
    os.path.join(DECK_DIR, "rf_collector.py"),
    os.path.join(DECK_DIR, "rf_watchdog.py"),
    os.path.join(DECK_DIR, "usb_pull.py"),
    os.path.join(DECK_DIR, "modem_log.py"),
]


def _init_export_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS wifi (bssid TEXT PRIMARY KEY, ssid TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS paging (ts REAL, n INT, recs INT)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL)")
    conn.execute("INSERT INTO wifi VALUES ('aa:bb:cc:dd:ee:ff', 'TestNet')")
    conn.execute("INSERT INTO events VALUES (1.0, 'test', 'PING', 'ok')")
    conn.commit()
    conn.close()


class TestAtomicIOHelper(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="atomic_io_test_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_invokes_flush_fsync_and_replace(self):
        target = os.path.join(self.tmpdir, "state.json")
        events = []

        real_ntf = tempfile.NamedTemporaryFile
        real_fsync = os.fsync
        real_replace = os.replace

        class TrackingFile:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                return self._inner.__exit__(exc_type, exc, tb)

            @property
            def name(self):
                return self._inner.name

            def write(self, data):
                events.append("write")
                return self._inner.write(data)

            def flush(self):
                events.append("flush")
                return self._inner.flush()

            def fileno(self):
                return self._inner.fileno()

        def spy_ntf(*args, **kwargs):
            return TrackingFile(real_ntf(*args, **kwargs))

        def spy_fsync(fd):
            events.append("fsync")
            return real_fsync(fd)

        def spy_replace(src, dst):
            events.append("replace")
            return real_replace(src, dst)

        with (
            mock.patch.object(atomic_io.tempfile, "NamedTemporaryFile", side_effect=spy_ntf),
            mock.patch.object(atomic_io.os, "fsync", side_effect=spy_fsync),
            mock.patch.object(atomic_io.os, "replace", side_effect=spy_replace),
        ):
            atomic_io.atomic_write_json(target, {"ok": True, "count": 42})

        self.assertEqual(events[:4], ["write", "flush", "fsync", "replace"])
        # Parent directory fsync occurs after replace
        self.assertGreaterEqual(events.count("fsync"), 2)
        with open(target, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"ok": True, "count": 42})
        # No leftover temp files
        self.assertEqual(os.listdir(self.tmpdir), ["state.json"])

    def test_cleans_up_temp_file_and_preserves_target_on_fsync_error(self):
        target = os.path.join(self.tmpdir, "state.json")
        atomic_io.atomic_write_json(target, {"version": 1})

        with mock.patch.object(atomic_io.os, "fsync", side_effect=OSError(errno.EIO, "I/O error")):
            with self.assertRaises(OSError):
                atomic_io.atomic_write_json(target, {"version": 2})

        with open(target, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"version": 1})
        self.assertEqual(os.listdir(self.tmpdir), ["state.json"])

    def test_cleans_up_temp_file_and_preserves_target_on_serialization_error(self):
        target = os.path.join(self.tmpdir, "state.json")
        atomic_io.atomic_write_json(target, {"stable": True})

        with self.assertRaises(TypeError):
            atomic_io.atomic_write_json(target, {"bad": object()})

        with open(target, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"stable": True})
        self.assertEqual(os.listdir(self.tmpdir), ["state.json"])

    def test_cleans_up_temp_file_on_replace_error(self):
        target = os.path.join(self.tmpdir, "state.json")
        atomic_io.atomic_write_text(target, "original")

        with mock.patch.object(atomic_io.os, "replace", side_effect=OSError(errno.EXDEV, "cross-device")):
            with self.assertRaises(OSError):
                atomic_io.atomic_write_text(target, "updated")

        with open(target, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "original")
        self.assertEqual(os.listdir(self.tmpdir), ["state.json"])

    def test_parent_dir_fsync_ignores_einval_and_ebadf_only(self):
        for err_no in (errno.EINVAL, errno.EBADF):
            with mock.patch.object(atomic_io.os, "fsync", side_effect=OSError(err_no, "unsupported")):
                # Should not raise
                atomic_io._fsync_dir(self.tmpdir)

        with mock.patch.object(atomic_io.os, "fsync", side_effect=OSError(errno.EIO, "disk error")):
            with self.assertRaises(OSError):
                atomic_io._fsync_dir(self.tmpdir)

    def test_preserves_existing_executable_mode_and_respects_explicit_mode(self):
        script = os.path.join(self.tmpdir, "service.sh")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho hi\n")
        os.chmod(script, 0o755)

        atomic_io.atomic_write_text(script, "#!/bin/sh\necho updated\n")
        self.assertEqual(stat.S_IMODE(os.stat(script).st_mode), 0o755)

        secret = os.path.join(self.tmpdir, "deck_token")
        atomic_io.atomic_write_text(secret, "secret-token\n", mode=0o600)
        self.assertEqual(stat.S_IMODE(os.stat(secret).st_mode), 0o600)


class TestDeckServerConcurrencyAndExport(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="deck_atomic_srv_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_export_db(self.db_path)

        self.acks_file = os.path.join(self.tmpdir, "acks.json")
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "test-atomic-token-0123456789abcdef"
        atomic_io.atomic_write_text(self.token_file, self.token + "\n", mode=0o600)

        self._orig_rfdb = deck_server.RFDB
        self._orig_acks = deck_server.ACKS_FILE
        self._orig_sent = deck_server.SENT
        self._orig_deck_dir = deck_server.DECK_DIR
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        deck_server.RFDB = self.db_path
        deck_server.ACKS_FILE = self.acks_file
        deck_server.SENT = self.tmpdir
        deck_server.DECK_DIR = self.tmpdir
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.ACKS_FILE = self._orig_acks
        deck_server.SENT = self._orig_sent
        deck_server.DECK_DIR = self._orig_deck_dir
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _post_json(self, path, payload):
        req = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
                "Origin": self.base_url,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_concurrent_six_thread_api_ack_no_errors_or_lost_updates(self):
        n_threads = 6
        per_thread = 25
        errors = []
        barrier = threading.Barrier(n_threads)

        def worker(tid):
            try:
                barrier.wait(timeout=5)
                for idx in range(per_thread):
                    key = f"alert_t{tid}_{idx}"
                    status, body = self._post_json("/api/ack", {"id": key, "state": "ACK"})
                    if status != 200 or not body.get("ok"):
                        errors.append((key, status, body))
            except Exception as exc:
                errors.append((tid, repr(exc)))

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(errors, [], f"Concurrent /api/ack errors: {errors}")
        with open(self.acks_file, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        expected_keys = {f"alert_t{t}_{i}" for t in range(n_threads) for i in range(per_thread)}
        self.assertEqual(set(saved.keys()), expected_keys)
        self.assertTrue(all(v == "ACK" for v in saved.values()))

    def test_concurrent_six_thread_operator_select(self):
        n_threads = 6
        per_thread = 15
        errors = []
        barrier = threading.Barrier(n_threads)

        def worker(tid):
            try:
                barrier.wait(timeout=5)
                for idx in range(per_thread):
                    status, body = self._post_json(
                        "/api/operator/select",
                        {"name": f"OP-{tid}-{idx}", "portrait": f"/assets/p{tid}.png"},
                    )
                    if status != 200 or not body.get("ok"):
                        errors.append((tid, idx, status, body))
            except Exception as exc:
                errors.append((tid, repr(exc)))

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(errors, [], f"Concurrent /api/operator/select errors: {errors}")
        active_path = os.path.join(self.tmpdir, "assets", "active.json")
        with open(active_path, "r", encoding="utf-8") as fh:
            active = json.load(fh)
        self.assertTrue(active["name"].startswith("OP-"))

    def test_repeated_same_minute_export_creates_distinct_dirs_and_manifests(self):
        res1 = deck_server.do_action({"action": "export"}, auth_token=self.token)
        res2 = deck_server.do_action({"action": "export"}, auth_token=self.token)

        self.assertTrue(res1.get("ok"), res1)
        self.assertTrue(res2.get("ok"), res2)
        self.assertNotEqual(res1["dir"], res2["dir"])

        for res in (res1, res2):
            d = res["dir"]
            self.assertTrue(os.path.isdir(d))
            # Directory basename must be compatible with /api/exportfile validation
            base_name = os.path.basename(d)
            self.assertTrue(all(c.isalnum() or c in "_-" for c in base_name), base_name)
            manifest_path = os.path.join(d, "manifest.json")
            self.assertTrue(os.path.isfile(manifest_path))
            with open(manifest_path, "r", encoding="utf-8") as fh:
                man = json.load(fh)
            self.assertIn("wifi", man)
            self.assertEqual(man["wifi"][0], 1)
            self.assertTrue(os.path.isfile(os.path.join(d, "wifi.csv")))


class TestDaemonIntegrationAndStaticChecks(unittest.TestCase):
    def test_lte_decode_save_state_atomic(self):
        tmpdir = tempfile.mkdtemp(prefix="lte_decode_atomic_")
        orig_state_f = lte_decode.STATE_F
        try:
            lte_decode.STATE_F = os.path.join(tmpdir, "decode_state.json")
            lte_decode.save_state({"offsets": {"a.dlf": 128}})
            with open(lte_decode.STATE_F, "r", encoding="utf-8") as fh:
                self.assertEqual(json.load(fh), {"offsets": {"a.dlf": 128}})
            self.assertEqual(os.listdir(tmpdir), ["decode_state.json"])
        finally:
            lte_decode.STATE_F = orig_state_f
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_selfpull_includes_atomic_io(self):
        src = open(os.path.join(DECK_DIR, "deck_server.py"), "r", encoding="utf-8").read()
        self.assertIn('"atomic_io.py"', src)

    def test_no_unclosed_inline_write_opens_or_hardcoded_tmp_paths(self):
        for script_path in UPDATED_SCRIPTS:
            with open(script_path, "r", encoding="utf-8") as fh:
                src = fh.read()
            self.assertNotIn('".tmp"', src, f'Hardcoded ".tmp" found in {script_path}')
            self.assertNotIn("'.tmp'", src, f"Hardcoded '.tmp' found in {script_path}")

            tree = ast.parse(src, filename=script_path)
            # Collect every open(...) node that is directly managed by a `with` statement
            with_managed_opens = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.With):
                    for item in node.items:
                        if isinstance(item.context_expr, ast.Call):
                            with_managed_opens.add(item.context_expr)

            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
                    mode = None
                    if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                        mode = str(node.args[1].value)
                    for kw in node.keywords:
                        if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
                            mode = str(kw.value.value)
                    if mode and "w" in mode:
                        # Allow long-lived flock handle `lf = open(LOCK, "w")` in modem_log.py
                        if script_path.endswith("modem_log.py") and node.args and getattr(node.args[0], "id", None) == "LOCK":
                            continue
                        self.assertIn(
                            node,
                            with_managed_opens,
                            f"Unclosed inline write open() at {script_path}:{node.lineno}",
                        )

    def test_atomic_io_importable_from_different_cwd(self):
        for mod_name in ("deck_server", "lte_decode", "rf_collector", "rf_watchdog", "modem_log"):
            res = subprocess.run(
                [sys.executable, "-c", f"import sys; sys.path.insert(0, {DECK_DIR!r}); import {mod_name}"],
                cwd="/tmp",
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, 0, f"Failed importing {mod_name} from /tmp: {res.stderr}")


if __name__ == "__main__":
    unittest.main()
