#!/usr/bin/env python3
"""Unit tests for deck/usb_pull.py streaming downloads, eviction tracking, and channel_down reporting."""

import hashlib
import hmac
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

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
                    links = "\n".join(
                        f'<a href="{name}">{name}</a>'
                        for name in sorted(test_case.remote_files.keys())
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
        self._orig_last_sync_status = usb_pull._last_sync_status
        self._orig_env_token = os.environ.get("USB_PULL_TOKEN")

        os.environ["USB_PULL_TOKEN"] = self.test_token
        usb_pull.BASE = f"http://127.0.0.1:{self.port}/"
        usb_pull.OUT = self.out_dir
        usb_pull.STATE = self.state_file
        usb_pull.TOKEN_FILE = os.path.join(self.tmpdir, "missing_usb_pull_token")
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
        usb_pull.CAP = self._orig_cap
        usb_pull.MAX_EVICTED = self._orig_max_evicted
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


if __name__ == "__main__":
    unittest.main()
