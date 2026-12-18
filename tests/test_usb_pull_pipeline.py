#!/usr/bin/env python3
"""Unit and integration tests for multi-directory LTE decode, size-aware atomic USB pull, and Deck HUD status."""

import functools
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import lte_decode  # noqa: E402
import usb_pull  # noqa: E402


def make_dlf_rrc_record(pci=208, earfcn=2000, sfn=100, chtype=0x2D, msg=b"\xaa\xbb\xcc\xdd", qc_ts_raw=1 << 20):
    body = (
        struct.pack("<BBBBH", 5, 10, 0, 0, pci)
        + struct.pack("<HHBH", earfcn, sfn, chtype, len(msg))
        + msg
    )
    ln = 12 + len(body)
    return struct.pack("<HHQ", ln, lte_decode.LOG_RRC_OTA, qc_ts_raw) + body


def make_dlf_phy_record(rssi=-85, qc_ts_raw=2 << 20):
    body = bytearray(24)
    body[lte_decode.PHY_RSSI_OFF] = rssi & 0xFF
    ln = 12 + len(body)
    return struct.pack("<HHQ", ln, lte_decode.LOG_PHY_SERING, qc_ts_raw) + bytes(body)


def make_dlf_pcch_record(msg=b"\x01\x02\x03\x04", qc_ts_raw=3 << 20):
    ln = 12 + len(msg)
    return struct.pack("<HHQ", ln, lte_decode.LOG_PCCH_V9, qc_ts_raw) + msg


def make_pcap_bytes(extra=b""):
    header = b"\xd4\xc3\xb2\xa1\x02\x00\x04\x00" + (b"\x00" * 16)
    return header + extra


class QuietDirectoryHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class TestLteDecodeMultiDir(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_decode_")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring_dir = os.path.join(self.tmpdir, "usb_ring")
        self.edge_dir = os.path.join(self.tmpdir, "edge-core")
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring_dir, exist_ok=True)
        os.makedirs(self.edge_dir, exist_ok=True)

        self._saved = {
            "RING": lte_decode.RING,
            "USB_RING": lte_decode.USB_RING,
            "RFDB": lte_decode.RFDB,
            "LTE_STATE": lte_decode.LTE_STATE,
            "STATE_F": lte_decode.STATE_F,
            "CELLS_F": lte_decode.CELLS_F,
            "MIB_F": lte_decode.MIB_F,
            "PAGE_F": lte_decode.PAGE_F,
            "PHY_F": lte_decode.PHY_F,
        }
        lte_decode.RING = self.ring_dir
        lte_decode.USB_RING = self.usb_ring_dir
        lte_decode.RFDB = os.path.join(self.tmpdir, "rf.db")
        lte_decode.LTE_STATE = os.path.join(self.edge_dir, "lte_state.json")
        lte_decode.STATE_F = os.path.join(self.edge_dir, "decode_state.json")
        lte_decode.CELLS_F = os.path.join(self.edge_dir, "decoded_cells.json")
        lte_decode.MIB_F = os.path.join(self.edge_dir, "mib_obs.json")
        lte_decode.PAGE_F = os.path.join(self.edge_dir, "paging_obs.json")
        lte_decode.PHY_F = os.path.join(self.edge_dir, "phy_rssi.json")

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(lte_decode, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_decodes_usb_ring_and_namespaces_keys_without_collision(self):
        # Same filename in both ring and usb_ring
        local_dlf = os.path.join(self.ring_dir, "cap_001.dlf")
        usb_dlf = os.path.join(self.usb_ring_dir, "cap_001.dlf")

        local_rec = make_dlf_rrc_record(pci=101, earfcn=2000, msg=b"\x11\x11\x11\x11")
        with open(local_dlf, "wb") as fh:
            fh.write(local_rec)

        # Pre-seed decode_state.json as if local ring file was already decoded
        with open(lte_decode.STATE_F, "w") as fh:
            json.dump({"offsets": {"cap_001.dlf": len(local_rec)}}, fh)

        # Write USB capture with MIB, PCCH, SIB1, and PHY records
        usb_mib_msg = b"\xaa\x01\x02\x03"
        usb_sib1_msg = b"\xbb\x01\x02\x03"
        usb_pcch_msg = b"\xcc\x01\x02\x03"
        usb_bytes = (
            make_dlf_rrc_record(pci=208, earfcn=2000, msg=usb_mib_msg)
            + make_dlf_rrc_record(pci=367, earfcn=2000, msg=usb_sib1_msg)
            + make_dlf_pcch_record(msg=usb_pcch_msg)
            + make_dlf_phy_record(rssi=-82)
        )
        with open(usb_dlf, "wb") as fh:
            fh.write(usb_bytes)

        def fake_adec(cls_name, b, maxoff=3):
            if cls_name == "BCCH_BCH_Message" and b == usb_mib_msg:
                return {
                    "message": {
                        "dl-Bandwidth": "n25",
                        "phich-Config": {"phich-Resource": "oneSixth"},
                        "schedulingInfoSIB1-BR-r13": 0,
                    }
                }
            if cls_name == "PCCH_Message" and b == usb_pcch_msg:
                return {
                    "message": {
                        "c1": (
                            "paging",
                            {"paging-RecordList": [{"ue-Identity": "s-TMSI"}]},
                        )
                    }
                }
            if cls_name == "BCCH_DL_SCH_Message" and b == usb_sib1_msg:
                return {
                    "message": {
                        "c1": {
                            "systemInformationBlockType1": {
                                "criticalExtensions": {
                                    "cellIdentity": 123456,
                                    "trackingAreaCode": 4200,
                                    "cellAccessRelatedInfo": {
                                        "plmn-Identity": {
                                            "plmn-IdentityList": [{"mcc": "310", "mnc": "410"}]
                                        }
                                    },
                                }
                            }
                        }
                    }
                }
            return None

        with mock.patch.object(lte_decode, "_adec", side_effect=fake_adec):
            lte_decode.decode_once()

        # Verify decode_state preserves unprefixed local offset and adds usb__ offset
        with open(lte_decode.STATE_F) as fh:
            st = json.load(fh)
        self.assertEqual(st["offsets"]["cap_001.dlf"], len(local_rec))
        self.assertEqual(st["offsets"]["usb__cap_001.dlf"], len(usb_bytes))

        # Verify decoded_cells.json contains USB cells (local was skipped because offset == size)
        with open(lte_decode.CELLS_F) as fh:
            decoded_cells = json.load(fh)
        pcis = {c["pci"] for c in decoded_cells}
        self.assertIn(208, pcis)
        self.assertIn(367, pcis)
        self.assertNotIn(101, pcis)

        # Verify rf.db tables: cells, mib, paging, sib1, ring_manifest
        conn = sqlite3.connect(lte_decode.RFDB)
        cells_n = conn.execute("SELECT COUNT(*) FROM cells").fetchone()[0]
        mib_n = conn.execute("SELECT COUNT(*) FROM mib").fetchone()[0]
        paging_rows = conn.execute("SELECT n, recs FROM paging").fetchall()
        sib1_rows = conn.execute("SELECT pci, data FROM sib1").fetchall()
        manifest = conn.execute("SELECT path, size, sha FROM ring_manifest").fetchall()
        conn.close()

        self.assertGreaterEqual(cells_n, 1)
        self.assertEqual(mib_n, 1)
        self.assertEqual(paging_rows, [(1, 1)])
        self.assertEqual(len(sib1_rows), 1)
        self.assertEqual(sib1_rows[0][0], 367)
        expected_sha = hashlib.sha256(usb_bytes).hexdigest()[:32]
        self.assertEqual(manifest, [("usb__cap_001.dlf", len(usb_bytes), expected_sha)])

    def test_growing_and_replaced_dlf_offsets(self):
        usb_dlf = os.path.join(self.usb_ring_dir, "rolling.dlf")
        rec1 = make_dlf_rrc_record(pci=111, earfcn=2000)
        rec2 = make_dlf_rrc_record(pci=222, earfcn=2000)
        rec3 = make_dlf_rrc_record(pci=333, earfcn=2000)

        # Pass 1: rec1 + partial half of rec2
        with open(usb_dlf, "wb") as fh:
            fh.write(rec1 + rec2[:15])
        lte_decode.decode_once()

        with open(lte_decode.STATE_F) as fh:
            st1 = json.load(fh)
        # Offset must stop cleanly at end of rec1, not advance past EOF
        self.assertEqual(st1["offsets"]["usb__rolling.dlf"], len(rec1))

        # Pass 2: file grows to include full rec2
        with open(usb_dlf, "wb") as fh:
            fh.write(rec1 + rec2)
        lte_decode.decode_once()

        with open(lte_decode.STATE_F) as fh:
            st2 = json.load(fh)
        self.assertEqual(st2["offsets"]["usb__rolling.dlf"], len(rec1) + len(rec2))
        with open(lte_decode.CELLS_F) as fh:
            pcis = {c["pci"] for c in json.load(fh)}
        self.assertEqual(pcis, {111, 222})

        # Pass 3: replacement file smaller than stored offset resets offset to 0
        with open(usb_dlf, "wb") as fh:
            fh.write(rec3)
        self.assertLess(len(rec3), len(rec1) + len(rec2))
        lte_decode.decode_once()

        with open(lte_decode.STATE_F) as fh:
            st3 = json.load(fh)
        self.assertEqual(st3["offsets"]["usb__rolling.dlf"], len(rec3))
        with open(lte_decode.CELLS_F) as fh:
            pcis = {c["pci"] for c in json.load(fh)}
        self.assertIn(333, pcis)


class TestUsbPull(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_usb_pull_")
        self.remote_dir = os.path.join(self.tmpdir, "remote")
        self.out_dir = os.path.join(self.tmpdir, "usb_ring")
        self.state_file = os.path.join(self.tmpdir, "edge-core", "usb_pull_state.json")
        os.makedirs(self.remote_dir, exist_ok=True)
        os.makedirs(self.out_dir, exist_ok=True)

        self._saved = {
            "BASE": usb_pull.BASE,
            "OUT": usb_pull.OUT,
            "STATE_F": usb_pull.STATE_F,
            "CAP": usb_pull.CAP,
        }
        usb_pull.OUT = self.out_dir
        usb_pull.STATE_F = self.state_file

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(usb_pull, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _start_dir_server(self):
        handler = functools.partial(QuietDirectoryHandler, directory=self.remote_dir)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        return srv

    def _start_custom_server(self, handler_cls):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        return srv

    def test_pull_and_refetch_growing_dlf_and_pcap_atomically(self):
        dlf_part1 = make_dlf_rrc_record(pci=208, earfcn=2000)
        dlf_part2 = make_dlf_rrc_record(pci=367, earfcn=2000)
        pcap_part1 = make_pcap_bytes(b"\x01" * 16)
        pcap_part2 = make_pcap_bytes(b"\x01" * 64)

        with open(os.path.join(self.remote_dir, "win1.dlf"), "wb") as fh:
            fh.write(dlf_part1)
        with open(os.path.join(self.remote_dir, "win1.pcap"), "wb") as fh:
            fh.write(pcap_part1)

        srv = self._start_dir_server()
        try:
            usb_pull.BASE = f"http://127.0.0.1:{srv.server_address[1]}/"
            st1 = usb_pull.sync()
            self.assertEqual(st1["status"], "ok")
            self.assertEqual(st1["pulled"], 2)
            self.assertEqual(st1["updated"], 0)
            self.assertEqual(st1["rejected"], 0)
            self.assertEqual(st1["files"], 2)
            self.assertIsNotNone(st1["last_ok_ts"])
            self.assertEqual(os.path.getsize(os.path.join(self.out_dir, "win1.dlf")), len(dlf_part1))
            self.assertEqual(os.path.getsize(os.path.join(self.out_dir, "win1.pcap")), len(pcap_part1))

            # Second sync with unchanged sizes should skip both
            st2 = usb_pull.sync()
            self.assertEqual(st2["status"], "ok")
            self.assertEqual(st2["pulled"], 0)
            self.assertEqual(st2["updated"], 0)

            # Grow both files on remote
            with open(os.path.join(self.remote_dir, "win1.dlf"), "wb") as fh:
                fh.write(dlf_part1 + dlf_part2)
            with open(os.path.join(self.remote_dir, "win1.pcap"), "wb") as fh:
                fh.write(pcap_part2)

            st3 = usb_pull.sync()
            self.assertEqual(st3["status"], "ok")
            self.assertEqual(st3["pulled"], 0)
            self.assertEqual(st3["updated"], 2)
            self.assertEqual(os.path.getsize(os.path.join(self.out_dir, "win1.dlf")), len(dlf_part1 + dlf_part2))
            self.assertEqual(os.path.getsize(os.path.join(self.out_dir, "win1.pcap")), len(pcap_part2))

            # Ensure no leftover .part or .tmp files
            self.assertFalse(any(x.endswith(".part") for x in os.listdir(self.out_dir)))
            self.assertFalse(os.path.exists(self.state_file + ".tmp"))
            with open(self.state_file) as fh:
                disk_state = json.load(fh)
            self.assertEqual(disk_state["status"], "ok")
            self.assertEqual(disk_state["updated"], 2)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_rejects_html_on_file_download_and_misrouted_listing(self):
        # Case 1: Listing advertises a .dlf, but GET returns 200 text/html
        class HtmlFileHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/":
                    body = b'<html><body><a href="bad.dlf">bad.dlf</a><a href="bad.pcap">bad.pcap</a></body></html>'
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/bad.dlf":
                    body = b"<!DOCTYPE html><html><body>GHOST DECK UI</body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    # Lies about Content-Type but body is HTML
                    body = b"<html><body>Error page disguised as octet-stream</body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

        srv = self._start_custom_server(HtmlFileHandler)
        try:
            usb_pull.BASE = f"http://127.0.0.1:{srv.server_address[1]}/"
            st = usb_pull.sync()
            self.assertEqual(st["status"], "payload_rejected")
            self.assertEqual(st["pulled"], 0)
            self.assertEqual(st["rejected"], 2)
            self.assertEqual(os.listdir(self.out_dir), [])
            with open(self.state_file) as fh:
                disk_state = json.load(fh)
            self.assertEqual(disk_state["status"], "payload_rejected")
            self.assertEqual(disk_state["rejected"], 2)
        finally:
            srv.shutdown()
            srv.server_close()

        # Case 2: Port 8099 misrouted to DECK index.html (HTML page on /)
        class MisroutedDeckHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = b"<!DOCTYPE html><html><head><title>GHOST DECK</title></head><body>HUD</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv2 = self._start_custom_server(MisroutedDeckHandler)
        try:
            usb_pull.BASE = f"http://127.0.0.1:{srv2.server_address[1]}/"
            st2 = usb_pull.sync()
            self.assertEqual(st2["status"], "payload_rejected")
            self.assertEqual(st2["rejected"], 1)
            self.assertEqual(os.listdir(self.out_dir), [])
        finally:
            srv2.shutdown()
            srv2.server_close()

    def test_channel_down_writes_atomic_state_and_preserves_last_ok_ts(self):
        # Seed a prior ok state
        usb_pull.write_state({
            "status": "ok",
            "ts": "2026-12-17T10:00:00-0800",
            "last_ok_ts": "2026-12-17T10:00:00-0800",
            "pulled": 1,
            "updated": 0,
            "rejected": 0,
            "files": 0,
            "error": None,
        })
        # Find an unused local port
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]
        sock.close()

        usb_pull.BASE = f"http://127.0.0.1:{unused_port}/"
        st = usb_pull.sync()
        self.assertEqual(st["status"], "channel_down")
        self.assertEqual(st["last_ok_ts"], "2026-12-17T10:00:00-0800")
        self.assertIsNotNone(st["error"])

        with open(self.state_file) as fh:
            disk_state = json.load(fh)
        self.assertEqual(disk_state["status"], "channel_down")
        self.assertEqual(disk_state["last_ok_ts"], "2026-12-17T10:00:00-0800")

    def test_cap_excludes_part_files_from_deletion_and_count(self):
        part_file = os.path.join(self.out_dir, "inflight.dlf.part")
        with open(part_file, "wb") as fh:
            fh.write(b"\x00" * 200)

        old_dlf = make_dlf_rrc_record(pci=1, earfcn=2000)
        new_dlf = make_dlf_rrc_record(pci=2, earfcn=2000)
        p1 = os.path.join(self.out_dir, "a_old.dlf")
        p2 = os.path.join(self.out_dir, "b_new.dlf")
        with open(p1, "wb") as fh:
            fh.write(old_dlf)
        with open(p2, "wb") as fh:
            fh.write(new_dlf)
        os.utime(p1, (1000, 1000))
        os.utime(p2, (2000, 2000))

        usb_pull.CAP = len(new_dlf) + 5  # fits b_new.dlf only, not a_old.dlf
        kept = usb_pull._enforce_cap()
        self.assertEqual(kept, 1)
        self.assertTrue(os.path.exists(part_file))
        self.assertTrue(os.path.exists(p2))
        self.assertFalse(os.path.exists(p1))
        self.assertEqual(usb_pull._count_files(), 1)

    def test_guarded_loop_survives_exceptions_with_bounded_sleep(self):
        sleeps = []
        calls = [0]

        def fake_sync():
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("transient filesystem fault")
            if calls[0] == 2:
                return {"status": "channel_down"}
            return {"status": "ok"}

        def fake_sleep(secs):
            sleeps.append(secs)
            if len(sleeps) >= 3:
                raise KeyboardInterrupt()

        with mock.patch.object(usb_pull, "sync", side_effect=fake_sync), \
             mock.patch.object(usb_pull.time, "sleep", side_effect=fake_sleep):
            with self.assertRaises(KeyboardInterrupt):
                usb_pull.run_loop(poll_interval=45, min_retry=5, max_retry=10)

        self.assertEqual(sleeps, [5, 10, 45])


class TestDeckServerUsbPullIntegration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_srv_usb_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
        conn.execute("CREATE TABLE IF NOT EXISTS wifi (bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)")
        conn.execute("CREATE TABLE IF NOT EXISTS ring_manifest (path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL)")
        conn.commit()
        conn.close()

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring_dir = os.path.join(self.tmpdir, "usb_ring")
        self.edge_dir = os.path.join(self.tmpdir, "edge-core")
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring_dir, exist_ok=True)
        os.makedirs(self.edge_dir, exist_ok=True)

        self.usb_state_path = os.path.join(self.edge_dir, "usb_pull_state.json")
        self.token = "test-usb-pull-token-0123456789abcdef"

        self._saved = {
            "RFDB": deck_server.RFDB,
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "SENT": deck_server.SENT,
            "USB_PULL_STATE": deck_server.USB_PULL_STATE,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
        }
        deck_server.RFDB = self.db_path
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring_dir
        deck_server.SENT = self.edge_dir
        deck_server.USB_PULL_STATE = self.usb_state_path
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for k, v in self._saved.items():
            setattr(deck_server, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _req(self, method, path, body=None):
        hdrs = {"Authorization": f"Bearer {self.token}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, headers=hdrs, method=method)
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_stage2_and_api_usb_pull_missing_and_present(self):
        # When state file is missing, endpoints succeed with degraded status
        code, s2 = self._req("GET", "/api/stage2")
        self.assertEqual(code, 200)
        self.assertEqual(s2["usb_pull"]["status"], "missing")

        code2, up = self._req("GET", "/api/usb_pull")
        self.assertEqual(code2, 200)
        self.assertEqual(up["status"], "missing")

        # Write state file and verify both endpoints return it
        sample_state = {
            "status": "channel_down",
            "ts": "2026-12-17T18:00:00-0800",
            "last_ok_ts": "2026-12-17T17:50:00-0800",
            "pulled": 0,
            "updated": 0,
            "rejected": 0,
            "files": 3,
            "error": "Connection refused",
        }
        with open(self.usb_state_path, "w") as fh:
            json.dump(sample_state, fh)

        code3, s2_live = self._req("GET", "/api/stage2")
        self.assertEqual(code3, 200)
        self.assertEqual(s2_live["usb_pull"], sample_state)

        code4, up_live = self._req("GET", "/api/usb_pull")
        self.assertEqual(code4, 200)
        self.assertEqual(up_live, sample_state)

    def test_readf_whitelist_includes_usb_pull_state(self):
        sample_state = {"status": "ok", "files": 2}
        with open(self.usb_state_path, "w") as fh:
            json.dump(sample_state, fh)

        code, res = self._req("POST", "/api/action", {"action": "readf", "file": self.usb_state_path})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(json.loads(res["head"]), sample_state)

        # Non-whitelisted path still rejected
        code2, res2 = self._req("POST", "/api/action", {"action": "readf", "file": "/etc/passwd"})
        self.assertEqual(code2, 200)
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["err"], "not whitelisted")

    def test_vault_verify_strips_usb_prefix(self):
        usb_blob = make_dlf_rrc_record(pci=208, earfcn=2000)
        local_blob = make_dlf_rrc_record(pci=101, earfcn=2000)
        with open(os.path.join(self.usb_ring_dir, "cap_001.dlf"), "wb") as fh:
            fh.write(usb_blob)
        with open(os.path.join(self.ring_dir, "cap_001.dlf"), "wb") as fh:
            fh.write(local_blob)

        usb_sha32 = hashlib.sha256(usb_blob).hexdigest()[:32]
        local_sha32 = hashlib.sha256(local_blob).hexdigest()[:32]

        # usb__ prefix resolves to USB_RING/cap_001.dlf
        code, res = self._req("POST", "/api/verify", {"name": "usb__cap_001.dlf", "sha": usb_sha32})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(res["name"], "usb__cap_001.dlf")

        # Unprefixed resolves to RING_DIR/cap_001.dlf
        code2, res2 = self._req("POST", "/api/verify", {"name": "cap_001.dlf", "sha": local_sha32})
        self.assertEqual(code2, 200)
        self.assertTrue(res2["ok"])

        # Mismatched hash fails
        code3, res3 = self._req("POST", "/api/verify", {"name": "usb__cap_001.dlf", "sha": local_sha32})
        self.assertEqual(code3, 200)
        self.assertFalse(res3["ok"])

        # Path traversal fails safely
        code4, res4 = self._req("POST", "/api/verify", {"name": "../rf.db", "sha": "abc"})
        self.assertEqual(code4, 200)
        self.assertFalse(res4["ok"])


if __name__ == "__main__":
    unittest.main()
