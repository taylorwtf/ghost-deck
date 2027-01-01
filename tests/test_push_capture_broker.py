#!/usr/bin/env python3
"""Unit and integration tests for the authenticated push capture broker (POST /api/ring/upload)."""

import hashlib
import http.client
import json
import os
import secrets
import shutil
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import capture_push  # noqa: E402
import deck_server  # noqa: E402
import lte_decode  # noqa: E402
from deck.lab.vault_sentinel.vault_ledger import hash_confined_ring_file  # noqa: E402


def _make_valid_dlf(payload=b"DIAG-PAYLOAD", log_code=0xB0C0, qc_time=0x1000000000):
    ln = 12 + len(payload)
    return struct.pack("<HHQ", ln, log_code, qc_time) + payload


def _make_valid_pcap(pkt_data=b"\x01\x02\x03\x04"):
    # Little-endian microsecond PCAP global header (24 bytes) + 1 packet
    global_hdr = struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1)
    pkt_hdr = struct.pack("<IIII", 1700000000, 0, len(pkt_data), len(pkt_data))
    return global_hdr + pkt_hdr + pkt_data


def _find_part_files(root_dir):
    found = []
    for base, _dirs, files in os.walk(root_dir):
        for name in files:
            if name.endswith(".part"):
                found.append(os.path.join(base, name))
    return found


class TestPushCaptureBroker(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_push_broker_")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring_dir = os.path.join(self.tmpdir, "usb_ring")
        self.sent_dir = os.path.join(self.tmpdir, "sent")
        self.auth_dir = os.path.join(self.tmpdir, "capture-upload-auth")
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring_dir, exist_ok=True)
        os.makedirs(self.sent_dir, exist_ok=True)
        os.makedirs(self.auth_dir, mode=0o700, exist_ok=True)

        self.i9_secret = "i9-capture-secret-0123456789abcdef"
        self.scout_secret = "scout-capture-secret-fedcba9876543210"
        self.tokens_file = os.path.join(self.auth_dir, "node_tokens.json")
        with open(self.tokens_file, "w", encoding="utf-8") as fh:
            json.dump({"i9": self.i9_secret, "scout": self.scout_secret}, fh)
        os.chmod(self.tokens_file, 0o600)

        self.ingest_state_file = os.path.join(self.sent_dir, "capture_ingest_state.json")
        self.rfdb_path = os.path.join(self.tmpdir, "rf.db")
        self.admin_token = "deck-admin-token-0123456789abcdef"

        self._saved = {
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "SENT": deck_server.SENT,
            "RFDB": deck_server.RFDB,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "CAPTURE_UPLOAD_TOKENS_FILE": deck_server.CAPTURE_UPLOAD_TOKENS_FILE,
            "CAPTURE_INGEST_STATE_FILE": deck_server.CAPTURE_INGEST_STATE_FILE,
            "CAPTURE_UPLOAD_MAX_BYTES": deck_server.CAPTURE_UPLOAD_MAX_BYTES,
            "CAPTURE_UPLOAD_NODE_CAP": deck_server.CAPTURE_UPLOAD_NODE_CAP,
            "CAPTURE_UPLOAD_CHUNK_SIZE": deck_server.CAPTURE_UPLOAD_CHUNK_SIZE,
            "_CAPTURE_UPLOAD_SEM": deck_server._CAPTURE_UPLOAD_SEM,
        }
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring_dir
        deck_server.SENT = self.sent_dir
        deck_server.RFDB = self.rfdb_path
        deck_server.AUTH_TOKEN = self.admin_token
        deck_server.CAPTURE_UPLOAD_TOKENS_FILE = self.tokens_file
        deck_server.CAPTURE_INGEST_STATE_FILE = self.ingest_state_file
        deck_server._CAPTURE_UPLOAD_SEM = threading.BoundedSemaphore(2)
        deck_server.invalidate_s2_cache()

        self._env_patch = mock.patch.dict(os.environ, {"DECK_CAPTURE_TOKENS": ""}, clear=False)
        self._env_patch.start()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self._env_patch.stop()
        for k, v in self._saved.items():
            setattr(deck_server, k, v)
        deck_server.invalidate_s2_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _upload_raw(self, body, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            hdrs = dict(headers or {})
            if body is not None and "Content-Length" not in hdrs and "Transfer-Encoding" not in hdrs:
                hdrs["Content-Length"] = str(len(body))
            conn.request("POST", "/api/ring/upload", body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8")) if raw else {}
        finally:
            conn.close()

    def _signed_headers(self, node_id, filename, secret, nonce=None):
        n = nonce or secrets.token_hex(16)
        sig = deck_server.compute_capture_upload_hmac(secret, node_id, filename, n)
        return {
            "Content-Type": "application/octet-stream",
            "X-Capture-Node": node_id,
            "X-Capture-Filename": filename,
            "X-Capture-Nonce": n,
            "X-Capture-Auth": sig,
        }

    def _get_authed(self, path):
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            headers={"Authorization": f"Bearer {self.admin_token}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def test_i9_and_scout_identical_filenames_isolated_and_returned_201(self):
        i9_payload = _make_valid_dlf(b"I9-COM3-SEGMENT-DATA-AAAA")
        scout_payload = _make_valid_dlf(b"SCOUT-QCSUPER-SEGMENT-DATA-BBBB")
        pcap_payload = _make_valid_pcap(b"SCOUT-PCAP-FRAME")

        st1, body1 = self._upload_raw(
            i9_payload,
            self._signed_headers("i9", "seg_001.dlf", self.i9_secret),
        )
        self.assertEqual(st1, 201, body1)
        self.assertTrue(body1["ok"])
        self.assertEqual(body1["node_id"], "i9")
        self.assertEqual(body1["filename"], "seg_001.dlf")
        self.assertEqual(body1["manifest_name"], "i9__seg_001.dlf")
        self.assertEqual(body1["sha256"], hashlib.sha256(i9_payload).hexdigest())
        self.assertEqual(body1["size"], len(i9_payload))

        st2, body2 = self._upload_raw(
            scout_payload,
            self._signed_headers("scout", "seg_001.dlf", self.scout_secret),
        )
        self.assertEqual(st2, 201, body2)
        self.assertEqual(body2["manifest_name"], "scout__seg_001.dlf")
        self.assertEqual(body2["sha256"], hashlib.sha256(scout_payload).hexdigest())

        st3, body3 = self._upload_raw(
            pcap_payload,
            self._signed_headers("scout", "seg_002.pcap", self.scout_secret),
        )
        self.assertEqual(st3, 201, body3)
        self.assertEqual(body3["manifest_name"], "scout__seg_002.pcap")

        # Verify isolated storage on disk
        i9_disk = os.path.join(self.usb_ring_dir, "i9", "seg_001.dlf")
        scout_disk = os.path.join(self.usb_ring_dir, "scout", "seg_001.dlf")
        self.assertTrue(os.path.isfile(i9_disk))
        self.assertTrue(os.path.isfile(scout_disk))
        with open(i9_disk, "rb") as fh:
            self.assertEqual(fh.read(), i9_payload)
        with open(scout_disk, "rb") as fh:
            self.assertEqual(fh.read(), scout_payload)
        self.assertEqual(_find_part_files(self.usb_ring_dir), [])

        # Verify atomic per-node ingest state file
        with open(self.ingest_state_file, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["nodes"]["i9"]["accepted_count"], 1)
        self.assertEqual(state["nodes"]["i9"]["rejected_count"], 0)
        self.assertEqual(state["nodes"]["i9"]["ring_bytes"], len(i9_payload))
        self.assertEqual(state["nodes"]["scout"]["accepted_count"], 2)
        self.assertEqual(state["nodes"]["scout"]["ring_bytes"], len(scout_payload) + len(pcap_payload))

    def test_auth_failures_cross_node_mismatch_and_traversal_rejected_with_no_parts(self):
        dlf = _make_valid_dlf(b"VALID-DLF-BODY")

        # 1. Missing auth headers -> 401
        st, body = self._upload_raw(
            dlf,
            {"X-Capture-Node": "scout", "X-Capture-Filename": "a.dlf"},
        )
        self.assertEqual(st, 401, body)

        # 2. Admin bearer token alone cannot bypass per-node HMAC -> 401
        st, body = self._upload_raw(
            dlf,
            {
                "Authorization": f"Bearer {self.admin_token}",
                "X-Capture-Node": "scout",
                "X-Capture-Filename": "a.dlf",
            },
        )
        self.assertEqual(st, 401, body)

        # 3. Unknown node -> 401
        st, body = self._upload_raw(
            dlf,
            self._signed_headers("rogue", "a.dlf", "rogue-secret"),
        )
        self.assertEqual(st, 401, body)

        # 4. Wrong HMAC -> 401
        st, body = self._upload_raw(
            dlf,
            self._signed_headers("scout", "a.dlf", "totally-wrong-secret"),
        )
        self.assertEqual(st, 401, body)

        # 5. Cross-node token mismatch (i9 secret used to target scout) -> 403
        st, body = self._upload_raw(
            dlf,
            self._signed_headers("scout", "a.dlf", self.i9_secret),
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body["err"], "cross_node_forbidden")

        # 6. Path traversal filename -> 400
        for bad_name in ("../escape.dlf", "sub/a.dlf", "..\\a.dlf", ".hidden.dlf", "evil.txt"):
            st, body = self._upload_raw(
                dlf,
                self._signed_headers("scout", bad_name, self.scout_secret),
            )
            self.assertEqual(st, 400, f"Expected 400 for {bad_name!r}, got {st}: {body}")

        # 7. Reserved / traversal node IDs -> 400
        for bad_node in ("../evil", "usb", "a__b", ""):
            st, body = self._upload_raw(
                dlf,
                self._signed_headers(bad_node, "a.dlf", self.scout_secret),
            )
            self.assertEqual(st, 400, f"Expected 400 for node {bad_node!r}, got {st}: {body}")

        # 8. Invalid magic bytes (garbage .dlf and .pcap) -> 400
        st, body = self._upload_raw(
            b"NOT-A-VALID-DLF-HEADER-AT-ALL",
            self._signed_headers("scout", "bad.dlf", self.scout_secret),
        )
        self.assertEqual(st, 400, body)
        self.assertEqual(body["err"], "invalid_capture_format")

        st, body = self._upload_raw(
            b"NOT-A-VALID-PCAP-FILE-BYTES-1234567890",
            self._signed_headers("scout", "bad.pcap", self.scout_secret),
        )
        self.assertEqual(st, 400, body)
        self.assertEqual(body["err"], "invalid_capture_format")

        self.assertEqual(_find_part_files(self.usb_ring_dir), [])
        self.assertFalse(os.path.exists(os.path.join(self.usb_ring_dir, "scout", "bad.dlf")))
        self.assertFalse(os.path.exists(os.path.join(self.usb_ring_dir, "scout", "bad.pcap")))

    def test_50mib_limit_and_standard_post_1mib_limit_preserved(self):
        # Verify MAX_POST_BYTES is still 1 MiB
        self.assertEqual(deck_server.MAX_POST_BYTES, 1_048_576)

        # Standard JSON POST exceeding 1 MiB returns 413
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(
                "POST",
                "/api/action",
                body=b"",
                headers={
                    "Authorization": f"Bearer {self.admin_token}",
                    "Content-Type": "application/json",
                    "Content-Length": str(deck_server.MAX_POST_BYTES + 1),
                },
            )
            resp = conn.getresponse()
            self.assertEqual(resp.status, 413)
        finally:
            conn.close()

        # Upload exceeding 50 MiB via Content-Length returns 413 immediately with no .part file
        hdrs = self._signed_headers("i9", "huge.dlf", self.i9_secret)
        hdrs["Content-Length"] = str(deck_server.CAPTURE_UPLOAD_MAX_BYTES + 1)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("POST", "/api/ring/upload", body=b"", headers=hdrs)
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 413)
            self.assertEqual(body["err"], "payload_too_large")
        finally:
            conn.close()
        self.assertEqual(_find_part_files(self.usb_ring_dir), [])

        # Streaming chunked upload exceeding configured limit aborts with 413 and cleans .part
        deck_server.CAPTURE_UPLOAD_MAX_BYTES = 128 * 1024
        deck_server.CAPTURE_UPLOAD_CHUNK_SIZE = 32 * 1024
        chunk_data = b"A" * (64 * 1024)
        chunked_body = (
            f"{len(chunk_data):x}\r\n".encode("ascii") + chunk_data + b"\r\n"
            + f"{len(chunk_data):x}\r\n".encode("ascii") + chunk_data + b"\r\n"
            + b"10\r\n" + (b"B" * 16) + b"\r\n"
            + b"0\r\n\r\n"
        )
        hdrs = self._signed_headers("scout", "over_chunked.dlf", self.scout_secret)
        hdrs["Transfer-Encoding"] = "chunked"
        st, body = self._upload_raw(chunked_body, hdrs)
        self.assertEqual(st, 413, body)
        self.assertEqual(body["err"], "payload_too_large")
        self.assertEqual(_find_part_files(self.usb_ring_dir), [])

    def test_streaming_upload_above_1mib_succeeds_in_64k_chunks(self):
        # Build a valid multi-record DLF > 1 MiB (exceeds MAX_POST_BYTES, well below 50 MiB)
        rec = _make_valid_dlf(b"X" * 32756)  # 32768 bytes per record
        dlf_big = rec * 40  # 1.25 MiB (1,310,720 bytes)
        self.assertGreater(len(dlf_big), deck_server.MAX_POST_BYTES)

        write_sizes = []
        orig_os_write = os.write

        def _spy_write(fd, data):
            write_sizes.append(len(data))
            return orig_os_write(fd, data)

        with mock.patch("deck_server.os.write", side_effect=_spy_write):
            st, body = self._upload_raw(
                dlf_big,
                self._signed_headers("i9", "large_stream.dlf", self.i9_secret),
            )
        self.assertEqual(st, 201, body)
        self.assertEqual(body["size"], len(dlf_big))
        self.assertEqual(body["sha256"], hashlib.sha256(dlf_big).hexdigest())
        self.assertTrue(len(write_sizes) >= 20)
        self.assertTrue(all(sz <= deck_server.CAPTURE_UPLOAD_CHUNK_SIZE for sz in write_sizes))

    def test_per_node_eviction_does_not_evict_other_nodes(self):
        # Set per-node cap so 2 files fit but a 3rd evicts the oldest in that node only
        rec = _make_valid_dlf(b"Q" * 1000)  # 1012 bytes
        deck_server.CAPTURE_UPLOAD_NODE_CAP = 2200

        # Upload 1 file to scout
        st, _ = self._upload_raw(rec, self._signed_headers("scout", "keep_scout.dlf", self.scout_secret))
        self.assertEqual(st, 201)

        # Upload 3 files to i9 with distinct mtimes
        st, _ = self._upload_raw(rec, self._signed_headers("i9", "i9_1.dlf", self.i9_secret))
        self.assertEqual(st, 201)
        os.utime(os.path.join(self.usb_ring_dir, "i9", "i9_1.dlf"), (1000, 1000))

        st, _ = self._upload_raw(rec, self._signed_headers("i9", "i9_2.dlf", self.i9_secret))
        self.assertEqual(st, 201)
        os.utime(os.path.join(self.usb_ring_dir, "i9", "i9_2.dlf"), (2000, 2000))

        st, _ = self._upload_raw(rec, self._signed_headers("i9", "i9_3.dlf", self.i9_secret))
        self.assertEqual(st, 201)

        # i9_1.dlf evicted, i9_2 & i9_3 retained, scout untouched
        self.assertFalse(os.path.exists(os.path.join(self.usb_ring_dir, "i9", "i9_1.dlf")))
        self.assertTrue(os.path.exists(os.path.join(self.usb_ring_dir, "i9", "i9_2.dlf")))
        self.assertTrue(os.path.exists(os.path.join(self.usb_ring_dir, "i9", "i9_3.dlf")))
        self.assertTrue(os.path.exists(os.path.join(self.usb_ring_dir, "scout", "keep_scout.dlf")))

    def test_concurrent_upload_limit_returns_503_when_saturated(self):
        deck_server._CAPTURE_UPLOAD_SEM = threading.BoundedSemaphore(1)
        self.assertTrue(deck_server._CAPTURE_UPLOAD_SEM.acquire(blocking=False))
        try:
            st, body = self._upload_raw(
                _make_valid_dlf(b"BUSY"),
                self._signed_headers("scout", "busy.dlf", self.scout_secret),
            )
            self.assertEqual(st, 503, body)
            self.assertEqual(body["err"], "upload_busy")
        finally:
            deck_server._CAPTURE_UPLOAD_SEM.release()

    def test_api_ring_download_vault_verify_vault_ledger_and_lte_decode_with_legacy_compat(self):
        # Place a legacy flat usb_ring file AND upload i9 + scout files with identical names
        legacy_bytes = _make_valid_dlf(b"LEGACY-USB-PULL-DLF")
        with open(os.path.join(self.usb_ring_dir, "shared.dlf"), "wb") as fh:
            fh.write(legacy_bytes)

        i9_bytes = _make_valid_dlf(b"I9-PUSHED-DLF-SEGMENT")
        scout_bytes = _make_valid_dlf(b"SCOUT-PUSHED-DLF-SEGMENT")

        st, _ = self._upload_raw(i9_bytes, self._signed_headers("i9", "shared.dlf", self.i9_secret))
        self.assertEqual(st, 201)
        st, _ = self._upload_raw(scout_bytes, self._signed_headers("scout", "shared.dlf", self.scout_secret))
        self.assertEqual(st, 201)

        # 1. /api/ring lists all three distinctly
        status, raw = self._get_authed("/api/ring")
        self.assertEqual(status, 200)
        ring_names = {item["name"] for item in json.loads(raw.decode("utf-8"))}
        self.assertIn("usb__shared.dlf", ring_names)
        self.assertIn("i9__shared.dlf", ring_names)
        self.assertIn("scout__shared.dlf", ring_names)

        # 2. /ring/<name> downloads exact bytes for legacy and pushed nodes
        for name, expected in (
            ("usb__shared.dlf", legacy_bytes),
            ("i9__shared.dlf", i9_bytes),
            ("scout__shared.dlf", scout_bytes),
        ):
            status, dl_bytes = self._get_authed(f"/ring/{name}")
            self.assertEqual(status, 200, f"GET /ring/{name} failed")
            self.assertEqual(dl_bytes, expected)

        # Symlink inside node subdir rejected on /ring/ and vault_verify
        canary = os.path.join(self.tmpdir, "secret.txt")
        with open(canary, "wb") as fh:
            fh.write(b"CANARY")
        os.symlink(canary, os.path.join(self.usb_ring_dir, "scout", "link.dlf"))
        status, _ = self._get_authed("/ring/scout__link.dlf")
        self.assertEqual(status, 400)

        # 3. deck_server.vault_verify() verifies all three + rejects symlink
        for name, expected in (
            ("usb__shared.dlf", legacy_bytes),
            ("i9__shared.dlf", i9_bytes),
            ("scout__shared.dlf", scout_bytes),
        ):
            res = deck_server.vault_verify(name, hashlib.sha256(expected).hexdigest())
            self.assertTrue(res["ok"], res)
        bad_res = deck_server.vault_verify("scout__link.dlf", hashlib.sha256(b"CANARY").hexdigest())
        self.assertFalse(bad_res["ok"])
        self.assertEqual(bad_res["err"], "invalid_path")

        # 4. vault_sentinel vault_ledger.hash_confined_ring_file() verifies all three + rejects symlink
        ring_dirs = (self.ring_dir, self.usb_ring_dir)
        for name, expected in (
            ("usb__shared.dlf", legacy_bytes),
            ("i9__shared.dlf", i9_bytes),
            ("scout__shared.dlf", scout_bytes),
        ):
            vres = hash_confined_ring_file(name, ring_dirs=ring_dirs)
            self.assertTrue(vres["ok"], vres)
            self.assertEqual(vres["sha256"], hashlib.sha256(expected).hexdigest())
        vbad = hash_confined_ring_file("scout__link.dlf", ring_dirs=ring_dirs)
        self.assertFalse(vbad["ok"])
        self.assertEqual(vbad["err"], "invalid_path")

        # 5. s2_bundle() includes all three in ring + fleet_status
        bundle = deck_server.s2_bundle()
        b_ring_names = {item["name"] for item in bundle["ring"]}
        self.assertIn("usb__shared.dlf", b_ring_names)
        self.assertIn("i9__shared.dlf", b_ring_names)
        self.assertIn("scout__shared.dlf", b_ring_names)
        self.assertIn("i9", bundle["fleet"])
        self.assertIn("scout", bundle["fleet"])
        self.assertEqual(bundle["fleet"]["scout"]["diag_state"], "DIAG_LIVE_VIA_PUSH")

        # 6. lte_decode.decode_once() decodes all three into rf.db ring_manifest with per-node attribution
        orig_lte = {
            "RINGS": list(lte_decode.RINGS),
            "RING": lte_decode.RING,
            "RFDB": lte_decode.RFDB,
            "STATE_F": lte_decode.STATE_F,
            "LTE_STATE": lte_decode.LTE_STATE,
            "RF_STATE": lte_decode.RF_STATE,
            "CELLS_F": lte_decode.CELLS_F,
            "MIB_F": lte_decode.MIB_F,
            "PAGE_F": lte_decode.PAGE_F,
            "PHY_F": lte_decode.PHY_F,
        }
        try:
            lte_decode.RINGS = [self.usb_ring_dir, self.ring_dir]
            lte_decode.RING = self.ring_dir
            lte_decode.RFDB = self.rfdb_path
            lte_decode.STATE_F = os.path.join(self.tmpdir, "decode_state.json")
            lte_decode.LTE_STATE = os.path.join(self.tmpdir, "lte_state.json")
            lte_decode.RF_STATE = os.path.join(self.tmpdir, "rf_state.json")
            lte_decode.CELLS_F = os.path.join(self.tmpdir, "decoded_cells.json")
            lte_decode.MIB_F = os.path.join(self.tmpdir, "mib_obs.json")
            lte_decode.PAGE_F = os.path.join(self.tmpdir, "paging_obs.json")
            lte_decode.PHY_F = os.path.join(self.tmpdir, "phy_rssi.json")
            lte_decode._sha_cache.clear()

            lte_decode.decode_once()

            conn = sqlite3.connect(self.rfdb_path)
            try:
                rows = {
                    (r[0], r[1]): r[2]
                    for r in conn.execute("SELECT node_id, path, sha FROM ring_manifest").fetchall()
                }
            finally:
                conn.close()

            self.assertEqual(rows[("i9-com3", "usb__shared.dlf")], hashlib.sha256(legacy_bytes).hexdigest()[:32])
            self.assertEqual(rows[("i9", "i9__shared.dlf")], hashlib.sha256(i9_bytes).hexdigest()[:32])
            self.assertEqual(rows[("scout", "scout__shared.dlf")], hashlib.sha256(scout_bytes).hexdigest()[:32])
            # Symlink was NOT decoded
            self.assertNotIn(("scout", "scout__link.dlf"), rows)
        finally:
            for k, v in orig_lte.items():
                setattr(lte_decode, k, v)
            lte_decode._sha_cache.clear()

    def test_token_file_permission_and_symlink_hardening(self):
        # Permissive file mode (0644) -> fail closed
        os.chmod(self.tokens_file, 0o644)
        self.assertEqual(deck_server.load_capture_node_tokens(self.tokens_file, require_root_owner=False), {})
        os.chmod(self.tokens_file, 0o600)
        self.assertEqual(
            deck_server.load_capture_node_tokens(self.tokens_file, require_root_owner=False),
            {"i9": self.i9_secret, "scout": self.scout_secret},
        )
        # Symlinked token file -> fail closed
        link_path = os.path.join(self.auth_dir, "link_tokens.json")
        os.symlink(self.tokens_file, link_path)
        self.assertEqual(deck_server.load_capture_node_tokens(link_path, require_root_owner=False), {})

    def test_capture_push_client_upload_and_transient_retry(self):
        src_dir = os.path.join(self.tmpdir, "peer_out")
        os.makedirs(src_dir, exist_ok=True)
        cap_file = os.path.join(src_dir, "peer_001.dlf")
        cap_bytes = _make_valid_dlf(b"PEER-PUSH-CLIENT-PAYLOAD")
        with open(cap_file, "wb") as fh:
            fh.write(cap_bytes)

        upload_url = f"{self.base_url}/api/ring/upload"

        # Simulate 1 transient OSError followed by real upload
        real_upload_once = capture_push._upload_once
        calls = {"n": 0}

        def _flaky_once(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionResetError("transient link drop")
            return real_upload_once(*args, **kwargs)

        sleeps = []
        with mock.patch.object(capture_push, "_upload_once", side_effect=_flaky_once):
            ok, status, body = capture_push.upload_capture_file(
                filepath=cap_file,
                url=upload_url,
                node_id="scout",
                secret=self.scout_secret,
                max_retries=2,
                retry_backoff=0.1,
                sleep_fn=sleeps.append,
            )
        self.assertTrue(ok, body)
        self.assertEqual(status, 201)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(len(sleeps), 1)
        self.assertEqual(body["manifest_name"], "scout__peer_001.dlf")

        # Permanent 403 does NOT retry
        calls["n"] = 0
        sleeps.clear()
        ok2, status2, body2 = capture_push.upload_capture_file(
            filepath=cap_file,
            url=upload_url,
            node_id="scout",
            secret=self.i9_secret,
            max_retries=3,
            retry_backoff=0.1,
            sleep_fn=sleeps.append,
        )
        self.assertFalse(ok2)
        self.assertEqual(status2, 403)
        self.assertEqual(sleeps, [])

        # push_directory tracks state and skips already-uploaded files
        state_path = os.path.join(self.tmpdir, "push_state.json")
        res1 = capture_push.push_directory(
            watch_dir=src_dir,
            url=upload_url,
            node_id="i9",
            secret=self.i9_secret,
            state_file=state_path,
            min_age_s=0.0,
        )
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["pushed"], ["peer_001.dlf"])

        res2 = capture_push.push_directory(
            watch_dir=src_dir,
            url=upload_url,
            node_id="i9",
            secret=self.i9_secret,
            state_file=state_path,
            min_age_s=0.0,
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["pushed"], [])


if __name__ == "__main__":
    unittest.main()
