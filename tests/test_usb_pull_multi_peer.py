#!/usr/bin/env python3
"""Unit tests for multi-source peer registry and per-node usb_ring layout.

Covers:
- deck/usb_pull.py: peer registry loading (USB_PULL_PEERS_FILE, USB_PULL_PEERS),
  node_id validation, duplicate/reserved rejection, fail-closed per-peer tokens,
  simultaneous multi-peer pulls with identical filenames, partial outage isolation,
  per-peer capacity eviction & bounded evicted history, and 4 MiB streaming heap budget.
- deck/lte_decode.py: 1-level <node_id> subdirectory traversal under usb_ring,
  <node_id>__<filename> and legacy usb__<filename> manifest entries, and node_id
  provenance on decoded cell records.
- deck/deck_server.py: /api/ring, s2_bundle(), /ring/<node_id>__<filename> downloads,
  path traversal / symlink rejection, and vault_verify() for per-node and legacy files.
- deck/lab/vault_sentinel/vault_ledger.py: hash_confined_ring_file() for per-node
  and legacy usb_ring files and symlink/traversal confinement.
"""

import hashlib
import hmac
import io
import json
import os
import shutil
import sqlite3
import struct
import sys
import tempfile
import threading
import tracemalloc
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import lte_decode  # noqa: E402
import usb_pull  # noqa: E402
from deck.lab.vault_sentinel import vault_ledger  # noqa: E402


def _make_valid_pcap(total_size, fill_byte=b"\x00"):
    hdr = b"\xd4\xc3\xb2\xa1" + struct.pack("<HHlIII", 2, 4, 0, 0, 65535, 1)
    return hdr + (fill_byte * max(0, total_size - len(hdr)))


def _make_valid_dlf(total_size, fill_byte=b"\xaa", log_code=0xB0C0):
    rec_len = min(total_size, 65535)
    hdr = struct.pack("<HHQ", rec_len, log_code, 1)
    rem = max(0, total_size - len(hdr))
    return hdr + (fill_byte * rem)


def _pack_dlf_record(log_code, body, qc_ts_raw=1):
    ln = 12 + len(body)
    return struct.pack("<HHQ", ln, log_code, qc_ts_raw) + body


def _pack_rrc_ota_v14(pci, earfcn, chtype=2, msg=b"\x01\x02\x03"):
    # ev=14, rrc_rel=10, rrc_ver=0, bearer=0, phy=pci (6 bytes)
    # freq(I), sfn(H), chtype(B), ln(H) (9 bytes) + msg
    return struct.pack("<BBBBH", 14, 10, 0, 0, pci) + struct.pack(
        "<IHBH", earfcn, 100, chtype, len(msg)
    ) + msg


def _resp_hmac(token, path, nonce):
    msg = f"RESP:{path}:{nonce}".encode("utf-8")
    return hmac.new(token.encode("utf-8"), msg, hashlib.sha256).hexdigest()


class _MockPeerServer:
    def __init__(self, token, files=None, streaming_files=None):
        self.token = token
        self.files = dict(files or {})
        self.streaming_files = dict(streaming_files or {})
        self.enabled = True
        self.download_counts = {}
        self.seen_auth = []

        srv = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _verify_client_auth(self):
                nonce = self.headers.get(usb_pull.HEADER_NONCE, "")
                client_auth = self.headers.get(usb_pull.HEADER_AUTH, "")
                expected = hmac.new(
                    srv.token.encode("utf-8"),
                    f"REQ:{self.path}:{nonce}".encode("utf-8"),
                    hashlib.sha256,
                ).hexdigest()
                ok = hmac.compare_digest(client_auth, expected)
                srv.seen_auth.append((self.path, ok))
                return ok, nonce

            def do_GET(self):
                if not srv.enabled:
                    self.send_response(503)
                    self.end_headers()
                    return
                auth_ok, nonce = self._verify_client_auth()
                if not auth_ok:
                    self.send_response(403)
                    self.end_headers()
                    return
                if self.path == "/":
                    all_names = sorted(
                        set(srv.files.keys()) | set(srv.streaming_files.keys())
                    )
                    links = "\n".join(f'<a href="{n}">{n}</a>' for n in all_names)
                    body = f"<html><body>{links}</body></html>".encode("utf-8")
                    self.send_response(200)
                    self.send_header(
                        usb_pull.HEADER_AUTH, _resp_hmac(srv.token, self.path, nonce)
                    )
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                name = self.path.lstrip("/")
                if name in srv.streaming_files:
                    srv.download_counts[name] = srv.download_counts.get(name, 0) + 1
                    total_len, chunk_iter = srv.streaming_files[name]
                    self.send_response(200)
                    self.send_header(
                        usb_pull.HEADER_AUTH, _resp_hmac(srv.token, self.path, nonce)
                    )
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(total_len))
                    self.end_headers()
                    for chunk in chunk_iter():
                        self.wfile.write(chunk)
                    return
                if name in srv.files:
                    srv.download_counts[name] = srv.download_counts.get(name, 0) + 1
                    data = srv.files[name]
                    self.send_response(200)
                    self.send_header(
                        usb_pull.HEADER_AUTH, _resp_hmac(srv.token, self.path, nonce)
                    )
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.send_response(404)
                self.end_headers()

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2)


class TestUsbPullMultiPeer(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_multi_peer_test_")
        os.chmod(self.tmpdir, 0o700)
        self.out_dir = os.path.join(self.tmpdir, "usb_ring")
        self.state_file = os.path.join(self.tmpdir, "usb_pull_state.json")
        self.cfg_dir = os.path.join(self.tmpdir, "edge_core")
        os.makedirs(self.cfg_dir, exist_ok=True)
        os.chmod(self.cfg_dir, 0o700)

        self.i9_token = "i9-shared-secret-token-1111"
        self.scout_token = "scout-shared-secret-token-2222"
        self.i9_tok_file = os.path.join(self.cfg_dir, "i9_token")
        self.scout_tok_file = os.path.join(self.cfg_dir, "scout_token")
        for path, tok in (
            (self.i9_tok_file, self.i9_token),
            (self.scout_tok_file, self.scout_token),
        ):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(tok + "\n")
            os.chmod(path, 0o600)

        self.i9_srv = _MockPeerServer(self.i9_token)
        self.scout_srv = _MockPeerServer(self.scout_token)

        self._orig = {
            "OUT": usb_pull.OUT,
            "STATE": usb_pull.STATE,
            "STATE_FILE": usb_pull.STATE_FILE,
            "PEERS_FILE": usb_pull.PEERS_FILE,
            "TOKEN_FILE": usb_pull.TOKEN_FILE,
            "CAP": usb_pull.CAP,
            "MAX_EVICTED": usb_pull.MAX_EVICTED,
            "_last_sync_status": usb_pull._last_sync_status,
            "_last_peer_sync_status": dict(usb_pull._last_peer_sync_status),
        }
        self._orig_env = {
            k: os.environ.get(k)
            for k in ("USB_PULL_PEERS", "USB_PULL_PEERS_FILE", "USB_PULL_TOKEN")
        }
        for k in self._orig_env:
            os.environ.pop(k, None)

        usb_pull.OUT = self.out_dir
        usb_pull.STATE = self.state_file
        usb_pull.STATE_FILE = self.state_file
        usb_pull.PEERS_FILE = ""
        usb_pull.TOKEN_FILE = os.path.join(self.cfg_dir, "missing_global_token")
        usb_pull.CAP = 250 * 1024 * 1024
        usb_pull.MAX_EVICTED = 2000
        usb_pull._last_sync_status = None
        usb_pull._last_peer_sync_status.clear()

    def tearDown(self):
        self.i9_srv.close()
        self.scout_srv.close()
        for k, v in self._orig.items():
            if k == "_last_peer_sync_status":
                usb_pull._last_peer_sync_status.clear()
                usb_pull._last_peer_sync_status.update(v)
            else:
                setattr(usb_pull, k, v)
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_peers_file(self, payload, mode=0o600):
        pf = os.path.join(self.cfg_dir, "usb_pull_peers.json")
        with open(pf, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.chmod(pf, mode)
        return pf

    def test_pull_identical_filenames_from_two_peers_without_collision(self):
        i9_blob = _make_valid_dlf(2048, b"I")
        scout_blob = _make_valid_dlf(2048, b"S")
        self.i9_srv.files["cap_001.dlf"] = i9_blob
        self.scout_srv.files["cap_001.dlf"] = scout_blob

        pf = self._write_peers_file(
            {
                "peers": [
                    {
                        "node_id": "i9",
                        "base_url": self.i9_srv.base_url,
                        "token_file": self.i9_tok_file,
                    },
                    {
                        "node_id": "scout",
                        "base_url": self.scout_srv.base_url,
                        "token_file": self.scout_tok_file,
                    },
                ]
            }
        )
        os.environ["USB_PULL_PEERS_FILE"] = pf

        got = usb_pull.sync()
        self.assertEqual(got, 2)

        i9_dst = os.path.join(self.out_dir, "i9", "cap_001.dlf")
        scout_dst = os.path.join(self.out_dir, "scout", "cap_001.dlf")
        with open(i9_dst, "rb") as fh:
            self.assertEqual(fh.read(), i9_blob)
        with open(scout_dst, "rb") as fh:
            self.assertEqual(fh.read(), scout_blob)

        # Verify mutual HMAC auth succeeded on both peers
        self.assertTrue(self.i9_srv.seen_auth and all(ok for _, ok in self.i9_srv.seen_auth))
        self.assertTrue(self.scout_srv.seen_auth and all(ok for _, ok in self.scout_srv.seen_auth))

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "ok")
        self.assertEqual(st["pulled"], 2)
        self.assertEqual(st["files"], 2)
        self.assertEqual(st["peers"]["i9"]["status"], "ok")
        self.assertEqual(st["peers"]["i9"]["pulled"], 1)
        self.assertEqual(st["peers"]["i9"]["files"], 1)
        self.assertEqual(st["peers"]["scout"]["status"], "ok")
        self.assertEqual(st["peers"]["scout"]["pulled"], 1)
        self.assertEqual(st["peers"]["scout"]["files"], 1)

    def test_partial_peer_outage_and_auth_unconfigured_isolated_per_peer(self):
        self.i9_srv.files["cap_001.dlf"] = _make_valid_dlf(1024, b"A")
        self.scout_srv.files["cap_001.dlf"] = _make_valid_dlf(1024, b"B")
        self.scout_srv.enabled = False

        # Untrusted (world-readable) token file for third peer; must fail closed even if global token exists
        os.environ["USB_PULL_TOKEN"] = "global-token-must-not-override-untrusted-peer"
        bad_tok_file = os.path.join(self.cfg_dir, "bad_peer_token")
        with open(bad_tok_file, "w", encoding="utf-8") as fh:
            fh.write("untrusted-token\n")
        os.chmod(bad_tok_file, 0o644)

        os.environ["USB_PULL_PEERS"] = json.dumps(
            [
                {
                    "node_id": "i9",
                    "base_url": self.i9_srv.base_url,
                    "token_file": self.i9_tok_file,
                },
                {
                    "node_id": "scout",
                    "base_url": self.scout_srv.base_url,
                    "token_file": self.scout_tok_file,
                },
                {
                    "node_id": "rogue-node",
                    "base_url": self.i9_srv.base_url,
                    "token_file": bad_tok_file,
                },
            ]
        )

        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            got = usb_pull.sync()

        self.assertEqual(got, 1)
        self.assertTrue(os.path.isfile(os.path.join(self.out_dir, "i9", "cap_001.dlf")))
        self.assertFalse(os.path.exists(os.path.join(self.out_dir, "scout", "cap_001.dlf")))

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "ok")
        self.assertEqual(st["pulled"], 1)
        self.assertEqual(st["files"], 1)
        self.assertEqual(st["peers"]["i9"]["status"], "ok")
        self.assertEqual(st["peers"]["scout"]["status"], "channel_down")
        self.assertEqual(st["peers"]["rogue-node"]["status"], "auth_unconfigured")
        self.assertIn("rogue-node", err_buf.getvalue())

    def test_per_peer_cap_and_bounded_eviction_history(self):
        usb_pull.MAX_EVICTED = 2
        for idx in range(4):
            self.i9_srv.files[f"cap_{idx:02d}.dlf"] = _make_valid_dlf(40 * 1024, bytes([idx]))
        self.scout_srv.files["keep.pcap"] = _make_valid_pcap(40 * 1024, b"K")

        peers = [
            {
                "node_id": "i9",
                "base_url": self.i9_srv.base_url,
                "token_file": self.i9_tok_file,
                "cap_bytes": 50 * 1024,
            },
            {
                "node_id": "scout",
                "base_url": self.scout_srv.base_url,
                "token_file": self.scout_tok_file,
                "cap_bytes": 200 * 1024,
            },
        ]
        got = usb_pull.sync(peers=peers)
        self.assertEqual(got, 5)

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["peers"]["i9"]["files"], 1)
        self.assertLessEqual(len(st["peers"]["i9"]["evicted"]), 2)
        self.assertGreater(len(st["peers"]["i9"]["evicted"]), 0)
        self.assertEqual(st["peers"]["scout"]["files"], 1)
        self.assertEqual(st["peers"]["scout"]["evicted"], [])
        self.assertLessEqual(len(st["evicted"]), 2)

    def test_peer_config_validation_rejects_duplicates_reserved_and_untrusted_files(self):
        # Duplicate node_id
        pf_dup = self._write_peers_file(
            [
                {"node_id": "i9", "base_url": self.i9_srv.base_url},
                {"node_id": "i9", "base_url": self.scout_srv.base_url},
            ]
        )
        with self.assertRaises(ValueError):
            usb_pull.load_peers(peers_file=pf_dup)

        # Reserved or invalid node_ids
        for bad_id in (".", "..", "usb", "a__b", "UpperCase", "-leading", "a/b", ""):
            pf_bad = self._write_peers_file(
                [{"node_id": bad_id, "base_url": self.i9_srv.base_url}]
            )
            with self.assertRaises(ValueError, msg=f"Expected rejection for {bad_id!r}"):
                usb_pull.load_peers(peers_file=pf_bad)

        # World-readable peers file rejected
        pf_perm = self._write_peers_file(
            [{"node_id": "i9", "base_url": self.i9_srv.base_url}], mode=0o644
        )
        with self.assertRaises(PermissionError):
            usb_pull.load_peers(peers_file=pf_perm)

        # Symlinked peers file rejected
        pf_good = self._write_peers_file(
            [{"node_id": "i9", "base_url": self.i9_srv.base_url}], mode=0o600
        )
        pf_link = os.path.join(self.cfg_dir, "peers_symlink.json")
        os.symlink(pf_good, pf_link)
        with self.assertRaises(OSError):
            usb_pull.load_peers(peers_file=pf_link)

        # Non-root owner rejected when require_root_owner=True
        if os.geteuid() != 0:
            with self.assertRaises(PermissionError):
                usb_pull.load_peers(peers_file=pf_good, require_root_owner=True)

    def test_multi_peer_streaming_16mib_stays_under_4mib_heap(self):
        total_bytes = 16 * 1024 * 1024
        chunk_size = 64 * 1024
        pcap_hdr = b"\xd4\xc3\xb2\xa1" + struct.pack("<HHlIII", 2, 4, 0, 0, 65535, 1)
        first_chunk = pcap_hdr + (b"\x5a" * (chunk_size - len(pcap_hdr)))
        body_chunk = bytes(range(256)) * (chunk_size // 256)
        num_chunks = total_bytes // chunk_size

        def _stream_16mib():
            yield first_chunk
            for _ in range(num_chunks - 1):
                yield body_chunk

        self.scout_srv.streaming_files["large_scout.pcap"] = (total_bytes, _stream_16mib)
        peers = [
            {
                "node_id": "scout",
                "base_url": self.scout_srv.base_url,
                "token_file": self.scout_tok_file,
            }
        ]

        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            got = usb_pull.sync(peers=peers)
            _cur, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        self.assertEqual(got, 1)
        self.assertLess(peak, 4 * 1024 * 1024)
        self.assertEqual(
            os.path.getsize(os.path.join(self.out_dir, "scout", "large_scout.pcap")),
            total_bytes,
        )


class TestMultiPeerDecodeServerAndVault(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_multi_peer_e2e_")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring_dir = os.path.join(self.tmpdir, "usb_ring")
        self.sent_dir = os.path.join(self.tmpdir, "edge-core")
        os.makedirs(os.path.join(self.usb_ring_dir, "i9"), exist_ok=True)
        os.makedirs(os.path.join(self.usb_ring_dir, "scout"), exist_ok=True)
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.sent_dir, exist_ok=True)

        self.rfdb = os.path.join(self.tmpdir, "rf.db")
        self.canary = os.path.join(self.tmpdir, "canary.txt")
        with open(self.canary, "wb") as fh:
            fh.write(b"TOP-SECRET-OUTSIDE-RING")
        self.canary_sha = hashlib.sha256(b"TOP-SECRET-OUTSIDE-RING").hexdigest()

        # Save lte_decode globals
        self._orig_lte = {
            "RINGS": lte_decode.RINGS,
            "RING": lte_decode.RING,
            "RFDB": lte_decode.RFDB,
            "STATE_F": lte_decode.STATE_F,
            "CELLS_F": lte_decode.CELLS_F,
            "LTE_STATE": lte_decode.LTE_STATE,
            "PHY_F": lte_decode.PHY_F,
            "MIB_F": lte_decode.MIB_F,
            "PAGE_F": lte_decode.PAGE_F,
            "_rspec": lte_decode._rspec,
        }
        lte_decode.RINGS = [self.usb_ring_dir, self.ring_dir]
        lte_decode.RING = self.ring_dir
        lte_decode.RFDB = self.rfdb
        lte_decode.STATE_F = os.path.join(self.sent_dir, "decode_state.json")
        lte_decode.CELLS_F = os.path.join(self.sent_dir, "decoded_cells.json")
        lte_decode.LTE_STATE = os.path.join(self.sent_dir, "lte_state.json")
        lte_decode.PHY_F = os.path.join(self.sent_dir, "phy_rssi.json")
        lte_decode.MIB_F = os.path.join(self.sent_dir, "mib_obs.json")
        lte_decode.PAGE_F = os.path.join(self.sent_dir, "paging_obs.json")
        lte_decode._rspec = False
        lte_decode._sha_cache.clear()

        # Save deck_server globals
        self.token = "multi-peer-deck-server-token-9999"
        self._orig_srv = {
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "SENT": deck_server.SENT,
            "RFDB": deck_server.RFDB,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
        }
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring_dir
        deck_server.SENT = self.sent_dir
        deck_server.RFDB = self.rfdb
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        for k, v in self._orig_lte.items():
            setattr(lte_decode, k, v)
        lte_decode._sha_cache.clear()
        for k, v in self._orig_srv.items():
            setattr(deck_server, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path):
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def _post_verify(self, payload):
        req = urllib.request.Request(
            f"{self.base_url}/api/verify",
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
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_lte_decode_emits_per_node_and_legacy_manifests_and_cell_node_id(self):
        i9_blob = _pack_dlf_record(lte_decode.LOG_RRC_OTA, _pack_rrc_ota_v14(101, 5110))
        scout_blob = _pack_dlf_record(lte_decode.LOG_RRC_OTA, _pack_rrc_ota_v14(202, 5220))
        legacy_blob = _pack_dlf_record(lte_decode.LOG_RRC_OTA, _pack_rrc_ota_v14(303, 5330))

        with open(os.path.join(self.usb_ring_dir, "i9", "cap_001.dlf"), "wb") as fh:
            fh.write(i9_blob)
        with open(os.path.join(self.usb_ring_dir, "scout", "cap_001.dlf"), "wb") as fh:
            fh.write(scout_blob)
        with open(os.path.join(self.usb_ring_dir, "legacy.dlf"), "wb") as fh:
            fh.write(legacy_blob)

        lte_decode.decode_once()

        conn = sqlite3.connect(self.rfdb)
        manifest = {
            r[0]: (r[1], r[2])
            for r in conn.execute("SELECT path, size, sha FROM ring_manifest").fetchall()
        }
        conn.close()

        self.assertEqual(
            manifest["i9__cap_001.dlf"],
            (len(i9_blob), hashlib.sha256(i9_blob).hexdigest()[:32]),
        )
        self.assertEqual(
            manifest["scout__cap_001.dlf"],
            (len(scout_blob), hashlib.sha256(scout_blob).hexdigest()[:32]),
        )
        self.assertEqual(
            manifest["usb__legacy.dlf"],
            (len(legacy_blob), hashlib.sha256(legacy_blob).hexdigest()[:32]),
        )

        with open(lte_decode.CELLS_F, "r", encoding="utf-8") as fh:
            cells_by_pci = {c["pci"]: c for c in json.load(fh)}
        self.assertEqual(cells_by_pci[101]["node_id"], "i9")
        self.assertEqual(cells_by_pci[202]["node_id"], "scout")
        self.assertEqual(cells_by_pci[303]["node_id"], "usb")

    def test_deck_server_ring_listing_downloads_s2_bundle_and_traversal_guards(self):
        i9_bytes = b"I9-CAPTURE-DATA-001"
        scout_bytes = b"SCOUT-CAPTURE-DATA-001"
        legacy_bytes = b"LEGACY-USB-CAPTURE-DATA"
        with open(os.path.join(self.usb_ring_dir, "i9", "cap_001.dlf"), "wb") as fh:
            fh.write(i9_bytes)
        with open(os.path.join(self.usb_ring_dir, "scout", "cap_001.dlf"), "wb") as fh:
            fh.write(scout_bytes)
        with open(os.path.join(self.usb_ring_dir, "legacy.dlf"), "wb") as fh:
            fh.write(legacy_bytes)
        with open(os.path.join(self.sent_dir, "deck_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"lte": "STANDBY", "lte_cells": []}, fh)

        # /api/ring lists all three entries distinctly
        code, body = self._get("/api/ring")
        self.assertEqual(code, 200)
        names = [item["name"] for item in json.loads(body.decode("utf-8"))]
        self.assertIn("i9__cap_001.dlf", names)
        self.assertIn("scout__cap_001.dlf", names)
        self.assertIn("usb__legacy.dlf", names)

        # s2_bundle detects fresh per-node files
        bundle = deck_server.s2_bundle()
        self.assertEqual(bundle["state"]["lte"], "DIAG_LIVE_VIA_USB")
        self.assertEqual(
            bundle["state"]["lte_diag_bytes"],
            len(i9_bytes) + len(scout_bytes) + len(legacy_bytes),
        )

        # /ring/<node_id>__<filename> serves exact file bytes
        for path, expected in (
            ("/ring/i9__cap_001.dlf", i9_bytes),
            ("/ring/scout__cap_001.dlf", scout_bytes),
            ("/ring/usb__legacy.dlf", legacy_bytes),
        ):
            c, data = self._get(path)
            self.assertEqual(c, 200, f"GET {path} failed with {c}")
            self.assertEqual(data, expected)

        # Traversal and symlink attempts return HTTP 404
        os.symlink(self.canary, os.path.join(self.usb_ring_dir, "i9", "link.dlf"))
        os.symlink(self.tmpdir, os.path.join(self.usb_ring_dir, "evilnode"))
        for bad_path in (
            "/ring/..%2fcanary.txt",
            "/ring/i9__..%2fcanary.txt",
            "/ring/..__canary.txt",
            "/ring/i9__link.dlf",
            "/ring/evilnode__canary.txt",
            "/ring/i9__",
        ):
            c, _ = self._get(bad_path)
            self.assertEqual(c, 404, f"Expected 404 for {bad_path}, got {c}")

    def test_vault_verify_and_vault_ledger_verify_per_node_and_legacy(self):
        i9_bytes = b"VAULT-I9-PAYLOAD"
        scout_bytes = b"VAULT-SCOUT-PAYLOAD"
        legacy_bytes = b"VAULT-LEGACY-PAYLOAD"
        with open(os.path.join(self.usb_ring_dir, "i9", "cap_001.dlf"), "wb") as fh:
            fh.write(i9_bytes)
        with open(os.path.join(self.usb_ring_dir, "scout", "cap_001.dlf"), "wb") as fh:
            fh.write(scout_bytes)
        with open(os.path.join(self.usb_ring_dir, "legacy.dlf"), "wb") as fh:
            fh.write(legacy_bytes)

        i9_sha = hashlib.sha256(i9_bytes).hexdigest()
        scout_sha = hashlib.sha256(scout_bytes).hexdigest()
        legacy_sha = hashlib.sha256(legacy_bytes).hexdigest()

        # deck_server.vault_verify via /api/verify
        for name, sha in (
            ("i9__cap_001.dlf", i9_sha),
            ("scout__cap_001.dlf", scout_sha),
            ("usb__legacy.dlf", legacy_sha),
        ):
            code, body = self._post_verify({"name": name, "sha": sha})
            self.assertEqual(code, 200)
            self.assertTrue(body["ok"], body)
            self.assertEqual(body["sha"], sha)

            # vault_ledger.hash_confined_ring_file
            res = vault_ledger.hash_confined_ring_file(
                name, ring_dirs=(self.ring_dir, self.usb_ring_dir)
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["sha256"], sha)

        # Cross-node hash mismatch fails cleanly
        code, body = self._post_verify({"name": "i9__cap_001.dlf", "sha": scout_sha})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertEqual(body["sha"], i9_sha)

        # Symlinked node dir and symlinked file rejected by both vault_verify and vault_ledger
        os.symlink(self.canary, os.path.join(self.usb_ring_dir, "i9", "sym.dlf"))
        os.symlink(self.tmpdir, os.path.join(self.usb_ring_dir, "symnode"))

        for bad_name, expected_err in (
            ("i9__", "invalid_name"),
            ("i9__.", "invalid_name"),
            ("i9__..", "invalid_name"),
            ("..__canary.txt", "invalid_name"),
            ("__cap.dlf", "invalid_name"),
            ("Upper__cap.dlf", "invalid_name"),
            ("i9__../canary.txt", "invalid_name"),
            ("i9__sym.dlf", "invalid_path"),
            ("symnode__canary.txt", "invalid_path"),
        ):
            code, body = self._post_verify({"name": bad_name, "sha": self.canary_sha})
            self.assertEqual(code, 400, f"Expected 400 for {bad_name!r}, got {code}: {body}")
            self.assertEqual(body["err"], expected_err)

            res = vault_ledger.hash_confined_ring_file(
                bad_name, ring_dirs=(self.ring_dir, self.usb_ring_dir)
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["err"], expected_err)


if __name__ == "__main__":
    unittest.main()
