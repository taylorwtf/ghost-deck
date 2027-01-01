"""Security and resource-bounding tests for deck/usb_pull.py."""

import errno
import hashlib
import hmac
import http.server
import io
import json
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import redirect_stderr
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import usb_pull


def _make_valid_pcap(total_size=64, magic=b"\xd4\xc3\xb2\xa1"):
    endian = "<" if magic in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1") else ">"
    hdr = magic + struct.pack(endian + "HHlIII", 2, 4, 0, 0, 65535, 1)
    assert len(hdr) == 24
    if total_size <= len(hdr):
        return hdr
    rem = total_size - len(hdr)
    assert rem >= 16, "PCAP with packet data requires total_size >= 40"
    payload_len = rem - 16
    pkt_hdr = struct.pack(endian + "IIII", 1, 0, payload_len, payload_len)
    return hdr + pkt_hdr + (b"\x00" * payload_len)


def _make_valid_pcapng(total_size=64):
    shb = struct.pack("<IIIHHqI", 0x0A0D0D0A, 28, 0x1A2B3C4D, 1, 0, -1, 28)
    assert len(shb) == 28
    if total_size <= len(shb):
        return shb
    rem = total_size - len(shb)
    assert rem >= 12 and rem % 4 == 0
    idb = (
        struct.pack("<II", 0x00000001, rem)
        + (b"\x00" * (rem - 12))
        + struct.pack("<I", rem)
    )
    return shb + idb


def _make_valid_dlf(total_size=64, log_code=0xB0C0):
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
        rec = struct.pack("<HHQ", rec_len, log_code, 0x1000000000 + seq) + (
            b"\xaa" * body_len
        )
        parts.append(rec)
        rem -= rec_len
        seq += 1
    return b"".join(parts)


def _compute_hmac(token, direction, path, nonce):
    msg = f"{direction}:{path}:{nonce}".encode("utf-8")
    return hmac.new(token.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _make_manifest_bytes(entries):
    files = []
    for item in entries:
        if isinstance(item, dict):
            files.append(item)
        else:
            name, data = item
            files.append(
                {
                    "name": name,
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            )
    return json.dumps({"version": 1, "files": files}).encode("utf-8")


class _ObservingResponse:
    """Wraps a urllib response to record read(amt) calls and total bytes read."""

    def __init__(self, inner, records):
        self._inner = inner
        self._records = records

    def read(self, amt=None):
        data = self._inner.read(amt)
        self._records.append((amt, len(data)))
        return data

    def close(self):
        return self._inner.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _MockCaptureServer:
    """Configurable local HTTP server for testing usb_pull.py auth and bounds."""

    def __init__(
        self,
        routes,
        auth_mode="hmac",
        token=None,
        omit_content_length=False,
        file_auth_mode=None,
    ):
        self.routes = dict(routes)
        self.auth_mode = auth_mode
        self.file_auth_mode = file_auth_mode
        self.token = token
        self.omit_content_length = omit_content_length
        self.requests_seen = []

        server_ref = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def do_GET(self):
                req_headers = {k.lower(): v for k, v in self.headers.items()}
                server_ref.requests_seen.append((self.path, req_headers))

                if self.path not in server_ref.routes:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                payload = server_ref.routes[self.path]
                mode = (
                    server_ref.file_auth_mode
                    if (
                        server_ref.file_auth_mode is not None
                        and self.path != "/manifest.json"
                    )
                    else server_ref.auth_mode
                )

                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                nonce = self.headers.get(usb_pull.HEADER_NONCE, "")
                client_auth = self.headers.get(usb_pull.HEADER_AUTH, "")

                if mode == "hmac" and server_ref.token:
                    resp_mac = _compute_hmac(
                        server_ref.token, "RESP", self.path, nonce
                    )
                    self.send_header(usb_pull.HEADER_AUTH, resp_mac)
                elif mode == "token" and server_ref.token:
                    self.send_header(usb_pull.HEADER_TOKEN, server_ref.token)
                elif mode == "bad_hmac":
                    self.send_header(usb_pull.HEADER_AUTH, "0" * 64)
                elif mode == "reflect":
                    self.send_header(usb_pull.HEADER_AUTH, client_auth)
                elif mode == "none":
                    pass

                if server_ref.omit_content_length:
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        chunk_sz = 1024
                        for off in range(0, len(payload), chunk_sz):
                            self.wfile.write(payload[off : off + chunk_sz])
                            self.wfile.flush()
                    except OSError:
                        pass
                    self.close_connection = True
                else:
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        self.wfile.write(payload)
                        self.wfile.flush()
                    except OSError:
                        pass
                    self.close_connection = True

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2)


class TestUsbPullSecurity(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="usb_pull_sec_")
        os.chmod(self.tmpdir, 0o700)
        self.out_dir = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(self.out_dir, exist_ok=True)
        self.state_file = os.path.join(self.tmpdir, "usb_pull_state.json")
        self.token_dir = os.path.join(self.tmpdir, "edge_core")
        os.makedirs(self.token_dir, exist_ok=True)
        os.chmod(self.token_dir, 0o700)
        self.token_file = os.path.join(self.token_dir, "usb_pull_token")
        self.token = "test-usb-pull-secret-token-0123456789abcdef"

        self._orig = {
            "BASE": usb_pull.BASE,
            "OUT": usb_pull.OUT,
            "STATE_FILE": usb_pull.STATE_FILE,
            "TOKEN_FILE": usb_pull.TOKEN_FILE,
            "CAP": usb_pull.CAP,
            "MAX_MANIFEST_BYTES": usb_pull.MAX_MANIFEST_BYTES,
            "MAX_LISTING_BYTES": usb_pull.MAX_LISTING_BYTES,
            "MAX_FILE_BYTES": usb_pull.MAX_FILE_BYTES,
            "CHUNK_SIZE": usb_pull.CHUNK_SIZE,
            "MAX_FILES_PER_SYNC": usb_pull.MAX_FILES_PER_SYNC,
            "_last_sync_status": usb_pull._last_sync_status,
        }
        self._orig_env_tok = os.environ.pop("USB_PULL_TOKEN", None)

        usb_pull.OUT = self.out_dir
        usb_pull.STATE_FILE = self.state_file
        usb_pull.TOKEN_FILE = self.token_file
        usb_pull._last_sync_status = None

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(usb_pull, k, v)
        if self._orig_env_tok is not None:
            os.environ["USB_PULL_TOKEN"] = self._orig_env_tok
        else:
            os.environ.pop("USB_PULL_TOKEN", None)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_token(self, value=None, mode=0o600):
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write((self.token if value is None else value) + "\n")
        os.chmod(self.token_file, mode)

    # ------------------------------------------------------------------
    # 1. Token loading & fail-closed behavior
    # ------------------------------------------------------------------
    def test_missing_token_fails_closed_without_network(self):
        srv = _MockCaptureServer(
            {
                "/manifest.json": _make_manifest_bytes(
                    [("inert_test.pcap", _make_valid_pcap(64))]
                )
            },
            auth_mode="none",
        )
        try:
            usb_pull.BASE = srv.base_url
            self.assertIsNone(usb_pull.load_token())
            self.assertIsNone(usb_pull.listing())
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                self.assertEqual(usb_pull.sync(), "auth_unconfigured")
                self.assertEqual(usb_pull.sync(), "auth_unconfigured")
            self.assertEqual(srv.requests_seen, [])
            self.assertEqual(os.listdir(self.out_dir), [])
            with open(self.state_file, "r", encoding="utf-8") as fh:
                state = json.load(fh)
            self.assertEqual(state["status"], "auth_unconfigured")
            self.assertEqual(state["pulled"], 0)
            self.assertIn("ts", state)
            warn_lines = [ln for ln in err_buf.getvalue().splitlines() if ln.strip()]
            self.assertEqual(len(warn_lines), 1)
            self.assertIn("auth_unconfigured", warn_lines[0])
        finally:
            srv.close()

    def test_token_file_rejects_symlink_and_permissive_modes(self):
        real_tok = os.path.join(self.token_dir, "real_token")
        with open(real_tok, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(real_tok, 0o600)
        os.symlink(real_tok, self.token_file)
        self.assertIsNone(usb_pull.load_token())
        os.unlink(self.token_file)

        for bad_mode in (0o640, 0o644, 0o660, 0o666):
            self._write_token(mode=bad_mode)
            self.assertIsNone(
                usb_pull.load_token(),
                f"Token file with mode {oct(bad_mode)} must be rejected",
            )

        self._write_token(mode=0o600)
        self.assertEqual(usb_pull.load_token(), self.token)

    def test_token_file_rejects_non_root_owner_when_required(self):
        self._write_token(mode=0o600)
        real_lstat = os.lstat
        real_fstat = os.fstat

        def _fake_stat_result(st, uid):
            return os.stat_result(
                (
                    st.st_mode,
                    st.st_ino,
                    st.st_dev,
                    st.st_nlink,
                    uid,
                    st.st_gid,
                    st.st_size,
                    st.st_atime,
                    st.st_mtime,
                    st.st_ctime,
                )
            )

        with mock.patch(
            "usb_pull.os.lstat",
            side_effect=lambda p: _fake_stat_result(real_lstat(p), 0),
        ), mock.patch(
            "usb_pull.os.fstat",
            side_effect=lambda fd: _fake_stat_result(real_fstat(fd), 1000),
        ):
            self.assertIsNone(usb_pull.load_token(require_root_owner=True))

    def test_token_loaded_from_env_var(self):
        os.environ["USB_PULL_TOKEN"] = self.token
        self.assertEqual(usb_pull.load_token(), self.token)

    # ------------------------------------------------------------------
    # 2. Mutual auth & spoofing / reflection defense
    # ------------------------------------------------------------------
    def test_unauthenticated_and_forged_servers_rejected(self):
        self._write_token()
        pcap_bytes = _make_valid_pcap(64)
        for mode in ("none", "bad_hmac", "reflect"):
            srv = _MockCaptureServer(
                {
                    "/manifest.json": _make_manifest_bytes(
                        [("inert_test.pcap", pcap_bytes)]
                    ),
                    "/inert_test.pcap": pcap_bytes,
                },
                auth_mode=mode,
                token=self.token,
            )
            try:
                usb_pull.BASE = srv.base_url
                self.assertEqual(usb_pull.sync(), "channel_down", f"mode={mode}")
                self.assertFalse(
                    os.path.exists(os.path.join(self.out_dir, "inert_test.pcap")),
                    f"inert_test.pcap must not be written for auth_mode={mode}",
                )
                # Raw token must NEVER be sent in request headers
                for _path, hdrs in srv.requests_seen:
                    for val in hdrs.values():
                        self.assertNotIn(self.token, val)
            finally:
                srv.close()

    def test_authenticated_hmac_and_token_servers_succeed(self):
        self._write_token()
        pcap_bytes = _make_valid_pcap(128)
        pcapng_bytes = _make_valid_pcapng(128)
        dlf_bytes = _make_valid_dlf(128)

        srv = _MockCaptureServer(
            {
                "/manifest.json": _make_manifest_bytes(
                    [
                        ("a.pcap", pcap_bytes),
                        ("b.pcap", pcapng_bytes),
                        ("c.dlf", dlf_bytes),
                    ]
                ),
                "/a.pcap": pcap_bytes,
                "/b.pcap": pcapng_bytes,
                "/c.dlf": dlf_bytes,
            },
            auth_mode="hmac",
            token=self.token,
        )
        try:
            usb_pull.BASE = srv.base_url
            got = usb_pull.sync()
            self.assertEqual(got, 3)
            self.assertEqual(
                sorted(os.listdir(self.out_dir)), ["a.pcap", "b.pcap", "c.dlf"]
            )
            with open(self.state_file, "r", encoding="utf-8") as fh:
                state = json.load(fh)
            self.assertEqual(state["pulled"], 3)
            self.assertEqual(state["files"], 3)
        finally:
            srv.close()

        # Also verify direct server token header mode works
        srv_tok = _MockCaptureServer(
            {
                "/manifest.json": _make_manifest_bytes([("d.pcap", pcap_bytes)]),
                "/d.pcap": pcap_bytes,
            },
            auth_mode="token",
            token=self.token,
        )
        try:
            usb_pull.BASE = srv_tok.base_url
            self.assertEqual(usb_pull.sync(), 1)
            self.assertTrue(os.path.exists(os.path.join(self.out_dir, "d.pcap")))
        finally:
            srv_tok.close()

    def test_unauthenticated_file_download_after_auth_listing_rejected(self):
        self._write_token()
        spoofed_pcap = _make_valid_pcap(64)
        srv = _MockCaptureServer(
            {
                "/manifest.json": _make_manifest_bytes([("spoofed.pcap", spoofed_pcap)]),
                "/spoofed.pcap": spoofed_pcap,
            },
            auth_mode="hmac",
            file_auth_mode="none",
            token=self.token,
        )
        try:
            usb_pull.BASE = srv.base_url
            self.assertEqual(usb_pull.sync(), 0)
            self.assertEqual(os.listdir(self.out_dir), [])
        finally:
            srv.close()

    # ------------------------------------------------------------------
    # 3. Local proof verification pattern (ObservingResponse)
    # ------------------------------------------------------------------
    def test_observing_response_no_unbounded_reads_and_cap_enforcement(self):
        self._write_token()
        usb_pull.CAP = 1024
        usb_pull.CHUNK_SIZE = 256

        inert_pcap = _make_valid_pcap(128)
        oversized_dlf = _make_valid_dlf(4096)
        # Declare a forged smaller size for oversized_inert.dlf to verify
        # mid-stream bounding even when a manifest under-reports size.
        manifest_bytes = _make_manifest_bytes(
            [
                ("inert_test.pcap", inert_pcap),
                {
                    "name": "oversized_inert.dlf",
                    "size": 512,
                    "sha256": hashlib.sha256(oversized_dlf).hexdigest(),
                },
            ]
        )

        # Phase A: unauthenticated local server must be rejected
        unauth_srv = _MockCaptureServer(
            {
                "/manifest.json": manifest_bytes,
                "/inert_test.pcap": inert_pcap,
                "/oversized_inert.dlf": oversized_dlf,
            },
            auth_mode="none",
        )
        unauth_reads = []
        real_urlopen = urllib.request.urlopen
        try:
            usb_pull.BASE = unauth_srv.base_url
            with mock.patch(
                "usb_pull.urllib.request.urlopen",
                side_effect=lambda req, timeout=None: _ObservingResponse(
                    real_urlopen(req, timeout=timeout), unauth_reads
                ),
            ):
                res = usb_pull.sync()
            self.assertEqual(res, "channel_down")
            self.assertFalse(
                os.path.exists(os.path.join(self.out_dir, "inert_test.pcap"))
            )
            self.assertEqual(unauth_reads, [])
        finally:
            unauth_srv.close()

        # Phase B: authenticated server with chunked (missing Content-Length) 4096B DLF
        auth_srv = _MockCaptureServer(
            {
                "/manifest.json": manifest_bytes,
                "/inert_test.pcap": inert_pcap,
                "/oversized_inert.dlf": oversized_dlf,
            },
            auth_mode="hmac",
            token=self.token,
            omit_content_length=True,
        )
        auth_reads = []
        try:
            usb_pull.BASE = auth_srv.base_url
            with mock.patch(
                "usb_pull.urllib.request.urlopen",
                side_effect=lambda req, timeout=None: _ObservingResponse(
                    real_urlopen(req, timeout=timeout), auth_reads
                ),
            ):
                got = usb_pull.sync()
            self.assertEqual(got, 1)
            self.assertTrue(
                os.path.exists(os.path.join(self.out_dir, "inert_test.pcap"))
            )
            self.assertFalse(
                os.path.exists(os.path.join(self.out_dir, "oversized_inert.dlf"))
            )
            self.assertFalse(
                os.path.exists(os.path.join(self.out_dir, "oversized_inert.dlf.part"))
            )
            # No urlopen().read() call may use amt=None
            self.assertTrue(len(auth_reads) > 0)
            for amt, _nbytes in auth_reads:
                self.assertIsNotNone(amt, "Found unbounded read(amt=None)")
                self.assertGreater(amt, 0)
            # Total bytes read across manifest + 128B pcap + aborted DLF must be well under 4096
            total_read = sum(n for _amt, n in auth_reads)
            self.assertLess(total_read, 4096)
        finally:
            auth_srv.close()

    # ------------------------------------------------------------------
    # 4. Oversized listing, oversized file, and filename safety
    # ------------------------------------------------------------------
    def test_oversized_listing_rejected_with_and_without_content_length(self):
        self._write_token()
        usb_pull.MAX_LISTING_BYTES = 512
        usb_pull.CHUNK_SIZE = 128
        pcap_hash = hashlib.sha256(_make_valid_pcap(64)).hexdigest()
        big_manifest = _make_manifest_bytes(
            [
                {"name": f"ok_{i:02d}.pcap", "size": 64, "sha256": pcap_hash}
                for i in range(20)
            ]
        )
        self.assertGreater(len(big_manifest), 512)

        for omit_cl in (False, True):
            srv = _MockCaptureServer(
                {"/manifest.json": big_manifest},
                auth_mode="hmac",
                token=self.token,
                omit_content_length=omit_cl,
            )
            try:
                usb_pull.BASE = srv.base_url
                self.assertIsNone(usb_pull.listing())
                self.assertEqual(usb_pull.sync(), "manifest_error")
            finally:
                srv.close()

    def test_oversized_file_exceeding_max_file_bytes_aborted_and_unlinked(self):
        self._write_token()
        usb_pull.MAX_FILE_BYTES = 512
        usb_pull.CAP = 100 * 1024
        usb_pull.CHUNK_SIZE = 128
        big_pcap = _make_valid_pcap(2048)

        for omit_cl in (False, True):
            srv = _MockCaptureServer(
                {
                    "/manifest.json": _make_manifest_bytes(
                        [
                            {
                                "name": "huge.pcap",
                                "size": 256 if omit_cl else len(big_pcap),
                                "sha256": hashlib.sha256(big_pcap).hexdigest(),
                            }
                        ]
                    ),
                    "/huge.pcap": big_pcap,
                },
                auth_mode="hmac",
                token=self.token,
                omit_content_length=omit_cl,
            )
            try:
                usb_pull.BASE = srv.base_url
                self.assertEqual(usb_pull.sync(), 0)
                self.assertEqual(os.listdir(self.out_dir), [])
            finally:
                srv.close()

    def test_max_files_per_sync_and_path_traversal_filtering(self):
        self._write_token()
        usb_pull.MAX_FILES_PER_SYNC = 2
        pcap = _make_valid_pcap(64)
        bad_manifest = _make_manifest_bytes(
            [
                ("../escape.pcap", pcap),
                (".hidden.pcap", pcap),
                ("evil.sh", pcap),
                ("f1.pcap", pcap),
            ]
        )
        bad_srv = _MockCaptureServer(
            {"/manifest.json": bad_manifest, "/f1.pcap": pcap},
            auth_mode="hmac",
            token=self.token,
        )
        try:
            usb_pull.BASE = bad_srv.base_url
            self.assertEqual(usb_pull.sync(), "manifest_error")
            self.assertEqual(os.listdir(self.out_dir), [])
        finally:
            bad_srv.close()

        good_manifest = _make_manifest_bytes(
            [("f1.pcap", pcap), ("f2.pcap", pcap), ("f3.pcap", pcap)]
        )
        srv = _MockCaptureServer(
            {
                "/manifest.json": good_manifest,
                "/f1.pcap": pcap,
                "/f2.pcap": pcap,
                "/f3.pcap": pcap,
            },
            auth_mode="hmac",
            token=self.token,
        )
        try:
            usb_pull.BASE = srv.base_url
            got1 = usb_pull.sync()
            self.assertEqual(got1, 2)
            self.assertEqual(sorted(os.listdir(self.out_dir)), ["f1.pcap", "f2.pcap"])

            got2 = usb_pull.sync()
            self.assertEqual(got2, 1)
            self.assertEqual(
                sorted(os.listdir(self.out_dir)), ["f1.pcap", "f2.pcap", "f3.pcap"]
            )

            got3 = usb_pull.sync()
            self.assertEqual(got3, 0)
        finally:
            srv.close()

    def test_max_files_per_sync_zero_downloads_nothing(self):
        self._write_token()
        usb_pull.MAX_FILES_PER_SYNC = 0
        pcap = _make_valid_pcap(64)
        srv = _MockCaptureServer(
            {
                "/manifest.json": _make_manifest_bytes([("f1.pcap", pcap)]),
                "/f1.pcap": pcap,
            },
            auth_mode="hmac",
            token=self.token,
        )
        try:
            usb_pull.BASE = srv.base_url
            self.assertEqual(usb_pull.sync(), 0)
            self.assertEqual(os.listdir(self.out_dir), [])
            requested_paths = [path for path, _hdrs in srv.requests_seen]
            self.assertEqual(requested_paths, ["/manifest.json"])
        finally:
            srv.close()

    def test_failed_downloads_count_toward_max_files_per_sync(self):
        self._write_token()
        usb_pull.MAX_FILES_PER_SYNC = 2
        bad1 = b"not-a-valid-pcap"
        bad2 = b"still-not-valid"
        good3 = _make_valid_pcap(64)
        srv = _MockCaptureServer(
            {
                "/manifest.json": _make_manifest_bytes(
                    [("bad1.pcap", bad1), ("bad2.pcap", bad2), ("good3.pcap", good3)]
                ),
                "/bad1.pcap": bad1,
                "/bad2.pcap": bad2,
                "/good3.pcap": good3,
            },
            auth_mode="hmac",
            token=self.token,
        )
        try:
            usb_pull.BASE = srv.base_url
            got = usb_pull.sync()
            self.assertEqual(got, 0)
            self.assertEqual(os.listdir(self.out_dir), [])
            requested_paths = [path for path, _hdrs in srv.requests_seen]
            self.assertEqual(
                requested_paths, ["/manifest.json", "/bad1.pcap", "/bad2.pcap"]
            )
        finally:
            srv.close()

    # ------------------------------------------------------------------
    # 5. Capture header validation
    # ------------------------------------------------------------------
    def test_invalid_capture_headers_rejected_and_part_unlinked(self):
        self._write_token()
        forged_pcap = b"<html>not a real pcap capture file!</html>"
        short_pcap = b"\xd4\xc3\xb2\xa1" + b"\x00" * 10
        bad_dlf_zero_code = struct.pack("<HHQ", 16, 0, 1) + b"\x00\x00\x00\x00"
        bad_dlf_truncated = struct.pack("<HHQ", 100, 0xB0C0, 1) + b"\x00\x00\x00\x00"
        srv = _MockCaptureServer(
            {
                "/manifest.json": _make_manifest_bytes(
                    [
                        ("forged.pcap", forged_pcap),
                        ("short.pcap", short_pcap),
                        ("zero.dlf", bad_dlf_zero_code),
                        ("trunc.dlf", bad_dlf_truncated),
                    ]
                ),
                "/forged.pcap": forged_pcap,
                "/short.pcap": short_pcap,
                "/zero.dlf": bad_dlf_zero_code,
                "/trunc.dlf": bad_dlf_truncated,
            },
            auth_mode="hmac",
            token=self.token,
        )
        try:
            usb_pull.BASE = srv.base_url
            self.assertEqual(usb_pull.sync(), 0)
            self.assertEqual(os.listdir(self.out_dir), [])
        finally:
            srv.close()

    # ------------------------------------------------------------------
    # 6. Ring-buffer cap accounting & pre-commit eviction
    # ------------------------------------------------------------------
    def test_cap_eviction_does_not_count_unlinked_file_sizes(self):
        # Newest -> oldest: f4 (300B), f3 (300B), f2 (800B), f1 (200B), CAP = 1000B.
        # f4 (300) + f3 (300) = 600 kept.
        # f2 (800): 600 + 800 > 1000 -> unlinked (must NOT inflate kept total!).
        # f1 (200): 600 + 200 = 800 <= 1000 -> MUST BE KEPT!
        specs = [
            ("f1.pcap", 200, 1000.0),
            ("f2.pcap", 800, 2000.0),
            ("f3.pcap", 300, 3000.0),
            ("f4.pcap", 300, 4000.0),
        ]
        for name, size, mtime in specs:
            p = os.path.join(self.out_dir, name)
            with open(p, "wb") as fh:
                fh.write(_make_valid_pcap(size))
            os.utime(p, (mtime, mtime))

        kept, ok = usb_pull.enforce_cap(self.out_dir, cap=1000, reserve=0)
        self.assertTrue(ok)
        self.assertEqual(kept, 800)
        self.assertEqual(
            sorted(os.listdir(self.out_dir)), ["f1.pcap", "f3.pcap", "f4.pcap"]
        )

    def test_cap_enforced_before_committing_new_download(self):
        self._write_token()
        usb_pull.CAP = 500

        # Seed existing 400-byte older capture
        old_path = os.path.join(self.out_dir, "old.pcap")
        with open(old_path, "wb") as fh:
            fh.write(_make_valid_pcap(400))
        os.utime(old_path, (1000.0, 1000.0))

        new_pcap = _make_valid_pcap(300)
        srv = _MockCaptureServer(
            {
                "/manifest.json": _make_manifest_bytes([("new.pcap", new_pcap)]),
                "/new.pcap": new_pcap,
            },
            auth_mode="hmac",
            token=self.token,
        )
        try:
            usb_pull.BASE = srv.base_url
            got = usb_pull.sync()
            self.assertEqual(got, 1)
            self.assertEqual(os.listdir(self.out_dir), ["new.pcap"])
            total_bytes = sum(
                os.path.getsize(os.path.join(self.out_dir, x))
                for x in os.listdir(self.out_dir)
            )
            self.assertLessEqual(total_bytes, usb_pull.CAP)
        finally:
            srv.close()

    def test_enforce_cap_sweeps_dead_pid_orphan_parts_without_evicted_out(self):
        orphan_name = "interrupted.pcap.99999.part"
        orphan_path = os.path.join(self.out_dir, orphan_name)
        with open(orphan_path, "wb") as fh:
            fh.write(b"\x00" * (200 * 1024))

        kept_path = os.path.join(self.out_dir, "kept.pcap")
        with open(kept_path, "wb") as fh:
            fh.write(_make_valid_pcap(64 * 1024))

        real_kill = os.kill

        def fake_kill(pid, sig):
            if pid == 99999:
                raise ProcessLookupError(pid)
            return real_kill(pid, sig)

        evicted = []
        with mock.patch("usb_pull.os.kill", side_effect=fake_kill), self.assertLogs(
            "usb_pull", level="WARNING"
        ) as cm:
            kept, ok = usb_pull.enforce_cap(
                self.out_dir, cap=102400, reserve=0, evicted_out=evicted
            )

        self.assertTrue(ok)
        self.assertEqual(kept, 64 * 1024)
        self.assertEqual(evicted, [])
        self.assertFalse(os.path.exists(orphan_path))
        self.assertEqual(os.listdir(self.out_dir), ["kept.pcap"])
        self.assertTrue(
            any(orphan_name in msg and str(200 * 1024) in msg for msg in cm.output),
            cm.output,
        )

    def test_enforce_cap_preserves_live_pid_part_and_counts_in_cap(self):
        live_same_pid = f"active_self.pcap.{os.getpid()}.part"
        live_other_pid = "active_other.pcap.42424.part"
        for name, size in (
            (live_same_pid, 250),
            (live_other_pid, 150),
        ):
            with open(os.path.join(self.out_dir, name), "wb") as fh:
                fh.write(b"P" * size)

        old_path = os.path.join(self.out_dir, "old.pcap")
        with open(old_path, "wb") as fh:
            fh.write(_make_valid_pcap(400))
        os.utime(old_path, (1000.0, 1000.0))

        new_path = os.path.join(self.out_dir, "new.pcap")
        with open(new_path, "wb") as fh:
            fh.write(_make_valid_pcap(300))
        os.utime(new_path, (2000.0, 2000.0))

        real_kill = os.kill

        def fake_kill(pid, sig):
            if pid == 42424:
                raise PermissionError("Operation not permitted")
            return real_kill(pid, sig)

        evicted = []
        with mock.patch("usb_pull.os.kill", side_effect=fake_kill):
            kept, ok = usb_pull.enforce_cap(
                self.out_dir, cap=1000, reserve=0, evicted_out=evicted
            )

        # Live .part bytes (250 + 150 = 400) + new.pcap (300) = 700 <= 1000;
        # old.pcap (400) would push total to 1100 > 1000 so it must be evicted.
        self.assertTrue(ok)
        self.assertEqual(kept, 700)
        self.assertEqual(evicted, ["old.pcap"])
        self.assertEqual(
            sorted(os.listdir(self.out_dir)),
            sorted([live_same_pid, live_other_pid, "new.pcap"]),
        )

        # When live .part overhead + reserve exceeds cap, enforce_cap reports fits=False
        # and preserves existing captures without recording false evictions.
        with mock.patch("usb_pull.os.kill", side_effect=fake_kill):
            kept2, ok2 = usb_pull.enforce_cap(
                self.out_dir, cap=1000, reserve=700, evicted_out=evicted
            )
        self.assertFalse(ok2)
        self.assertEqual(kept2, 700)
        self.assertTrue(os.path.exists(new_path))
        self.assertNotIn("new.pcap", evicted)
        self.assertNotIn(live_same_pid, evicted)
        self.assertNotIn(live_other_pid, evicted)

    def test_enforce_cap_unlink_oserror_returns_false_without_false_eviction(self):
        old_path = os.path.join(self.out_dir, "locked_old.pcap")
        with open(old_path, "wb") as fh:
            fh.write(_make_valid_pcap(600))
        os.utime(old_path, (1000.0, 1000.0))

        evicted = []
        with mock.patch("usb_pull.os.unlink", side_effect=PermissionError("busy")):
            kept, ok = usb_pull.enforce_cap(
                self.out_dir, cap=1000, reserve=500, evicted_out=evicted
            )

        self.assertFalse(ok)
        self.assertEqual(kept, 600)
        self.assertEqual(evicted, [])
        self.assertTrue(os.path.exists(old_path))

    def test_acquire_lock_security_and_contention(self):
        self.assertEqual(usb_pull.LOCK, "/root/deck/usb_pull.lock")

        lock_path = os.path.join(self.tmpdir, "usb_pull.lock")
        lf = usb_pull.acquire_lock(lock_path)
        self.assertIsNotNone(lf)
        try:
            mode = stat.S_IMODE(os.lstat(lock_path).st_mode)
            self.assertEqual(mode, 0o600)
            with open(lock_path, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), str(os.getpid()))

            # Non-blocking contention returns None and preserves holder PID
            self.assertIsNone(usb_pull.acquire_lock(lock_path))
            with open(lock_path, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), str(os.getpid()))
        finally:
            lf.close()

        # Symlink lockfile must fail closed with ELOOP without clobbering target
        canary = os.path.join(self.tmpdir, "lock_canary.txt")
        sentinel = "CANARY-DO-NOT-CLOBBER\n"
        with open(canary, "w", encoding="utf-8") as fh:
            fh.write(sentinel)
        sym_lock = os.path.join(self.tmpdir, "sym.lock")
        os.symlink(canary, sym_lock)
        with self.assertRaises(OSError) as ctx:
            usb_pull.acquire_lock(sym_lock)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        with open(canary, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), sentinel)

        # Dangling symlink must fail closed with ELOOP without creating target
        dangling_target = os.path.join(self.tmpdir, "dangling_target.txt")
        dangling_lock = os.path.join(self.tmpdir, "dangling.lock")
        os.symlink(dangling_target, dangling_lock)
        with self.assertRaises(OSError) as ctx:
            usb_pull.acquire_lock(dangling_lock)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertFalse(os.path.exists(dangling_target))

        # Missing parent directory raises ENOENT
        missing_lock = os.path.join(self.tmpdir, "no_such_dir", "usb_pull.lock")
        with self.assertRaises(OSError) as ctx:
            usb_pull.acquire_lock(missing_lock)
        self.assertEqual(ctx.exception.errno, errno.ENOENT)

        # main() exits non-zero on symlink lockfile and leaves canary untouched
        env = os.environ.copy()
        env["USB_PULL_LOCK_FILE"] = sym_lock
        res = subprocess.run(
            [sys.executable, os.path.join(DECK_DIR, "usb_pull.py")],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("failed to open lockfile", res.stderr)
        with open(canary, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), sentinel)

    def test_sweep_orphan_parts_removes_stale_part_even_if_pid_alive(self):
        stale_self = f"reused_self.pcap.{os.getpid()}.part"
        stale_perm = "reused_other.pcap.42424.part"
        stale_mtime = time.time() - (usb_pull.PART_STALE_SECONDS + 120)

        for name in (stale_self, stale_perm):
            p = os.path.join(self.out_dir, name)
            with open(p, "wb") as fh:
                fh.write(b"S" * 512)
            os.utime(p, (stale_mtime, stale_mtime))

        real_kill = os.kill

        def fake_kill(pid, sig):
            if pid == 42424:
                raise PermissionError("Operation not permitted")
            return real_kill(pid, sig)

        with mock.patch("usb_pull.os.kill", side_effect=fake_kill), self.assertLogs(
            "usb_pull", level="WARNING"
        ) as cm:
            removed_count, removed_bytes = usb_pull.sweep_orphan_parts(self.out_dir)

        self.assertEqual(removed_count, 2)
        self.assertEqual(removed_bytes, 1024)
        self.assertEqual(os.listdir(self.out_dir), [])
        self.assertTrue(any(stale_self in msg for msg in cm.output), cm.output)
        self.assertTrue(any(stale_perm in msg for msg in cm.output), cm.output)

    def test_sweep_and_enforce_cap_ignore_symlink_and_dir_part_entries(self):
        outside_file = os.path.join(self.tmpdir, "outside_target.bin")
        with open(outside_file, "wb") as fh:
            fh.write(b"Z" * 2048)

        symlink_part = os.path.join(self.out_dir, "escape.pcap.99999.part")
        os.symlink(outside_file, symlink_part)

        dir_part = os.path.join(self.out_dir, "subdir.pcap.99999.part")
        os.makedirs(dir_part, exist_ok=True)

        real_kill = os.kill

        def fake_kill(pid, sig):
            if pid == 99999:
                raise ProcessLookupError(pid)
            return real_kill(pid, sig)

        with mock.patch("usb_pull.os.kill", side_effect=fake_kill):
            removed_count, removed_bytes = usb_pull.sweep_orphan_parts(self.out_dir)
            kept, ok = usb_pull.enforce_cap(self.out_dir, cap=100, reserve=0)

        self.assertEqual(removed_count, 0)
        self.assertEqual(removed_bytes, 0)
        self.assertTrue(ok)
        self.assertEqual(kept, 0)
        self.assertTrue(os.path.exists(outside_file))
        self.assertTrue(os.path.islink(symlink_part))
        self.assertTrue(os.path.isdir(dir_part))


if __name__ == "__main__":
    unittest.main()
