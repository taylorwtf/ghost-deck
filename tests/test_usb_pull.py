#!/usr/bin/env python3
"""Unit tests for deck/usb_pull.py streaming downloads, eviction tracking, and channel_down reporting."""

import hashlib
import hmac
import io
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import tracemalloc
import unittest
import urllib.request
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import usb_pull  # noqa: E402


def _make_valid_pcap(total_size, fill_byte=b"\x00"):
    hdr = b"\xd4\xc3\xb2\xa1" + struct.pack("<HHlIII", 2, 4, 0, 0, 65535, 1)
    return hdr + (fill_byte * max(0, total_size - len(hdr)))


def _make_valid_dlf(total_size, fill_byte=None):
    rec_len = min(total_size, 65535)
    hdr = struct.pack("<HHQ", rec_len, 0xB0C0, 1)
    rem = max(0, total_size - len(hdr))
    body = os.urandom(rem) if fill_byte is None else (fill_byte * rem)
    return hdr + body


def _resp_hmac(token, path, nonce):
    msg = f"RESP:{path}:{nonce}".encode("utf-8")
    return hmac.new(token.encode("utf-8"), msg, hashlib.sha256).hexdigest()


class _RecordingResponse:
    """Wraps a urllib response to record read() chunk sizes."""

    def __init__(self, inner, read_sizes):
        self._inner = inner
        self._read_sizes = read_sizes

    def read(self, amt=-1):
        self._read_sizes.append(amt)
        return self._inner.read(amt)

    def close(self):
        return self._inner.close()

    def __enter__(self):
        self._inner.__enter__()
        return self

    def __exit__(self, *args):
        return self._inner.__exit__(*args)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class TestUsbPull(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_usb_pull_test_")
        self.out_dir = os.path.join(self.tmpdir, "usb_ring")
        self.state_file = os.path.join(self.tmpdir, "usb_pull_state.json")
        self.test_token = "test-usb-pull-token-for-unit-tests"

        self.remote_files = {}
        self.streaming_files = {}
        self.custom_listing_html = None
        self.download_counts = {}
        self.server_enabled = True

        test_case = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _send_auth_header(self):
                nonce = self.headers.get(usb_pull.HEADER_NONCE, "")
                self.send_header(
                    usb_pull.HEADER_AUTH,
                    _resp_hmac(test_case.test_token, self.path, nonce),
                )

            def do_GET(self):
                if not test_case.server_enabled:
                    self.send_response(503)
                    self.end_headers()
                    return
                if self.path == "/":
                    if test_case.custom_listing_html is not None:
                        body = test_case.custom_listing_html.encode("utf-8")
                    else:
                        all_names = sorted(
                            set(test_case.remote_files.keys())
                            | set(test_case.streaming_files.keys())
                        )
                        links = "\n".join(
                            f'<a href="{name}">{name}</a>' for name in all_names
                        )
                        body = f"<html><body>{links}</body></html>".encode("utf-8")
                    self.send_response(200)
                    self._send_auth_header()
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                name = self.path.lstrip("/")
                if name in test_case.streaming_files:
                    test_case.download_counts[name] = test_case.download_counts.get(name, 0) + 1
                    total_len, chunk_iter = test_case.streaming_files[name]
                    self.send_response(200)
                    self._send_auth_header()
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(total_len))
                    self.end_headers()
                    for chunk in chunk_iter():
                        self.wfile.write(chunk)
                    return
                if name in test_case.remote_files:
                    test_case.download_counts[name] = test_case.download_counts.get(name, 0) + 1
                    data = test_case.remote_files[name]
                    self.send_response(200)
                    self._send_auth_header()
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.send_response(404)
                self.end_headers()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

        self._orig_base = usb_pull.BASE
        self._orig_out = usb_pull.OUT
        self._orig_state = usb_pull.STATE
        self._orig_token_file = usb_pull.TOKEN_FILE
        self._orig_lock = usb_pull.LOCK
        self._orig_cap = usb_pull.CAP
        self._orig_max_evicted = usb_pull.MAX_EVICTED
        self._orig_max_files_per_sync = usb_pull.MAX_FILES_PER_SYNC
        self._orig_last_sync_status = usb_pull._last_sync_status
        self._orig_env_token = os.environ.get("USB_PULL_TOKEN")

        os.environ["USB_PULL_TOKEN"] = self.test_token
        usb_pull.BASE = f"http://127.0.0.1:{self.port}/"
        usb_pull.OUT = self.out_dir
        usb_pull.STATE = self.state_file
        usb_pull.TOKEN_FILE = os.path.join(self.tmpdir, "missing_usb_pull_token")
        usb_pull.LOCK = os.path.join(self.tmpdir, "usb_pull.lock")
        usb_pull.CAP = 250 * 1024 * 1024
        usb_pull.MAX_EVICTED = 2000
        usb_pull._last_sync_status = None

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        usb_pull.BASE = self._orig_base
        usb_pull.OUT = self._orig_out
        usb_pull.STATE = self._orig_state
        usb_pull.TOKEN_FILE = self._orig_token_file
        usb_pull.LOCK = self._orig_lock
        usb_pull.CAP = self._orig_cap
        usb_pull.MAX_EVICTED = self._orig_max_evicted
        usb_pull.MAX_FILES_PER_SYNC = self._orig_max_files_per_sync
        usb_pull._last_sync_status = self._orig_last_sync_status
        if self._orig_env_token is None:
            os.environ.pop("USB_PULL_TOKEN", None)
        else:
            os.environ["USB_PULL_TOKEN"] = self._orig_env_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_streaming_chunked_download_uses_64kib_chunks(self):
        payload = _make_valid_dlf(200 * 1024)  # > 3x 64 KiB
        self.remote_files["cap_001.dlf"] = payload
        self.remote_files["ignore.txt"] = b"not a capture"

        download_read_sizes = []
        orig_urlopen = urllib.request.urlopen

        def spy_urlopen(url, *args, **kwargs):
            resp = orig_urlopen(url, *args, **kwargs)
            target = getattr(url, "full_url", url)
            if isinstance(target, str) and target.endswith("cap_001.dlf"):
                return _RecordingResponse(resp, download_read_sizes)
            return resp

        urllib.request.urlopen = spy_urlopen
        try:
            got = usb_pull.sync()
        finally:
            urllib.request.urlopen = orig_urlopen

        self.assertEqual(got, 1)
        self.assertGreaterEqual(len(download_read_sizes), 4)
        self.assertTrue(all(sz == 64 * 1024 for sz in download_read_sizes), download_read_sizes)

        dst = os.path.join(self.out_dir, "cap_001.dlf")
        with open(dst, "rb") as fh:
            self.assertEqual(fh.read(), payload)
        self.assertFalse(os.path.exists(os.path.join(self.out_dir, "ignore.txt")))
        part_files = [f for f in os.listdir(self.out_dir) if f.endswith(".part")]
        self.assertEqual(part_files, [])

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "ok")
        self.assertEqual(st["pulled"], 1)
        self.assertEqual(st["files"], 1)

    def test_evicted_files_not_redownloaded_when_still_listed(self):
        usb_pull.CAP = 180 * 1024
        self.remote_files["a_old.dlf"] = _make_valid_dlf(120 * 1024, b"A")
        self.remote_files["b_new.dlf"] = _make_valid_dlf(120 * 1024, b"B")

        # First sync pulls both, then cap evicts oldest (a_old.dlf)
        got1 = usb_pull.sync()
        self.assertEqual(got1, 2)
        self.assertEqual(self.download_counts["a_old.dlf"], 1)
        self.assertEqual(self.download_counts["b_new.dlf"], 1)
        self.assertFalse(os.path.exists(os.path.join(self.out_dir, "a_old.dlf")))
        self.assertTrue(os.path.exists(os.path.join(self.out_dir, "b_new.dlf")))

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st1 = json.load(fh)
        self.assertEqual(st1["status"], "ok")
        self.assertIn("a_old.dlf", st1["evicted"])

        # Second sync with same remote listing must NOT re-download a_old.dlf
        got2 = usb_pull.sync()
        self.assertEqual(got2, 0)
        self.assertEqual(self.download_counts["a_old.dlf"], 1)
        self.assertEqual(self.download_counts["b_new.dlf"], 1)

    def test_evicted_files_exceeding_max_files_per_sync_do_not_starve_new_captures(self):
        usb_pull.MAX_FILES_PER_SYNC = 2
        usb_pull.CAP = 180 * 1024
        names = [f"cap_{idx:02d}.dlf" for idx in range(1, 6)]
        for idx, name in enumerate(names):
            self.remote_files[name] = _make_valid_dlf(120 * 1024, bytes([idx + 1]))

        # listing() must return all 5 safe capture names despite MAX_FILES_PER_SYNC = 2
        self.assertEqual(usb_pull.listing(), names)

        # Cycle 1: pulls cap_01 and cap_02; cap_01 is evicted
        self.assertEqual(usb_pull.sync(), 2)
        self.assertEqual(os.listdir(self.out_dir), ["cap_02.dlf"])

        # Cycle 2: skips evicted cap_01 and existing cap_02, pulls cap_03 and cap_04
        self.assertEqual(usb_pull.sync(), 2)
        self.assertEqual(os.listdir(self.out_dir), ["cap_04.dlf"])

        # Cycle 3: skips 3 evicted files (> MAX_FILES_PER_SYNC) and existing cap_04, pulls cap_05
        self.assertEqual(usb_pull.sync(), 1)
        self.assertEqual(os.listdir(self.out_dir), ["cap_05.dlf"])

        # Cycle 4: nothing left to pull and no evicted files are re-downloaded
        self.assertEqual(usb_pull.sync(), 0)
        for name in names:
            self.assertEqual(self.download_counts.get(name), 1, f"{name} download count")

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "ok")
        self.assertEqual(st["pulled"], 0)
        self.assertEqual(st["files"], 1)
        self.assertEqual(st["evicted"], names[:4])

    def test_evicted_history_is_bounded(self):
        usb_pull.CAP = 50 * 1024
        usb_pull.MAX_EVICTED = 3
        for idx in range(6):
            self.remote_files[f"cap_{idx:02d}.dlf"] = _make_valid_dlf(40 * 1024, bytes([idx]))

        usb_pull.sync()
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertLessEqual(len(st["evicted"]), 3)

    def test_channel_down_writes_atomic_state_and_preserves_evicted(self):
        # First do a successful sync with an eviction
        usb_pull.CAP = 100 * 1024
        self.remote_files["a_old.pcap"] = _make_valid_pcap(80 * 1024, b"1")
        self.remote_files["b_new.pcap"] = _make_valid_pcap(80 * 1024, b"2")
        usb_pull.sync()

        # Simulate USB disconnect / HTTP endpoint failure
        self.server_enabled = False
        res = usb_pull.sync()
        self.assertEqual(res, "channel_down")

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "channel_down")
        self.assertEqual(st["pulled"], 0)
        self.assertIn("a_old.pcap", st["evicted"])
        self.assertEqual(st["files"], 1)

        # Reconnect -> status returns to ok
        self.server_enabled = True
        res2 = usb_pull.sync()
        self.assertEqual(res2, 0)
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st2 = json.load(fh)
        self.assertEqual(st2["status"], "ok")
        self.assertEqual(st2["pulled"], 0)

    def test_auth_unconfigured_writes_atomic_state_and_logs_once_per_transition(self):
        # Seed prior evicted history via a successful sync
        usb_pull.CAP = 100 * 1024
        self.remote_files["a_old.pcap"] = _make_valid_pcap(80 * 1024, b"1")
        self.remote_files["b_new.pcap"] = _make_valid_pcap(80 * 1024, b"2")
        self.assertEqual(usb_pull.sync(), 2)

        # Remove token -> enters auth_unconfigured
        os.environ.pop("USB_PULL_TOKEN", None)
        err1 = io.StringIO()
        with redirect_stderr(err1):
            res1 = usb_pull.sync()
        self.assertEqual(res1, "auth_unconfigured")
        self.assertIn("auth_unconfigured", err1.getvalue())
        self.assertEqual(len(err1.getvalue().strip().splitlines()), 1)

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "auth_unconfigured")
        self.assertEqual(st["pulled"], 0)
        self.assertEqual(st["files"], 1)
        self.assertIn("a_old.pcap", st["evicted"])
        self.assertIn("ts", st)

        # Repeated auth_unconfigured calls must NOT spam stderr
        err2 = io.StringIO()
        with redirect_stderr(err2):
            res2 = usb_pull.sync()
        self.assertEqual(res2, "auth_unconfigured")
        self.assertEqual(err2.getvalue(), "")

        # Recover to ok, then regress again -> emits a single warning for the new transition
        os.environ["USB_PULL_TOKEN"] = self.test_token
        self.assertEqual(usb_pull.sync(), 0)
        os.environ.pop("USB_PULL_TOKEN", None)
        err3 = io.StringIO()
        with redirect_stderr(err3):
            res3 = usb_pull.sync()
        self.assertEqual(res3, "auth_unconfigured")
        self.assertIn("auth_unconfigured", err3.getvalue())
        self.assertEqual(len(err3.getvalue().strip().splitlines()), 1)

    def test_import_safety_creates_no_directories_or_loops(self):
        uncreated_out = os.path.join(self.tmpdir, "never_created_ring")
        uncreated_state_dir = os.path.join(self.tmpdir, "never_created_state")
        uncreated_lock_dir = os.path.join(self.tmpdir, "never_created_lock")
        env = os.environ.copy()
        env["USB_PULL_OUT"] = uncreated_out
        env["USB_PULL_STATE_FILE"] = os.path.join(uncreated_state_dir, "usb_pull_state.json")
        env["USB_PULL_LOCK_FILE"] = os.path.join(uncreated_lock_dir, "usb_pull.lock")
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                f"import sys; sys.path.insert(0, {DECK_DIR!r}); import usb_pull; print('IMPORTED_OK')",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("IMPORTED_OK", proc.stdout)
        self.assertFalse(os.path.exists(uncreated_out))
        self.assertFalse(os.path.exists(uncreated_state_dir))
        self.assertFalse(os.path.exists(uncreated_lock_dir))

    def test_streaming_16mib_capture_keeps_peak_heap_under_4mib(self):
        total_bytes = 16 * 1024 * 1024
        chunk_size = 64 * 1024
        pcap_hdr = b"\xd4\xc3\xb2\xa1" + struct.pack("<HHlIII", 2, 4, 0, 0, 65535, 1)
        first_chunk = pcap_hdr + (b"\x5a" * (chunk_size - len(pcap_hdr)))
        body_chunk = bytes(range(256)) * (chunk_size // 256)
        num_chunks = total_bytes // chunk_size

        expected_hasher = hashlib.sha256()
        expected_hasher.update(first_chunk)
        for _ in range(num_chunks - 1):
            expected_hasher.update(body_chunk)
        expected_sha256 = expected_hasher.hexdigest()

        def _stream_16mib():
            yield first_chunk
            for _ in range(num_chunks - 1):
                yield body_chunk

        self.streaming_files["large_16m.pcap"] = (total_bytes, _stream_16mib)

        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            got = usb_pull.sync()
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        self.assertEqual(got, 1)
        self.assertLess(
            peak,
            4 * 1024 * 1024,
            f"Peak Python heap {peak / (1024 * 1024):.2f} MiB exceeded 4 MiB budget",
        )

        dst = os.path.join(self.out_dir, "large_16m.pcap")
        self.assertEqual(os.path.getsize(dst), total_bytes)
        actual_hasher = hashlib.sha256()
        with open(dst, "rb") as fh:
            first_actual = fh.read(chunk_size)
            self.assertEqual(first_actual, first_chunk)
            actual_hasher.update(first_actual)
            while True:
                buf = fh.read(chunk_size)
                if not buf:
                    break
                actual_hasher.update(buf)
        self.assertEqual(actual_hasher.hexdigest(), expected_sha256)

    def test_filename_sanitization_rejects_unsafe_links_and_pulls_valid_captures(self):
        valid_pcap = _make_valid_pcap(128, b"P")
        valid_dlf = _make_valid_dlf(128, b"D")
        self.remote_files["valid_capture-01.pcap"] = valid_pcap
        self.remote_files["valid.capture_02.dlf"] = valid_dlf
        unsafe_names = [
            "cap.pcap?v=1.pcap",
            "..%2f..%2fescape.dlf",
            "../escape.pcap",
            r"win\traversal.pcap",
        ]
        self.custom_listing_html = (
            "<html><body>"
            + "".join(f'<a href="{n}">{n}</a>' for n in unsafe_names)
            + '<a href="valid_capture-01.pcap">valid_capture-01.pcap</a>'
            + '<a href="valid.capture_02.dlf">valid.capture_02.dlf</a>'
            + "</body></html>"
        )

        listed = usb_pull.listing()
        self.assertEqual(listed, ["valid_capture-01.pcap", "valid.capture_02.dlf"])

        got = usb_pull.sync()
        self.assertEqual(got, 2)
        self.assertEqual(
            sorted(os.listdir(self.out_dir)),
            ["valid.capture_02.dlf", "valid_capture-01.pcap"],
        )

    def test_realpath_containment_rejects_symlink_escape(self):
        os.makedirs(self.out_dir, exist_ok=True)
        outside_target = os.path.join(self.tmpdir, "escaped.part")
        tmp_symlink = os.path.join(self.out_dir, f".escape.pcap.{os.getpid()}.part")
        os.symlink(outside_target, tmp_symlink)

        self.remote_files["escape.pcap"] = _make_valid_pcap(128, b"X")
        got = usb_pull.sync()
        self.assertEqual(got, 0)
        self.assertFalse(os.path.exists(outside_target))
        self.assertFalse(os.path.exists(os.path.join(self.out_dir, "escape.pcap")))

    def test_missing_state_parent_directory_created_and_oserror_recovered(self):
        nested_state = os.path.join(
            self.tmpdir, "missing", "edge-core", "usb_pull_state.json"
        )
        self.assertFalse(os.path.exists(os.path.dirname(nested_state)))
        self.remote_files["nested.pcap"] = _make_valid_pcap(128, b"N")

        got = usb_pull.sync(state_file=nested_state)
        self.assertEqual(got, 1)
        self.assertTrue(os.path.isfile(nested_state))
        with open(nested_state, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "ok")
        self.assertEqual(st["pulled"], 1)
        self.assertEqual(st["files"], 1)

        with mock.patch(
            "usb_pull.atomic_update_json", side_effect=OSError("read-only fs")
        ), self.assertLogs("usb_pull", level="WARNING") as cm:
            got_err = usb_pull.sync(state_file=nested_state)
        self.assertEqual(got_err, 0)
        self.assertTrue(any("Failed to write ok state" in msg for msg in cm.output))

    def test_unreachable_server_writes_channel_down_with_updated_timestamp(self):
        stale_ts = "2020-01-01T00:00:00+0000"
        with open(self.state_file, "w", encoding="utf-8") as fh:
            json.dump(
                {"ts": stale_ts, "status": "ok", "pulled": 2, "files": 0, "evicted": []},
                fh,
            )

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            closed_port = sock.getsockname()[1]

        res = usb_pull.sync(
            base=f"http://127.0.0.1:{closed_port}/",
            out_dir=self.out_dir,
            state_file=self.state_file,
            token=self.test_token,
        )
        self.assertEqual(res, "channel_down")
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "channel_down")
        self.assertNotEqual(st["ts"], stale_ts)
        self.assertIn("T", st["ts"])

    def test_deck_server_readf_allows_usb_pull_state_json(self):
        self.assertIn("usb_pull_state.json", deck_server.READF_ALLOWED_FILENAMES)
        adb_root = os.path.join(self.tmpdir, "adb")
        edge_core = os.path.join(adb_root, "edge-core")
        os.makedirs(edge_core, exist_ok=True)
        payload = json.dumps({"status": "ok", "pulled": 3, "files": 3})
        with open(os.path.join(edge_core, "usb_pull_state.json"), "w", encoding="utf-8") as fh:
            fh.write(payload)

        for key in (
            "edge-core/usb_pull_state.json",
            "/data/adb/edge-core/usb_pull_state.json",
        ):
            res = deck_server._read_allowed_state_file(key, base_dir=adb_root)
            self.assertTrue(res["ok"], f"Expected ok=True for {key}, got {res}")
            self.assertEqual(res["head"], payload)
            self.assertEqual(res["len"], len(payload))

    def test_sync_sweeps_dead_pid_orphan_part_and_does_not_record_evicted(self):
        os.makedirs(self.out_dir, exist_ok=True)
        usb_pull.CAP = 100 * 1024
        orphan_name = "interrupted.pcap.99999.part"
        orphan_path = os.path.join(self.out_dir, orphan_name)
        with open(orphan_path, "wb") as fh:
            fh.write(b"\x00" * (200 * 1024))

        self.remote_files["interrupted.pcap"] = _make_valid_pcap(64 * 1024, b"I")

        real_kill = os.kill

        def fake_kill(pid, sig):
            if pid == 99999:
                raise ProcessLookupError(pid)
            return real_kill(pid, sig)

        with mock.patch("usb_pull.os.kill", side_effect=fake_kill), self.assertLogs(
            "usb_pull", level="WARNING"
        ) as cm:
            got = usb_pull.sync()

        self.assertEqual(got, 1)
        self.assertFalse(os.path.exists(orphan_path))
        self.assertTrue(os.path.exists(os.path.join(self.out_dir, "interrupted.pcap")))
        self.assertTrue(
            any(orphan_name in msg and str(200 * 1024) in msg for msg in cm.output),
            cm.output,
        )

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "ok")
        self.assertEqual(st["errors"], 0)
        self.assertNotIn("last_error", st)
        self.assertNotIn(orphan_name, st["evicted"])
        self.assertNotIn("interrupted.pcap", st["evicted"])

    def test_sync_does_not_double_count_active_tmp_part_file(self):
        usb_pull.CAP = 1024
        self.remote_files["tight.pcap"] = _make_valid_pcap(900, b"T")

        got = usb_pull.sync()
        self.assertEqual(got, 1)
        self.assertEqual(os.listdir(self.out_dir), ["tight.pcap"])
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "ok")
        self.assertEqual(st["errors"], 0)
        self.assertNotIn("last_error", st)

    def test_per_file_validation_and_download_errors_log_and_report_degraded(self):
        self.remote_files["good.pcap"] = _make_valid_pcap(128, b"G")
        self.remote_files["corrupt.pcap"] = b"not a valid pcap header at all!"

        with self.assertLogs("usb_pull", level="WARNING") as cm:
            got = usb_pull.sync()

        self.assertEqual(got, 1)
        self.assertTrue(os.path.exists(os.path.join(self.out_dir, "good.pcap")))
        self.assertFalse(os.path.exists(os.path.join(self.out_dir, "corrupt.pcap")))
        self.assertTrue(
            any("corrupt.pcap" in msg for msg in cm.output),
            cm.output,
        )

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "degraded")
        self.assertEqual(st["pulled"], 1)
        self.assertEqual(st["errors"], 1)
        self.assertIn("corrupt.pcap", st["last_error"])
        self.assertLessEqual(len(st["last_error"]), usb_pull.MAX_ERROR_LEN)

        # Verify overly long download error messages are bounded
        self.remote_files.pop("corrupt.pcap")
        self.remote_files["failing.pcap"] = _make_valid_pcap(128, b"F")
        long_err = RuntimeError("X" * 500)
        with mock.patch(
            "usb_pull._download_file", side_effect=long_err
        ), self.assertLogs("usb_pull", level="WARNING") as cm2:
            got2 = usb_pull.sync()

        self.assertEqual(got2, 0)
        self.assertTrue(any("failing.pcap" in msg for msg in cm2.output), cm2.output)
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st2 = json.load(fh)
        self.assertEqual(st2["status"], "degraded")
        self.assertEqual(st2["errors"], 1)
        self.assertLessEqual(len(st2["last_error"]), usb_pull.MAX_ERROR_LEN)
        self.assertTrue(st2["last_error"].endswith("..."))

        # Next clean sync returns status to "ok" with errors == 0 and no last_error
        self.remote_files.pop("failing.pcap")
        got3 = usb_pull.sync()
        self.assertEqual(got3, 0)
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st3 = json.load(fh)
        self.assertEqual(st3["status"], "ok")
        self.assertEqual(st3["errors"], 0)
        self.assertNotIn("last_error", st3)

    def test_main_sweeps_orphan_parts_on_startup(self):
        os.makedirs(self.out_dir, exist_ok=True)
        orphan_path = os.path.join(self.out_dir, "boot_orphan.pcap.99999.part")
        with open(orphan_path, "wb") as fh:
            fh.write(b"stale")

        real_kill = os.kill

        def fake_kill(pid, sig):
            if pid == 99999:
                raise ProcessLookupError(pid)
            return real_kill(pid, sig)

        with mock.patch("usb_pull.os.kill", side_effect=fake_kill), mock.patch(
            "usb_pull.sync", side_effect=KeyboardInterrupt
        ), self.assertLogs("usb_pull", level="WARNING") as cm:
            with self.assertRaises(KeyboardInterrupt):
                usb_pull.main()

        self.assertFalse(os.path.exists(orphan_path))
        self.assertTrue(any("boot_orphan.pcap.99999.part" in msg for msg in cm.output))

    def test_live_part_contention_preserves_existing_captures_and_recovers(self):
        os.makedirs(self.out_dir, exist_ok=True)
        usb_pull.CAP = 1000

        # Seed two 200-byte captures already present in the ring
        cap_a = os.path.join(self.out_dir, "cap_a.pcap")
        cap_b = os.path.join(self.out_dir, "cap_b.pcap")
        with open(cap_a, "wb") as fh:
            fh.write(_make_valid_pcap(200, b"A"))
        os.utime(cap_a, (1000.0, 1000.0))
        with open(cap_b, "wb") as fh:
            fh.write(_make_valid_pcap(200, b"B"))
        os.utime(cap_b, (2000.0, 2000.0))

        # Live 600-byte .part file occupies overhead so a 500-byte incoming capture cannot fit
        live_part_name = f".peer.pcap.{os.getpid()}.part"
        live_part_path = os.path.join(self.out_dir, live_part_name)
        with open(live_part_path, "wb") as fh:
            fh.write(b"L" * 600)

        self.remote_files["cap_a.pcap"] = _make_valid_pcap(200, b"A")
        self.remote_files["cap_b.pcap"] = _make_valid_pcap(200, b"B")
        self.remote_files["cap_c.pcap"] = _make_valid_pcap(500, b"C")

        with self.assertLogs("usb_pull", level="WARNING") as cm:
            got1 = usb_pull.sync()

        self.assertEqual(got1, 0)
        self.assertTrue(os.path.exists(cap_a))
        self.assertTrue(os.path.exists(cap_b))
        self.assertFalse(os.path.exists(os.path.join(self.out_dir, "cap_c.pcap")))
        self.assertTrue(os.path.exists(live_part_path))
        self.assertFalse(
            os.path.exists(os.path.join(self.out_dir, f".cap_c.pcap.{os.getpid()}.part"))
        )
        self.assertTrue(
            any("Insufficient ring capacity for cap_c.pcap" in msg for msg in cm.output),
            cm.output,
        )

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st1 = json.load(fh)
        self.assertEqual(st1["status"], "degraded")
        self.assertEqual(st1["errors"], 1)
        self.assertEqual(st1["files"], 2)
        self.assertEqual(st1["evicted"], [])
        self.assertIn("cap_c.pcap", st1["last_error"])

        # Once the live .part file disappears, the next sync pulls cap_c.pcap while keeping cap_a and cap_b
        os.unlink(live_part_path)
        got2 = usb_pull.sync()
        self.assertEqual(got2, 1)
        self.assertEqual(
            sorted(os.listdir(self.out_dir)),
            ["cap_a.pcap", "cap_b.pcap", "cap_c.pcap"],
        )
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st2 = json.load(fh)
        self.assertEqual(st2["status"], "ok")
        self.assertEqual(st2["pulled"], 1)
        self.assertEqual(st2["files"], 3)
        self.assertEqual(st2["errors"], 0)
        self.assertEqual(st2["evicted"], [])

    def test_sync_does_not_record_evicted_when_replace_fails(self):
        os.makedirs(self.out_dir, exist_ok=True)
        usb_pull.CAP = 500

        old_path = os.path.join(self.out_dir, "old.pcap")
        with open(old_path, "wb") as fh:
            fh.write(_make_valid_pcap(400, b"O"))
        os.utime(old_path, (1000.0, 1000.0))

        self.remote_files["new.pcap"] = _make_valid_pcap(300, b"N")

        real_replace = os.replace

        def fail_capture_replace(src, dst):
            if os.path.basename(dst) == "new.pcap":
                raise OSError("rename failed")
            return real_replace(src, dst)

        with mock.patch("usb_pull.os.replace", side_effect=fail_capture_replace), (
            self.assertLogs("usb_pull", level="WARNING")
        ):
            got = usb_pull.sync()

        self.assertEqual(got, 0)
        self.assertFalse(os.path.exists(os.path.join(self.out_dir, "new.pcap")))
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "degraded")
        self.assertEqual(st["errors"], 1)
        self.assertEqual(st["evicted"], [])

    def test_main_single_instance_lock_exits_cleanly_on_contention(self):
        lock_path = os.path.join(self.tmpdir, "held_usb_pull.lock")
        untouched_out = os.path.join(self.tmpdir, "untouched_ring")
        lf = usb_pull.acquire_lock(lock_path)
        self.assertIsNotNone(lf)
        try:
            env = os.environ.copy()
            env["USB_PULL_LOCK_FILE"] = lock_path
            env["USB_PULL_OUT"] = untouched_out
            env["USB_PULL_STATE_FILE"] = os.path.join(self.tmpdir, "untouched_state.json")
            proc = subprocess.run(
                [sys.executable, os.path.join(DECK_DIR, "usb_pull.py")],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("another instance holds", proc.stdout)
            self.assertFalse(os.path.exists(untouched_out))
            self.assertFalse(os.path.exists(env["USB_PULL_STATE_FILE"]))
            with open(lock_path, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), str(os.getpid()))
        finally:
            lf.close()

    def test_sync_stages_dot_prefixed_part_and_sweeps_dot_and_legacy_orphans(self):
        os.makedirs(self.out_dir, exist_ok=True)
        legacy_orphan = os.path.join(self.out_dir, "legacy.pcap.99999.part")
        hidden_orphan = os.path.join(self.out_dir, ".hidden.dlf.99999.part")
        for p in (legacy_orphan, hidden_orphan):
            with open(p, "wb") as fh:
                fh.write(b"O" * 128)

        staged_names = []
        orig_download = usb_pull._download_file

        def spy_download(fname, tmp_path, tok, max_bytes, base=None):
            staged_names.append(os.path.basename(tmp_path))
            return orig_download(fname, tmp_path, tok, max_bytes, base=base)

        self.remote_files["fresh.pcap"] = _make_valid_pcap(128, b"F")
        with mock.patch("usb_pull._is_pid_alive", return_value=False), mock.patch(
            "usb_pull._download_file", side_effect=spy_download
        ):
            got = usb_pull.sync()

        self.assertEqual(got, 1)
        self.assertEqual(staged_names, [f".fresh.pcap.{os.getpid()}.part"])
        self.assertFalse(os.path.exists(legacy_orphan))
        self.assertFalse(os.path.exists(hidden_orphan))
        self.assertEqual(os.listdir(self.out_dir), ["fresh.pcap"])


if __name__ == "__main__":
    unittest.main()
