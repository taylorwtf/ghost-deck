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
import time
import tracemalloc
import unittest
import urllib.error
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
        self.listing_status_code = None
        self.listing_auth_mode = "hmac"

        test_case = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _send_auth_header(self, mode="hmac"):
                nonce = self.headers.get(usb_pull.HEADER_NONCE, "")
                if mode == "hmac":
                    self.send_header(
                        usb_pull.HEADER_AUTH,
                        _resp_hmac(test_case.test_token, self.path, nonce),
                    )
                elif mode == "bad_hmac":
                    self.send_header(usb_pull.HEADER_AUTH, "0" * 64)
                elif mode == "reflect":
                    self.send_header(
                        usb_pull.HEADER_AUTH,
                        self.headers.get(usb_pull.HEADER_AUTH, ""),
                    )
                elif mode == "none":
                    pass

            def do_GET(self):
                if not test_case.server_enabled:
                    self.send_response(503)
                    self.end_headers()
                    return
                if self.path == "/":
                    if test_case.listing_status_code is not None:
                        self.send_response(test_case.listing_status_code)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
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
                    self._send_auth_header(mode=test_case.listing_auth_mode)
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
        self._orig_cap = usb_pull.CAP
        self._orig_max_evicted = usb_pull.MAX_EVICTED
        self._orig_max_files_per_sync = usb_pull.MAX_FILES_PER_SYNC
        self._orig_max_failed_files = usb_pull.MAX_FAILED_FILES
        self._orig_last_sync_status = usb_pull._last_sync_status
        self._orig_last_sync_error = usb_pull._last_sync_error
        self._orig_env_token = os.environ.get("USB_PULL_TOKEN")

        os.environ["USB_PULL_TOKEN"] = self.test_token
        usb_pull.BASE = f"http://127.0.0.1:{self.port}/"
        usb_pull.OUT = self.out_dir
        usb_pull.STATE = self.state_file
        usb_pull.TOKEN_FILE = os.path.join(self.tmpdir, "missing_usb_pull_token")
        usb_pull.CAP = 250 * 1024 * 1024
        usb_pull.MAX_EVICTED = 2000
        usb_pull.MAX_FAILED_FILES = 256
        usb_pull._last_sync_status = None
        usb_pull._last_sync_error = None

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        usb_pull.BASE = self._orig_base
        usb_pull.OUT = self._orig_out
        usb_pull.STATE = self._orig_state
        usb_pull.TOKEN_FILE = self._orig_token_file
        usb_pull.CAP = self._orig_cap
        usb_pull.MAX_EVICTED = self._orig_max_evicted
        usb_pull.MAX_FILES_PER_SYNC = self._orig_max_files_per_sync
        usb_pull.MAX_FAILED_FILES = self._orig_max_failed_files
        usb_pull._last_sync_status = self._orig_last_sync_status
        usb_pull._last_sync_error = self._orig_last_sync_error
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
        env = os.environ.copy()
        env["USB_PULL_OUT"] = uncreated_out
        env["USB_PULL_STATE_FILE"] = os.path.join(uncreated_state_dir, "usb_pull_state.json")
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
        tmp_symlink = os.path.join(self.out_dir, f"escape.pcap.{os.getpid()}.part")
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

    def test_listing_auth_failures_return_auth_failed_and_never_leak_token(self):
        # Seed evicted history first
        usb_pull.CAP = 100 * 1024
        self.remote_files["a_old.pcap"] = _make_valid_pcap(80 * 1024, b"1")
        self.remote_files["b_new.pcap"] = _make_valid_pcap(80 * 1024, b"2")
        self.assertEqual(usb_pull.sync(), 2)

        # Test bad_hmac, missing auth, reflected auth
        for mode in ("bad_hmac", "none", "reflect"):
            usb_pull._last_sync_status = None
            usb_pull._last_sync_error = None
            self.listing_status_code = None
            self.listing_auth_mode = mode
            with self.assertLogs("usb_pull", level="WARNING") as cm:
                res = usb_pull.sync()
                # Repeated identical failure should not spam warnings
                res_repeat = usb_pull.sync()
            self.assertEqual(res, "auth_failed", f"mode={mode}")
            self.assertEqual(res_repeat, "auth_failed", f"mode={mode}")
            self.assertEqual(len(cm.output), 1, cm.output)
            self.assertNotIn(self.test_token, "\n".join(cm.output))
            with open(self.state_file, "r", encoding="utf-8") as fh:
                raw_state = fh.read()
            st = json.loads(raw_state)
            self.assertEqual(st["status"], "auth_failed")
            self.assertEqual(st["errors"], 1)
            self.assertIn("authentication", st["last_error"].lower())
            self.assertLessEqual(len(st["last_error"]), usb_pull.MAX_ERROR_LEN)
            self.assertIn("a_old.pcap", st["evicted"])
            self.assertNotIn(self.test_token, raw_state)

        # Test HTTP 401 and HTTP 403
        self.listing_auth_mode = "hmac"
        for code in (401, 403):
            self.listing_status_code = code
            with self.assertLogs("usb_pull", level="WARNING") as cm:
                res = usb_pull.sync()
            self.assertEqual(res, "auth_failed", f"HTTP {code}")
            self.assertEqual(len(cm.output), 1, cm.output)
            with open(self.state_file, "r", encoding="utf-8") as fh:
                st = json.load(fh)
            self.assertEqual(st["status"], "auth_failed")
            self.assertEqual(st["errors"], 1)
            self.assertIn(str(code), st["last_error"])
            self.assertIn("a_old.pcap", st["evicted"])

        # Test cross-origin redirect and token redaction in error details
        self.listing_status_code = None
        with mock.patch(
            "usb_pull._open_authenticated",
            side_effect=PermissionError(
                f"Refusing cross-origin redirect (leak={self.test_token})"
            ),
        ), self.assertLogs("usb_pull", level="WARNING") as cm:
            res = usb_pull.sync()
        self.assertEqual(res, "auth_failed")
        self.assertNotIn(self.test_token, "\n".join(cm.output))
        with open(self.state_file, "r", encoding="utf-8") as fh:
            raw_state = fh.read()
        st = json.loads(raw_state)
        self.assertEqual(st["status"], "auth_failed")
        self.assertEqual(st["errors"], 1)
        self.assertIn("cross-origin redirect", st["last_error"])
        self.assertIn("[REDACTED]", st["last_error"])
        self.assertNotIn(self.test_token, raw_state)

    def test_listing_channel_down_records_error_and_logs_on_transition(self):
        usb_pull.CAP = 100 * 1024
        self.remote_files["a_old.pcap"] = _make_valid_pcap(80 * 1024, b"1")
        self.remote_files["b_new.pcap"] = _make_valid_pcap(80 * 1024, b"2")
        self.assertEqual(usb_pull.sync(), 2)

        # Timeout error -> channel_down with errors=1 and last_error
        with mock.patch(
            "usb_pull._open_authenticated", side_effect=TimeoutError("timed out")
        ), self.assertLogs("usb_pull", level="WARNING") as cm:
            res1 = usb_pull.sync()
            res2 = usb_pull.sync()
        self.assertEqual(res1, "channel_down")
        self.assertEqual(res2, "channel_down")
        self.assertEqual(len(cm.output), 1, cm.output)
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "channel_down")
        self.assertEqual(st["errors"], 1)
        self.assertIn("timed out", st["last_error"])
        self.assertIn("a_old.pcap", st["evicted"])

        # Changing error message emits a new warning
        with mock.patch(
            "usb_pull._open_authenticated",
            side_effect=urllib.error.URLError("Connection refused"),
        ), self.assertLogs("usb_pull", level="WARNING") as cm2:
            res3 = usb_pull.sync()
        self.assertEqual(res3, "channel_down")
        self.assertEqual(len(cm2.output), 1, cm2.output)
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st2 = json.load(fh)
        self.assertEqual(st2["status"], "channel_down")
        self.assertEqual(st2["errors"], 1)
        self.assertIn("Connection refused", st2["last_error"])

    def test_failed_files_backoff_persists_skips_and_recovers(self):
        self.remote_files["corrupt.pcap"] = b"not a valid pcap"
        self.remote_files["good1.pcap"] = _make_valid_pcap(128, b"G")

        t0 = 1700000000.0
        with mock.patch("usb_pull.time.time", return_value=t0):
            got1 = usb_pull.sync()
        self.assertEqual(got1, 1)
        self.assertEqual(self.download_counts.get("corrupt.pcap"), 1)
        self.assertTrue(os.path.exists(os.path.join(self.out_dir, "good1.pcap")))

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st1 = json.load(fh)
        self.assertEqual(st1["status"], "degraded")
        self.assertEqual(st1["errors"], 1)
        self.assertEqual(st1["backed_off"], 1)
        entry1 = st1["failed_files"]["corrupt.pcap"]
        self.assertEqual(entry1["count"], 1)
        self.assertEqual(entry1["next_retry_at"], int(t0 + usb_pull.BACKOFF_BASE_SECONDS))
        self.assertIn("corrupt.pcap", entry1["error"])

        # Simulate a fresh process 45s later with a new healthy file added
        usb_pull._last_sync_status = None
        usb_pull._last_sync_error = None
        self.remote_files["good2.pcap"] = _make_valid_pcap(128, b"H")
        with mock.patch("usb_pull.time.time", return_value=t0 + 45.0):
            got2 = usb_pull.sync()
        self.assertEqual(got2, 1)
        # corrupt.pcap must be skipped without re-downloading
        self.assertEqual(self.download_counts.get("corrupt.pcap"), 1)
        self.assertTrue(os.path.exists(os.path.join(self.out_dir, "good2.pcap")))
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st2 = json.load(fh)
        self.assertEqual(st2["status"], "ok")
        self.assertEqual(st2["errors"], 0)
        self.assertEqual(st2["backed_off"], 1)
        self.assertIn("corrupt.pcap", st2["failed_files"])

        # After first backoff expires, second deterministic ValueError gets 6h cooldown
        t2 = t0 + usb_pull.BACKOFF_BASE_SECONDS + 1.0
        with mock.patch("usb_pull.time.time", return_value=t2):
            got3 = usb_pull.sync()
        self.assertEqual(got3, 0)
        self.assertEqual(self.download_counts.get("corrupt.pcap"), 2)
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st3 = json.load(fh)
        entry2 = st3["failed_files"]["corrupt.pcap"]
        self.assertEqual(entry2["count"], 2)
        self.assertEqual(
            entry2["next_retry_at"],
            int(t2 + usb_pull.DETERMINISTIC_COOLDOWN_SECONDS),
        )

        # Once fixed and cooldown expires, file succeeds and is pruned from failed_files
        self.remote_files["corrupt.pcap"] = _make_valid_pcap(128, b"F")
        t3 = t2 + usb_pull.DETERMINISTIC_COOLDOWN_SECONDS + 1.0
        with mock.patch("usb_pull.time.time", return_value=t3):
            got4 = usb_pull.sync()
        self.assertEqual(got4, 1)
        self.assertTrue(os.path.exists(os.path.join(self.out_dir, "corrupt.pcap")))
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st4 = json.load(fh)
        self.assertEqual(st4["status"], "ok")
        self.assertNotIn("failed_files", st4)
        self.assertNotIn("backed_off", st4)

    def test_transient_exponential_backoff_prune_and_cap(self):
        self.remote_files["flaky.pcap"] = _make_valid_pcap(128, b"T")
        now = 1700000000.0
        expected_delays = [300, 600, 1200, 2400, 4800, 9600, 19200, 21600, 21600]
        for idx, expected_delay in enumerate(expected_delays, start=1):
            with mock.patch("usb_pull.time.time", return_value=now), mock.patch(
                "usb_pull._download_file", side_effect=RuntimeError("reset by peer")
            ):
                got = usb_pull.sync()
            self.assertEqual(got, 0)
            with open(self.state_file, "r", encoding="utf-8") as fh:
                st = json.load(fh)
            entry = st["failed_files"]["flaky.pcap"]
            self.assertEqual(entry["count"], idx)
            self.assertEqual(entry["next_retry_at"], int(now + expected_delay))
            now = float(entry["next_retry_at"]) + 1.0

        # Disappearing from remote listing prunes entry
        self.remote_files.pop("flaky.pcap")
        with mock.patch("usb_pull.time.time", return_value=now):
            usb_pull.sync()
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st_pruned = json.load(fh)
        self.assertNotIn("failed_files", st_pruned)
        self.assertNotIn("backed_off", st_pruned)

        # failed_files map is capped at MAX_FAILED_FILES
        usb_pull.MAX_FAILED_FILES = 3
        for idx in range(5):
            self.remote_files[f"bad_{idx:02d}.pcap"] = b"invalid"
        with mock.patch("usb_pull.time.time", return_value=now):
            usb_pull.sync()
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st_capped = json.load(fh)
        self.assertEqual(len(st_capped["failed_files"]), 3)
        self.assertEqual(st_capped["backed_off"], 3)


if __name__ == "__main__":
    unittest.main()
