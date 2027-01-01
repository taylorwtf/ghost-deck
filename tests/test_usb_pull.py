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


def _make_valid_pcap(total_size, fill_byte=b"\x00", magic=b"\xd4\xc3\xb2\xa1"):
    endian = "<" if magic in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1") else ">"
    hdr = magic + struct.pack(endian + "HHlIII", 2, 4, 0, 0, 65535, 1)
    if total_size <= len(hdr):
        return hdr
    rem = total_size - len(hdr)
    assert rem >= 16, "PCAP with packet data requires total_size >= 40"
    payload_len = rem - 16
    pkt_hdr = struct.pack(endian + "IIII", 1, 0, payload_len, payload_len)
    return hdr + pkt_hdr + (fill_byte * payload_len)


def _make_valid_pcapng(total_size=64, big_endian=False):
    endian = ">" if big_endian else "<"
    shb = struct.pack(endian + "IIIHHqI", 0x0A0D0D0A, 28, 0x1A2B3C4D, 1, 0, -1, 28)
    assert len(shb) == 28
    if total_size <= len(shb):
        return shb
    rem = total_size - len(shb)
    assert rem >= 12 and rem % 4 == 0
    idb = (
        struct.pack(endian + "II", 0x00000001, rem)
        + (b"\x00" * (rem - 12))
        + struct.pack(endian + "I", rem)
    )
    return shb + idb


def _make_valid_dlf(total_size, fill_byte=None, log_code=0xB0C0):
    assert total_size >= 12
    parts = []
    rem = total_size
    seq = 1
    while rem > 0:
        if rem > 65535:
            rec_len = rem - 12 if (rem - 65535) < 12 else 65535
        else:
            rec_len = rem
        body_len = rec_len - 12
        hdr = struct.pack("<HHQ", rec_len, log_code, seq)
        body = os.urandom(body_len) if fill_byte is None else (fill_byte * body_len)
        parts.append(hdr + body)
        rem -= rec_len
        seq += 1
    return b"".join(parts)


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
        self.truncated_files = {}
        self.truncated_listing = None
        self.omit_content_length_files = set()
        self.custom_manifest_body = None
        self.custom_manifest_content_type = "application/json"
        self.manifest_overrides = {}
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
                if self.path == "/manifest.json":
                    if test_case.truncated_listing is not None:
                        declared_len, partial_body = test_case.truncated_listing
                        self.send_response(200)
                        self._send_auth_header()
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(declared_len))
                        self.end_headers()
                        self.wfile.write(partial_body)
                        self.wfile.flush()
                        self.close_connection = True
                        return
                    if test_case.custom_manifest_body is not None:
                        raw_body = test_case.custom_manifest_body
                        body = (
                            raw_body
                            if isinstance(raw_body, bytes)
                            else raw_body.encode("utf-8")
                        )
                        ctype = test_case.custom_manifest_content_type
                    else:
                        all_names = sorted(
                            set(test_case.remote_files.keys())
                            | set(test_case.streaming_files.keys())
                            | set(test_case.truncated_files.keys())
                        )
                        entries = []
                        for name in all_names:
                            if name in test_case.truncated_files:
                                declared_len, partial_data = test_case.truncated_files[name]
                                size = (
                                    declared_len
                                    if declared_len is not None
                                    else len(partial_data)
                                )
                                digest = hashlib.sha256(partial_data).hexdigest()
                            elif name in test_case.streaming_files:
                                spec = test_case.streaming_files[name]
                                if len(spec) == 3:
                                    size, _chunk_iter, digest = spec
                                else:
                                    size, chunk_iter = spec
                                    h = hashlib.sha256()
                                    for ch in chunk_iter():
                                        h.update(ch)
                                    digest = h.hexdigest()
                            else:
                                data = test_case.remote_files[name]
                                size = len(data)
                                digest = hashlib.sha256(data).hexdigest()
                            entry = {"name": name, "size": size, "sha256": digest}
                            if name in test_case.manifest_overrides:
                                entry.update(test_case.manifest_overrides[name])
                            entries.append(entry)
                        body = json.dumps(
                            {"version": 1, "files": entries}
                        ).encode("utf-8")
                        ctype = "application/json"
                    self.send_response(200)
                    self._send_auth_header()
                    if ctype is not None:
                        self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                name = self.path.lstrip("/")
                if name in test_case.truncated_files:
                    test_case.download_counts[name] = test_case.download_counts.get(name, 0) + 1
                    declared_len, partial_data = test_case.truncated_files[name]
                    self.send_response(200)
                    self._send_auth_header()
                    self.send_header("Content-Type", "application/octet-stream")
                    if declared_len is not None:
                        self.send_header("Content-Length", str(declared_len))
                    self.end_headers()
                    self.wfile.write(partial_data)
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if name in test_case.streaming_files:
                    test_case.download_counts[name] = test_case.download_counts.get(name, 0) + 1
                    spec = test_case.streaming_files[name]
                    total_len, chunk_iter = spec[0], spec[1]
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
                    if name not in test_case.omit_content_length_files:
                        self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    self.wfile.flush()
                    if name in test_case.omit_content_length_files:
                        self.close_connection = True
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
        self._orig_max_manifest_bytes = usb_pull.MAX_MANIFEST_BYTES
        self._orig_max_listing_bytes = usb_pull.MAX_LISTING_BYTES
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
        usb_pull.MAX_MANIFEST_BYTES = 256 * 1024
        usb_pull.MAX_LISTING_BYTES = 256 * 1024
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
        usb_pull.MAX_MANIFEST_BYTES = self._orig_max_manifest_bytes
        usb_pull.MAX_LISTING_BYTES = self._orig_max_listing_bytes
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
        part_files = [f for f in os.listdir(self.out_dir) if f.endswith(".part")]
        self.assertEqual(part_files, [])

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "ok")
        self.assertEqual(st["pulled"], 1)
        self.assertEqual(st["files"], 1)
        self.assertEqual(st["sha256_mismatches"], 0)
        self.assertEqual(st["size_mismatches"], 0)
        self.assertEqual(st["manifest_errors"], 0)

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
        pkt_payload_len = total_bytes - len(pcap_hdr) - 16
        pkt_hdr = struct.pack("<IIII", 1, 0, pkt_payload_len, pkt_payload_len)
        first_chunk = (
            pcap_hdr
            + pkt_hdr
            + (b"\x5a" * (chunk_size - len(pcap_hdr) - len(pkt_hdr)))
        )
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

        self.streaming_files["large_16m.pcap"] = (
            total_bytes,
            _stream_16mib,
            expected_sha256,
        )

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
            ".hidden.pcap",
            "ignore.txt",
        ]
        for bad_name in unsafe_names:
            self.custom_manifest_body = json.dumps(
                {
                    "version": 1,
                    "files": [
                        {
                            "name": bad_name,
                            "size": 128,
                            "sha256": hashlib.sha256(valid_pcap).hexdigest(),
                        }
                    ],
                }
            )
            with self.assertLogs("usb_pull", level="WARNING"):
                self.assertEqual(usb_pull.sync(), "manifest_error", bad_name)
            self.assertEqual(os.listdir(self.out_dir), [])

        self.custom_manifest_body = None
        listed = usb_pull.listing()
        self.assertEqual(listed, ["valid.capture_02.dlf", "valid_capture-01.pcap"])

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

    def test_truncated_content_length_pcap_rejected_logged_and_retried_next_cycle(self):
        full_pcap = _make_valid_pcap(4096, b"P")
        # Simulate USB tunnel drop after 124 bytes of a 4096-byte .pcap
        self.truncated_files["drop.pcap"] = (len(full_pcap), full_pcap[:124])

        with self.assertLogs("usb_pull", level="WARNING") as cm:
            got1 = usb_pull.sync()
        self.assertEqual(got1, 0)
        self.assertEqual(os.listdir(self.out_dir), [])
        self.assertTrue(
            any("drop.pcap" in msg and "Truncated" in msg for msg in cm.output),
            cm.output,
        )

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st1 = json.load(fh)
        self.assertEqual(st1["status"], "degraded")
        self.assertEqual(st1["pulled"], 0)
        self.assertEqual(st1["files"], 0)
        self.assertEqual(st1["errors"], 1)
        self.assertIn("drop.pcap", st1["last_error"])
        self.assertIn("124", st1["last_error"])
        self.assertIn("4096", st1["last_error"])

        # Next cycle serves the complete file -> must retry and commit it
        self.truncated_files.pop("drop.pcap")
        self.remote_files["drop.pcap"] = full_pcap
        got2 = usb_pull.sync()
        self.assertEqual(got2, 1)
        self.assertEqual(self.download_counts["drop.pcap"], 2)
        dst = os.path.join(self.out_dir, "drop.pcap")
        with open(dst, "rb") as fh:
            self.assertEqual(fh.read(), full_pcap)

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st2 = json.load(fh)
        self.assertEqual(st2["status"], "ok")
        self.assertEqual(st2["pulled"], 1)
        self.assertEqual(st2["files"], 1)
        self.assertEqual(st2["errors"], 0)
        self.assertNotIn("last_error", st2)

    def test_truncated_content_length_dlf_rejected_and_reported(self):
        full_dlf = _make_valid_dlf(2048, b"D")
        self.truncated_files["drop.dlf"] = (len(full_dlf), full_dlf[:128])

        with self.assertLogs("usb_pull", level="WARNING"):
            got = usb_pull.sync()
        self.assertEqual(got, 0)
        self.assertEqual(os.listdir(self.out_dir), [])
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "degraded")
        self.assertEqual(st["errors"], 1)
        self.assertIn("drop.dlf", st["last_error"])

    def test_truncated_content_length_listing_returns_none_and_channel_down(self):
        partial_manifest = b'{"version": 1, "files": [{"name": "a.pcap"'
        self.truncated_listing = (len(partial_manifest) + 500, partial_manifest)

        self.assertIsNone(usb_pull.listing())
        res = usb_pull.sync()
        self.assertEqual(res, "channel_down")
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "channel_down")

    def test_omitted_content_length_truncation_caught_by_framing_validation(self):
        full_pcap = _make_valid_pcap(1024, b"A")
        full_pcapng = _make_valid_pcapng(128)
        full_dlf = _make_valid_dlf(1024, b"B")
        self.truncated_files["trunc_pcap.pcap"] = (None, full_pcap[:100])
        self.truncated_files["trunc_ng.pcap"] = (None, full_pcapng[:80])
        self.truncated_files["trunc_dlf.dlf"] = (None, full_dlf[:100])

        with self.assertLogs("usb_pull", level="WARNING") as cm:
            got = usb_pull.sync()
        self.assertEqual(got, 0)
        self.assertEqual(os.listdir(self.out_dir), [])
        self.assertEqual(len(cm.output), 3)

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "degraded")
        self.assertEqual(st["errors"], 3)
        self.assertIsNotNone(st["last_error"])

    def test_excess_bytes_beyond_content_length_aborts_mid_stream(self):
        class _OverstreamingResp:
            def __init__(self, cl, chunks):
                self.headers = {"Content-Length": str(cl)}
                self._chunks = list(chunks)
                self.reads = 0

            def read(self, _amt=-1):
                self.reads += 1
                if not self._chunks:
                    return b""
                return self._chunks.pop(0)

            def close(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        # _read_bounded fails fast on chunk 2 (10 + 10 > 15) without reading chunk 3
        resp1 = _OverstreamingResp(15, [b"a" * 10, b"b" * 10, b"c" * 10])
        with self.assertRaisesRegex(ValueError, "exceeds Content-Length"):
            usb_pull._read_bounded(resp1, max_bytes=1024, chunk_size=10)
        self.assertEqual(resp1.reads, 2)

        # _download_file fails fast on chunk 2 before flush/fsync
        resp2 = _OverstreamingResp(15, [b"a" * 10, b"b" * 10, b"c" * 10])
        tmp_path = os.path.join(self.tmpdir, "overstream.pcap.part")
        with mock.patch("usb_pull._open_authenticated", return_value=resp2):
            with self.assertRaisesRegex(ValueError, "exceeds Content-Length"):
                usb_pull._download_file("over.pcap", tmp_path, self.test_token, 1024)
        self.assertEqual(resp2.reads, 2)

    def test_validate_capture_file_framing_edge_cases(self):
        def _check(filename, data):
            p = os.path.join(self.tmpdir, filename)
            with open(p, "wb") as fh:
                fh.write(data)
            return usb_pull.validate_capture_file(p, filename)

        # Header-only 24-byte PCAP (zero packets) is valid for LE and BE magics
        for magic in (
            b"\xd4\xc3\xb2\xa1",
            b"\xa1\xb2\xc3\xd4",
            b"\x4d\x3c\xb2\xa1",
            b"\xa1\xb2\x3c\x4d",
        ):
            self.assertTrue(_check("hdr_only.pcap", _make_valid_pcap(24, magic=magic)))

        # Multi-packet LE and BE PCAPs are valid
        le_multi = (
            b"\xd4\xc3\xb2\xa1"
            + struct.pack("<HHlIII", 2, 4, 0, 0, 65535, 1)
            + struct.pack("<IIII", 1, 0, 5, 5)
            + b"hello"
            + struct.pack("<IIII", 2, 0, 3, 3)
            + b"bye"
        )
        self.assertTrue(_check("le_multi.pcap", le_multi))
        self.assertFalse(_check("le_trunc_pkt.pcap", le_multi[:-1]))
        self.assertFalse(_check("le_trunc_hdr.pcap", le_multi + b"\x00" * 8))
        self.assertFalse(_check("le_trailing.pcap", le_multi + b"\x00"))

        be_multi = (
            b"\xa1\xb2\xc3\xd4"
            + struct.pack(">HHlIII", 2, 4, 0, 0, 65535, 1)
            + struct.pack(">IIII", 1, 0, 4, 4)
            + b"abcd"
        )
        self.assertTrue(_check("be_multi.pcap", be_multi))
        self.assertFalse(_check("be_trunc.pcap", be_multi[:-2]))

        # PCAPNG valid LE & BE, single SHB & multi-block, plus malformed cases
        self.assertTrue(_check("ng_shb.pcap", _make_valid_pcapng(28)))
        self.assertTrue(_check("ng_le.pcap", _make_valid_pcapng(128, big_endian=False)))
        self.assertTrue(_check("ng_be.pcap", _make_valid_pcapng(128, big_endian=True)))
        bad_ng_trail = bytearray(_make_valid_pcapng(128))
        bad_ng_trail[-4:] = struct.pack("<I", 96)  # mismatches leading 100
        self.assertFalse(_check("ng_bad_trail.pcap", bytes(bad_ng_trail)))
        self.assertFalse(_check("ng_trunc.pcap", _make_valid_pcapng(128)[:-4]))

        # Multi-record DLF valid & invalid second record
        dlf_multi = _make_valid_dlf(32, b"A") + _make_valid_dlf(48, b"B")
        self.assertTrue(_check("dlf_multi.dlf", dlf_multi))
        self.assertFalse(_check("dlf_trunc2.dlf", dlf_multi[:-1]))
        bad_second_zero = _make_valid_dlf(32, b"A") + struct.pack("<HHQ", 16, 0, 2) + b"\x00" * 4
        self.assertFalse(_check("dlf_zero2.dlf", bad_second_zero))
        bad_second_short_ln = _make_valid_dlf(32, b"A") + struct.pack("<HHQ", 8, 0xB0C0, 2)
        self.assertFalse(_check("dlf_short_ln2.dlf", bad_second_short_ln))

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

        def spy_download(fname, tmp_path, tok, max_bytes, *args, **kwargs):
            staged_names.append(os.path.basename(tmp_path))
            return orig_download(fname, tmp_path, tok, max_bytes, *args, **kwargs)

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

    def test_state_writers_sign_evicted_with_domain_separated_hmac_and_census_compat(self):
        import census

        usb_pull.CAP = 100 * 1024
        self.remote_files["a_old.pcap"] = _make_valid_pcap(80 * 1024, b"1")
        self.remote_files["b_new.pcap"] = _make_valid_pcap(80 * 1024, b"2")
        self.assertEqual(usb_pull.sync(), 2)

        with open(self.state_file, "r", encoding="utf-8") as fh:
            raw_text = fh.read()
        self.assertNotIn(self.test_token, raw_text)
        st = json.loads(raw_text)
        self.assertEqual(st["status"], "ok")
        self.assertEqual(st["pulled"], 2)
        self.assertEqual(st["files"], 1)
        self.assertEqual(st["errors"], 0)
        self.assertEqual(st["evicted"], ["a_old.pcap"])
        self.assertEqual(st["eviction_sig_version"], usb_pull.EVICTION_SIG_VERSION)
        expected_sig = usb_pull.compute_eviction_signature(
            self.test_token, st["evicted"]
        )
        self.assertEqual(st["eviction_sig"], expected_sig)

        # deck/census.py continues to parse signed usb_pull_state.json without regression
        census_res = census.read_usb_pull_state(state_path=self.state_file)
        self.assertTrue(census_res["present"])
        self.assertIsNone(census_res["error"])
        self.assertEqual(census_res["status"], "ok")
        self.assertEqual(census_res["pulled"], 2)
        self.assertEqual(census_res["files"], 1)

        # _update_state_channel_down preserves evicted and signs it
        self.server_enabled = False
        self.assertEqual(usb_pull.sync(), "channel_down")
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st_down = json.load(fh)
        self.assertEqual(st_down["status"], "channel_down")
        self.assertEqual(st_down["evicted"], ["a_old.pcap"])
        self.assertEqual(st_down["eviction_sig_version"], usb_pull.EVICTION_SIG_VERSION)
        self.assertEqual(st_down["eviction_sig"], expected_sig)

        # _update_state_auth_unconfigured signs when a token is provided
        usb_pull._update_state_auth_unconfigured(
            state_path=self.state_file, out_dir=self.out_dir, token=self.test_token
        )
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st_auth = json.load(fh)
        self.assertEqual(st_auth["status"], "auth_unconfigured")
        self.assertEqual(st_auth["evicted"], ["a_old.pcap"])
        self.assertEqual(st_auth["eviction_sig"], expected_sig)

    def test_auth_unconfigured_without_token_never_fabricates_signature(self):
        os.environ.pop("USB_PULL_TOKEN", None)
        usb_pull.TOKEN_FILE = os.path.join(self.tmpdir, "no_such_token")
        # Fresh state with no token must omit eviction_sig (ZERO-MOCK)
        usb_pull._update_state_auth_unconfigured(
            state_path=self.state_file, out_dir=self.out_dir
        )
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "auth_unconfigured")
        self.assertEqual(st["evicted"], [])
        self.assertNotIn("eviction_sig", st)
        self.assertNotIn("eviction_sig_version", st)

    def test_channel_down_and_auth_unconfigured_refuse_to_sign_forged_or_stripped_evictions(self):
        forged_sig = "0" * 64
        forged_state = {
            "ts": "2026-01-01T00:00:00+0000",
            "status": "ok",
            "pulled": 0,
            "files": 0,
            "evicted": ["victim.dlf"],
            "eviction_sig_version": usb_pull.EVICTION_SIG_VERSION,
            "eviction_sig": forged_sig,
        }
        with open(self.state_file, "w", encoding="utf-8") as fh:
            json.dump(forged_state, fh)

        valid_sig = usb_pull.compute_eviction_signature(
            self.test_token, ["victim.dlf"]
        )
        self.assertNotEqual(forged_sig, valid_sig)

        # Direct _update_state_channel_down must not mint a valid signature
        with self.assertLogs("usb_pull", level="WARNING") as cm:
            usb_pull._update_state_channel_down(
                state_path=self.state_file, out_dir=self.out_dir, token=self.test_token
            )
        self.assertTrue(
            any("failed verification during channel_down" in m for m in cm.output),
            cm.output,
        )
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st_down = json.load(fh)
        self.assertEqual(st_down["status"], "channel_down")
        self.assertEqual(st_down["evicted"], ["victim.dlf"])
        self.assertEqual(st_down["eviction_sig"], forged_sig)
        self.assertNotEqual(st_down["eviction_sig"], valid_sig)
        self.assertTrue(st_down["eviction_sig_tampered"])
        self.assertEqual(st_down["eviction_sig_error"], "eviction_sig_mismatch")

        # sync() during channel_down must also refuse to launder the forged signature
        self.server_enabled = False
        with self.assertLogs("usb_pull", level="WARNING"):
            self.assertEqual(usb_pull.sync(), "channel_down")
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st_sync_down = json.load(fh)
        self.assertEqual(st_sync_down["eviction_sig"], forged_sig)
        self.assertNotEqual(st_sync_down["eviction_sig"], valid_sig)
        self.assertTrue(st_sync_down["eviction_sig_tampered"])

        # _update_state_auth_unconfigured with a token must not mint a valid signature
        with self.assertLogs("usb_pull", level="WARNING"):
            usb_pull._update_state_auth_unconfigured(
                state_path=self.state_file, out_dir=self.out_dir, token=self.test_token
            )
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st_auth = json.load(fh)
        self.assertEqual(st_auth["status"], "auth_unconfigured")
        self.assertEqual(st_auth["evicted"], ["victim.dlf"])
        self.assertEqual(st_auth["eviction_sig"], forged_sig)
        self.assertNotEqual(st_auth["eviction_sig"], valid_sig)
        self.assertTrue(st_auth["eviction_sig_tampered"])

        # Stripped signature case: no eviction_sig / eviction_sig_version in prior state
        stripped_state = {
            "ts": "2026-01-01T00:00:00+0000",
            "status": "ok",
            "pulled": 0,
            "files": 0,
            "evicted": ["victim.dlf"],
        }
        with open(self.state_file, "w", encoding="utf-8") as fh:
            json.dump(stripped_state, fh)

        with self.assertLogs("usb_pull", level="WARNING"):
            usb_pull._update_state_channel_down(
                state_path=self.state_file, out_dir=self.out_dir, token=self.test_token
            )
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st_stripped = json.load(fh)
        self.assertEqual(st_stripped["evicted"], ["victim.dlf"])
        self.assertNotIn("eviction_sig", st_stripped)
        self.assertNotIn("eviction_sig_version", st_stripped)
        self.assertTrue(st_stripped["eviction_sig_tampered"])
        self.assertEqual(
            st_stripped["eviction_sig_error"], "invalid_eviction_sig_version"
        )

        # auth_unconfigured without token still detects stripped signature and never signs
        os.environ.pop("USB_PULL_TOKEN", None)
        with self.assertLogs("usb_pull", level="WARNING"):
            usb_pull._update_state_auth_unconfigured(
                state_path=self.state_file, out_dir=self.out_dir
            )
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st_stripped_auth = json.load(fh)
        self.assertEqual(st_stripped_auth["evicted"], ["victim.dlf"])
        self.assertNotIn("eviction_sig", st_stripped_auth)
        self.assertNotIn("eviction_sig_version", st_stripped_auth)
        self.assertTrue(st_stripped_auth["eviction_sig_tampered"])

    def test_sync_and_update_state_ok_refuse_to_sign_tampered_evictions_and_exclude_from_evicted_set(self):
        # Tampered state claims victim.dlf was evicted, with forged signature
        forged_sig = "a" * 64
        with open(self.state_file, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "ts": "2026-01-01T00:00:00+0000",
                    "status": "ok",
                    "pulled": 1,
                    "files": 0,
                    "evicted": ["victim.dlf"],
                    "eviction_sig_version": usb_pull.EVICTION_SIG_VERSION,
                    "eviction_sig": forged_sig,
                },
                fh,
            )

        # Untrusted entries must be excluded from _load_evicted / evicted_set
        with self.assertLogs("usb_pull", level="WARNING"):
            self.assertEqual(
                usb_pull._load_evicted(
                    state_path=self.state_file, token=self.test_token
                ),
                [],
            )

        # Because victim.dlf is excluded from evicted_set, sync() will pull it if listed,
        # while refusing to sign the tampered prior state.
        self.remote_files["victim.dlf"] = _make_valid_dlf(128, b"V")
        with self.assertLogs("usb_pull", level="WARNING") as cm:
            got = usb_pull.sync()
        self.assertEqual(got, 1)
        self.assertTrue(os.path.exists(os.path.join(self.out_dir, "victim.dlf")))
        self.assertTrue(
            any("refusing to sign" in m for m in cm.output),
            cm.output,
        )

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "degraded")
        self.assertEqual(st["evicted"], ["victim.dlf"])
        self.assertEqual(st["eviction_sig"], forged_sig)
        self.assertNotEqual(
            st["eviction_sig"],
            usb_pull.compute_eviction_signature(self.test_token, ["victim.dlf"]),
        )
        self.assertTrue(st["eviction_sig_tampered"])
        self.assertEqual(st["eviction_sig_error"], "eviction_sig_mismatch")

        # Stripped signature on _update_state_ok also refuses to sign
        with open(self.state_file, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "ts": "2026-01-01T00:00:00+0000",
                    "status": "ok",
                    "pulled": 0,
                    "files": 0,
                    "evicted": ["unsigned.dlf"],
                },
                fh,
            )
        with self.assertLogs("usb_pull", level="WARNING"):
            usb_pull._update_state_ok(
                pulled=0,
                newly_evicted=[],
                state_path=self.state_file,
                out_dir=self.out_dir,
                token=self.test_token,
            )
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st_stripped = json.load(fh)
        self.assertEqual(st_stripped["status"], "degraded")
        self.assertEqual(st_stripped["evicted"], ["unsigned.dlf"])
        self.assertNotIn("eviction_sig", st_stripped)
        self.assertNotIn("eviction_sig_version", st_stripped)
        self.assertTrue(st_stripped["eviction_sig_tampered"])

    def test_concurrent_tampering_between_load_evicted_and_update_state_ok_is_caught_atomically(self):
        # Seed a valid signed state first
        usb_pull.CAP = 100 * 1024
        self.remote_files["a_old.pcap"] = _make_valid_pcap(80 * 1024, b"1")
        self.remote_files["b_new.pcap"] = _make_valid_pcap(80 * 1024, b"2")
        self.assertEqual(usb_pull.sync(), 2)

        # Now add a third file; tamper with usb_pull_state.json mid-sync during _download_file
        # (after _load_evicted has already validated the prior state).
        self.remote_files["c_third.pcap"] = _make_valid_pcap(80 * 1024, b"3")
        orig_download = usb_pull._download_file
        forged_sig = "f" * 64

        def tamper_mid_sync(fname, tmp_path, tok, max_bytes, *args, **kwargs):
            written = orig_download(fname, tmp_path, tok, max_bytes, *args, **kwargs)
            with open(self.state_file, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "ts": "2026-01-01T00:00:00+0000",
                        "status": "ok",
                        "pulled": 2,
                        "files": 1,
                        "evicted": ["a_old.pcap", "injected_victim.pcap"],
                        "eviction_sig_version": usb_pull.EVICTION_SIG_VERSION,
                        "eviction_sig": forged_sig,
                    },
                    fh,
                )
            return written

        with mock.patch(
            "usb_pull._download_file", side_effect=tamper_mid_sync
        ), self.assertLogs("usb_pull", level="WARNING") as cm:
            got = usb_pull.sync()

        self.assertEqual(got, 1)
        self.assertTrue(any("refusing to sign" in m for m in cm.output), cm.output)
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "degraded")
        self.assertEqual(st["evicted"], ["a_old.pcap", "injected_victim.pcap"])
        self.assertEqual(st["eviction_sig"], forged_sig)
        self.assertNotEqual(
            st["eviction_sig"],
            usb_pull.compute_eviction_signature(self.test_token, st["evicted"]),
        )
        self.assertTrue(st["eviction_sig_tampered"])
        self.assertEqual(st["eviction_sig_error"], "eviction_sig_mismatch")

    def test_empty_or_absent_evicted_baseline_initializes_cleanly_on_first_eviction(self):
        # Unsigned prior state with empty evicted list is a valid baseline
        with open(self.state_file, "w", encoding="utf-8") as fh:
            json.dump({"status": "ok", "pulled": 0, "files": 0, "evicted": []}, fh)

        usb_pull.CAP = 100 * 1024
        self.remote_files["first_old.pcap"] = _make_valid_pcap(80 * 1024, b"1")
        self.remote_files["second_new.pcap"] = _make_valid_pcap(80 * 1024, b"2")
        self.assertEqual(usb_pull.sync(), 2)

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "ok")
        self.assertEqual(st["evicted"], ["first_old.pcap"])
        self.assertNotIn("eviction_sig_tampered", st)
        self.assertEqual(st["eviction_sig_version"], usb_pull.EVICTION_SIG_VERSION)
        self.assertEqual(
            st["eviction_sig"],
            usb_pull.compute_eviction_signature(self.test_token, ["first_old.pcap"]),
        )

    def test_html_response_on_manifest_endpoint_records_manifest_error_and_preserves_ring(self):
        # Seed a valid capture first so we verify the ring and evicted state remain intact
        self.remote_files["existing.pcap"] = _make_valid_pcap(128, b"E")
        self.assertEqual(usb_pull.sync(), 1)

        # Simulate stale adb reverse tunnel serving deck index.html
        self.custom_manifest_content_type = "text/html; charset=utf-8"
        self.custom_manifest_body = (
            '<!DOCTYPE html><html><body><a href="stray.pcap">stray.pcap</a></body></html>'
        )
        with self.assertLogs("usb_pull", level="WARNING") as cm:
            res = usb_pull.sync()
        self.assertEqual(res, "manifest_error")
        self.assertTrue(any("Invalid manifest" in msg for msg in cm.output), cm.output)
        self.assertEqual(os.listdir(self.out_dir), ["existing.pcap"])

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "manifest_error")
        self.assertEqual(st["pulled"], 0)
        self.assertEqual(st["files"], 1)
        self.assertEqual(st["manifest_errors"], 1)
        self.assertIn("manifest.json", st["last_error"])

        # Even if Content-Type is application/json, HTML body is still rejected as manifest_error
        self.custom_manifest_content_type = "application/json"
        with self.assertLogs("usb_pull", level="WARNING"):
            res2 = usb_pull.sync()
        self.assertEqual(res2, "manifest_error")
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st2 = json.load(fh)
        self.assertEqual(st2["status"], "manifest_error")
        self.assertEqual(st2["manifest_errors"], 2)

    def test_manifest_schema_validation_rejects_invalid_payloads(self):
        good_hash = hashlib.sha256(_make_valid_pcap(128)).hexdigest()
        bad_payloads = [
            ("invalid_utf8", b"\xff\xfe\xfd"),
            ("invalid_json", b"{not json"),
            ("list_root", b"[]"),
            ("missing_version", json.dumps({"files": []}).encode("utf-8")),
            ("wrong_version", json.dumps({"version": 2, "files": []}).encode("utf-8")),
            ("bool_version", json.dumps({"version": True, "files": []}).encode("utf-8")),
            ("non_list_files", json.dumps({"version": 1, "files": {}}).encode("utf-8")),
            ("non_dict_entry", json.dumps({"version": 1, "files": ["a.pcap"]}).encode("utf-8")),
            (
                "duplicate_names",
                json.dumps(
                    {
                        "version": 1,
                        "files": [
                            {"name": "dup.pcap", "size": 128, "sha256": good_hash},
                            {"name": "dup.pcap", "size": 128, "sha256": good_hash},
                        ],
                    }
                ).encode("utf-8"),
            ),
            (
                "negative_size",
                json.dumps(
                    {
                        "version": 1,
                        "files": [{"name": "a.pcap", "size": -1, "sha256": good_hash}],
                    }
                ).encode("utf-8"),
            ),
            (
                "bool_size",
                json.dumps(
                    {
                        "version": 1,
                        "files": [{"name": "a.pcap", "size": True, "sha256": good_hash}],
                    }
                ).encode("utf-8"),
            ),
            (
                "non_hex_sha256",
                json.dumps(
                    {
                        "version": 1,
                        "files": [{"name": "a.pcap", "size": 128, "sha256": "z" * 64}],
                    }
                ).encode("utf-8"),
            ),
            (
                "short_sha256",
                json.dumps(
                    {
                        "version": 1,
                        "files": [{"name": "a.pcap", "size": 128, "sha256": "abcd"}],
                    }
                ).encode("utf-8"),
            ),
        ]

        for label, payload in bad_payloads:
            with self.subTest(case=label):
                self.custom_manifest_body = payload
                self.custom_manifest_content_type = "application/json"
                with self.assertLogs("usb_pull", level="WARNING"):
                    res = usb_pull.sync()
                self.assertEqual(res, "manifest_error", label)
                self.assertEqual(os.listdir(self.out_dir), [])

        # Oversized manifest is also rejected with manifest_error
        usb_pull.MAX_MANIFEST_BYTES = 128
        self.custom_manifest_body = json.dumps(
            {
                "version": 1,
                "files": [
                    {"name": f"cap_{i:02d}.pcap", "size": 128, "sha256": good_hash}
                    for i in range(5)
                ],
            }
        ).encode("utf-8")
        with self.assertLogs("usb_pull", level="WARNING"):
            self.assertEqual(usb_pull.sync(), "manifest_error")

    def test_manifest_error_refuses_to_launder_tampered_eviction_signature(self):
        forged_sig = "0" * 64
        with open(self.state_file, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "ts": "2026-01-01T00:00:00+0000",
                    "status": "ok",
                    "pulled": 0,
                    "files": 0,
                    "evicted": ["victim.dlf"],
                    "eviction_sig_version": usb_pull.EVICTION_SIG_VERSION,
                    "eviction_sig": forged_sig,
                },
                fh,
            )

        self.custom_manifest_content_type = "text/html"
        self.custom_manifest_body = b"<html>wrong endpoint</html>"
        with self.assertLogs("usb_pull", level="WARNING"):
            self.assertEqual(usb_pull.sync(), "manifest_error")

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "manifest_error")
        self.assertEqual(st["evicted"], ["victim.dlf"])
        self.assertEqual(st["eviction_sig"], forged_sig)
        self.assertTrue(st["eviction_sig_tampered"])
        self.assertEqual(st["eviction_sig_error"], "eviction_sig_mismatch")

    def test_sha256_mismatch_deletes_part_increments_counter_and_retries_cleanly(self):
        good_pcap = _make_valid_pcap(1024, b"A")
        corrupt_pcap = _make_valid_pcap(1024, b"B")
        self.assertEqual(len(good_pcap), len(corrupt_pcap))
        self.assertNotEqual(
            hashlib.sha256(good_pcap).hexdigest(),
            hashlib.sha256(corrupt_pcap).hexdigest(),
        )

        # Server serves corrupt_pcap while manifest declares good_pcap's SHA-256
        self.remote_files["flaky.pcap"] = corrupt_pcap
        self.manifest_overrides["flaky.pcap"] = {
            "sha256": hashlib.sha256(good_pcap).hexdigest()
        }

        with self.assertLogs("usb_pull", level="WARNING") as cm:
            got1 = usb_pull.sync()
        self.assertEqual(got1, 0)
        self.assertEqual(os.listdir(self.out_dir), [])
        self.assertTrue(any("SHA-256 mismatch" in msg for msg in cm.output), cm.output)

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st1 = json.load(fh)
        self.assertEqual(st1["status"], "degraded")
        self.assertEqual(st1["errors"], 1)
        self.assertEqual(st1["sha256_mismatches"], 1)
        self.assertEqual(st1["size_mismatches"], 0)
        self.assertIn("SHA-256 mismatch", st1["last_error"])

        # Next sync serves the uncorrupted file -> commits cleanly and preserves cumulative counter
        self.remote_files["flaky.pcap"] = good_pcap
        got2 = usb_pull.sync()
        self.assertEqual(got2, 1)
        self.assertEqual(os.listdir(self.out_dir), ["flaky.pcap"])
        with open(os.path.join(self.out_dir, "flaky.pcap"), "rb") as fh:
            self.assertEqual(fh.read(), good_pcap)
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st2 = json.load(fh)
        self.assertEqual(st2["status"], "ok")
        self.assertEqual(st2["errors"], 0)
        self.assertEqual(st2["sha256_mismatches"], 1)

    def test_size_mismatch_deletes_part_and_increments_counter(self):
        payload = _make_valid_pcap(512, b"S")
        # Case 1: Content-Length disagrees with manifest size
        self.remote_files["cl_mismatch.pcap"] = payload
        self.manifest_overrides["cl_mismatch.pcap"] = {"size": 1024}

        with self.assertLogs("usb_pull", level="WARNING") as cm1:
            self.assertEqual(usb_pull.sync(), 0)
        self.assertEqual(os.listdir(self.out_dir), [])
        self.assertTrue(any("Size mismatch" in msg for msg in cm1.output), cm1.output)

        # Case 2: Omitted Content-Length, server sends fewer bytes than manifest size
        self.remote_files.clear()
        self.manifest_overrides.clear()
        self.remote_files["short_stream.pcap"] = payload
        self.omit_content_length_files.add("short_stream.pcap")
        self.manifest_overrides["short_stream.pcap"] = {"size": 1024}

        with self.assertLogs("usb_pull", level="WARNING"):
            self.assertEqual(usb_pull.sync(), 0)
        self.assertEqual(os.listdir(self.out_dir), [])

        # Case 3: Omitted Content-Length, server streams more bytes than manifest size
        self.remote_files.clear()
        self.manifest_overrides.clear()
        self.omit_content_length_files.clear()
        self.remote_files["over_stream.pcap"] = payload
        self.omit_content_length_files.add("over_stream.pcap")
        self.manifest_overrides["over_stream.pcap"] = {"size": 256}

        with self.assertLogs("usb_pull", level="WARNING"):
            self.assertEqual(usb_pull.sync(), 0)
        self.assertEqual(os.listdir(self.out_dir), [])

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "degraded")
        self.assertEqual(st["size_mismatches"], 3)
        self.assertEqual(st["sha256_mismatches"], 0)

    def test_manifest_uppercase_sha256_accepted_and_declared_oversize_rejected(self):
        usb_pull.CAP = 1024
        small_dlf = _make_valid_dlf(256, b"U")
        huge_dlf = _make_valid_dlf(2048, b"H")
        self.remote_files["upper.dlf"] = small_dlf
        self.remote_files["too_big.dlf"] = huge_dlf
        self.manifest_overrides["upper.dlf"] = {
            "sha256": hashlib.sha256(small_dlf).hexdigest().upper()
        }

        with self.assertLogs("usb_pull", level="WARNING") as cm:
            got = usb_pull.sync()
        self.assertEqual(got, 1)
        self.assertEqual(os.listdir(self.out_dir), ["upper.dlf"])
        # too_big.dlf was rejected from declared manifest size before downloading
        self.assertEqual(self.download_counts.get("too_big.dlf", 0), 0)
        self.assertTrue(any("declared size" in msg for msg in cm.output), cm.output)


if __name__ == "__main__":
    unittest.main()
