#!/usr/bin/env python3
"""Regression tests for idle daemon write suppression and Stage-2 nested timestamp hashing."""

import base64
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
LTE_DIR = os.path.join(DECK_DIR, "lte")
for p in (DECK_DIR, LTE_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import deck_server  # noqa: E402
import lte_decode  # noqa: E402
import lte_watch  # noqa: E402
import rf_collector  # noqa: E402
import rf_watchdog  # noqa: E402
import state_io  # noqa: E402
import usb_pull  # noqa: E402


def _ws_connect(port, token):
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    req = (
        f"GET /ws?token={token} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Origin: http://127.0.0.1:{port}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    )
    sock.sendall(req.encode("utf-8"))
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise RuntimeError("WS handshake closed prematurely")
        buf += chunk
    head, rest = buf.split(b"\r\n\r\n", 1)
    if b"101 " not in head.split(b"\r\n", 1)[0]:
        raise RuntimeError(f"WS upgrade failed: {head!r}")
    return sock, bytearray(rest)


def _ws_recv_frame(sock, buf, timeout=3.0):
    sock.settimeout(timeout)

    def _read_exact(n):
        while len(buf) < n:
            chunk = sock.recv(4096)
            if not chunk:
                raise EOFError("WS connection closed")
            buf.extend(chunk)
        out = bytes(buf[:n])
        del buf[:n]
        return out

    b0, b1 = _read_exact(2)
    length = b1 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _read_exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _read_exact(8))[0]
    payload = _read_exact(length)
    return b0 & 0x0F, payload


class TestStateIoChangeGating(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_state_io_gate_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_atomic_write_json_skips_fsync_and_replace_when_unchanged(self):
        path = os.path.join(self.tmpdir, "state.json")
        with mock.patch("state_io.os.fsync", wraps=os.fsync) as spy_fsync, mock.patch(
            "state_io.os.replace", wraps=os.replace
        ) as spy_replace:
            wrote1 = state_io.atomic_write_json(
                path, {"ts": "t1", "status": "ok", "n": 1}, skip_if_unchanged=True, ignore_keys=("ts",)
            )
            self.assertTrue(wrote1)
            self.assertEqual(spy_fsync.call_count, 1)
            self.assertEqual(spy_replace.call_count, 1)

            # Same semantic payload with new ts -> skipped completely
            wrote2 = state_io.atomic_write_json(
                path, {"ts": "t2", "status": "ok", "n": 1}, skip_if_unchanged=True, ignore_keys=("ts",)
            )
            self.assertFalse(wrote2)
            self.assertEqual(spy_fsync.call_count, 1)
            self.assertEqual(spy_replace.call_count, 1)

            # Semantic change -> written
            wrote3 = state_io.atomic_write_json(
                path, {"ts": "t3", "status": "ok", "n": 2}, skip_if_unchanged=True, ignore_keys=("ts",)
            )
            self.assertTrue(wrote3)
            self.assertEqual(spy_fsync.call_count, 2)
            self.assertEqual(spy_replace.call_count, 2)

    def test_atomic_update_json_skips_fsync_on_inplace_noop_and_writes_on_change(self):
        path = os.path.join(self.tmpdir, "upd.json")
        with mock.patch("state_io.os.fsync", wraps=os.fsync) as spy_fsync, mock.patch(
            "state_io.os.replace", wraps=os.replace
        ) as spy_replace:
            # Startup write when file does not exist
            res1 = state_io.atomic_update_json(
                path,
                lambda d: d.update({"ts": "t1", "val": 10}) or d,
                default=dict,
                skip_if_unchanged=True,
                ignore_keys=("ts",),
            )
            self.assertEqual(res1["val"], 10)
            self.assertEqual(spy_fsync.call_count, 1)
            self.assertEqual(spy_replace.call_count, 1)

            # In-place mutation of only ts -> skipped
            res2 = state_io.atomic_update_json(
                path,
                lambda d: d.update({"ts": "t2", "val": 10}) or d,
                default=dict,
                skip_if_unchanged=True,
                ignore_keys=("ts",),
            )
            self.assertEqual(res2["val"], 10)
            self.assertEqual(spy_fsync.call_count, 1)
            self.assertEqual(spy_replace.call_count, 1)

            # In-place mutation of semantic field -> written
            res3 = state_io.atomic_update_json(
                path,
                lambda d: d.update({"ts": "t3", "val": 11}) or d,
                default=dict,
                skip_if_unchanged=True,
                ignore_keys=("ts",),
            )
            self.assertEqual(res3["val"], 11)
            self.assertEqual(spy_fsync.call_count, 2)
            self.assertEqual(spy_replace.call_count, 2)


class TestRfWatchdogIdleSuppression(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_wd_idle_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE wifi (bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
        )
        conn.execute("CREATE TABLE watch (key TEXT PRIMARY KEY, ts REAL)")
        conn.execute("CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT)")
        conn.commit()
        conn.close()

        self.state_path = os.path.join(self.tmpdir, "deck_state.json")
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump({}, fh)

        self._orig = {
            "DB": rf_watchdog.DB,
            "STATE": rf_watchdog.STATE,
            "BASE": rf_watchdog.BASE,
            "OUT": rf_watchdog.OUT,
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "ha_push": rf_watchdog.ha_push,
            "_hb": rf_watchdog._hb,
            "_last_out_path": rf_watchdog._last_out_path,
            "_last_out_sig": rf_watchdog._last_out_sig,
        }
        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = os.path.join(self.tmpdir, "watchdog.json")
        rf_watchdog.OUT = os.path.join(self.tmpdir, "watchdog_state.json")
        rf_watchdog.WD_RESET = os.path.join(self.tmpdir, "wd_reset")
        rf_watchdog.LTE_STATE = os.path.join(self.tmpdir, "lte_state.json")
        rf_watchdog.MIB_OBS = os.path.join(self.tmpdir, "mib_obs.json")
        rf_watchdog.PAGING_OBS = os.path.join(self.tmpdir, "paging_obs.json")
        rf_watchdog._hb = 0
        rf_watchdog._last_out_path = None
        rf_watchdog._last_out_sig = None

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(rf_watchdog, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_idle_cycles_skip_writes_while_preserving_60s_ha_heartbeat(self):
        hb_calls = []
        rf_watchdog.ha_push = lambda entity, state, attrs: hb_calls.append((entity, state))

        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []
        with mock.patch("rf_watchdog.os.replace", wraps=os.replace) as spy_replace:
            # Startup cycle writes OUT once
            base, alerts, _ = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertEqual(spy_replace.call_count, 1)
            self.assertEqual(len(hb_calls), 1)

            # 12 subsequent idle cycles -> 0 file writes, 2 more HA link heartbeats (at _hb=7 and _hb=13)
            for _ in range(12):
                base, alerts, _ = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertEqual(spy_replace.call_count, 1)
            link_hbs = [e for e in hb_calls if e == ("sensor.rfdeck_link", "LIVE")]
            self.assertEqual(len(link_hbs), 3)

            # Real change (new BSSID) immediately writes OUT and BASE
            conn = sqlite3.connect(self.db_path)
            now_ts = time.time()
            conn.execute(
                "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:01", "TestAP", 6, 2437, -55, "WPA2", "V", now_ts, now_ts),
            )
            conn.commit()
            conn.close()
            base, alerts, dirty = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertTrue(dirty)
            self.assertEqual(spy_replace.call_count, 3)  # OUT + BASE


class TestRfCollectorIdleSuppression(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_col_idle_")
        self._orig = {
            "OUT": rf_collector.OUT,
            "LTE_STATE": rf_collector.LTE_STATE,
            "SIDE": rf_collector.SIDE,
            "_last_state_path": rf_collector._last_state_path,
            "_last_state_sig": rf_collector._last_state_sig,
        }
        rf_collector.OUT = os.path.join(self.tmpdir, "deck_state.json")
        rf_collector.LTE_STATE = os.path.join(self.tmpdir, "lte_state.json")
        rf_collector.SIDE = os.path.join(self.tmpdir, "rf_state.json")
        rf_collector._last_state_path = None
        rf_collector._last_state_sig = None

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(rf_collector, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_idle_writes_suppressed_and_diag_decode_expiry_triggers_write(self):
        now_ts = time.time()
        with open(rf_collector.LTE_STATE, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "status": "CAPTURE_STANDBY_NO_SIM",
                    "state": "DIAG_SIB_LIVE",
                    "bytes": 4096,
                    "sim": "ABSENT",
                    "ring_bytes": 8192,
                    "cells": [{"pci": 101, "earfcn": 2100}],
                    "diag_decode_ts": now_ts,
                },
                fh,
            )

        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE cells(ts REAL, sim TEXT, data TEXT)")

        with mock.patch("rf_collector.os.replace", wraps=os.replace) as spy_replace:
            # Cycle 1: startup write
            st1 = {"ts": "2026-12-20T00:00:00+0000", "wifi": "LIVE", "wifi_networks": 3}
            rf_collector.lte_poll(db, st1)
            self.assertEqual(st1["lte"], "DIAG_SIB_LIVE")
            self.assertTrue(rf_collector.write_deck_state(st1))
            self.assertEqual(spy_replace.call_count, 1)

            # Cycle 2..4: idle cycles with only ts changing -> 0 writes
            for i in range(3):
                st_idle = {"ts": f"2026-12-20T00:00:{15 * (i + 1):02d}+0000", "wifi": "LIVE", "wifi_networks": 3}
                rf_collector.lte_poll(db, st_idle)
                self.assertFalse(rf_collector.write_deck_state(st_idle))
            self.assertEqual(spy_replace.call_count, 1)

            # Cycle 5: diag_decode_ts expires past 900s -> transitions out of DIAG_SIB_LIVE and writes
            with mock.patch("rf_collector.time.time", return_value=now_ts + 901):
                st_exp = {"ts": "2026-12-20T00:15:01+0000", "wifi": "LIVE", "wifi_networks": 3}
                rf_collector.lte_poll(db, st_exp)
                self.assertEqual(st_exp["lte"], "CAPTURE_STANDBY_NO_SIM")
                self.assertEqual(st_exp["lte_cells"], [])
                self.assertTrue(rf_collector.write_deck_state(st_exp))
            self.assertEqual(spy_replace.call_count, 2)
        db.close()


class TestLteWatchIdleSuppression(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_lte_watch_idle_")
        self._orig = {
            "STATE": lte_watch.STATE,
            "SIDE": lte_watch.SIDE,
            "sim_state": lte_watch.sim_state,
        }
        lte_watch.STATE = os.path.join(self.tmpdir, "lte_state.json")
        lte_watch.SIDE = os.path.join(self.tmpdir, "rf_state.json")
        lte_watch.sim_state = lambda: "ABSENT"

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(lte_watch, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_write_state_loop_skips_idle_cycles_and_expires_stale_decode(self):
        now_ts = time.time()
        # Seed fresh decoded fields from lte_decode
        state_io.atomic_write_json(
            lte_watch.STATE,
            {
                "state": "DIAG_SIB_LIVE",
                "cells": [{"pci": 77, "earfcn": 2100}],
                "diag_decode_ts": now_ts,
                "rrc_logs_total": 5,
            },
        )
        st = {
            "started": "2026-12-20T00:00:00+0000",
            "status": "CAPTURE_STANDBY_NO_SIM",
            "sim": "ABSENT",
            "diag_open": True,
            "bytes": 0,
            "ring_bytes": 0,
            "bridge_clients": 0,
        }
        fake_now = [now_ts]
        cycles = [0]

        class _StepEvent:
            def is_set(self):
                return cycles[0] >= 7

            def wait(self, timeout=None):
                cycles[0] += 1
                if cycles[0] == 4:
                    # Semantic change on cycle 5: bytes increases
                    st["bytes"] = 2048
                elif cycles[0] == 5:
                    # Advance wall clock past 900s expiry on cycle 6
                    fake_now[0] = now_ts + 905
                return self.is_set()

        with mock.patch("lte_watch.time.time", side_effect=lambda: fake_now[0]), mock.patch(
            "lte_watch.write_state", wraps=lte_watch.write_state
        ) as spy_ws, mock.patch("state_io.os.fsync", wraps=os.fsync) as spy_fsync:
            lte_watch.write_state_loop(st, stop_event=_StepEvent())

        # Cycle 0: startup write (1)
        # Cycles 1, 2, 3: idle -> skipped (still 1)
        # Cycle 4: bytes changed -> written (2)
        # Cycle 5: diag_decode_ts expired (>900s) -> written (3)
        # Cycle 6: idle after expiry -> skipped (still 3)
        self.assertEqual(spy_ws.call_count, 3)
        self.assertEqual(spy_fsync.call_count, 3)
        with open(lte_watch.STATE, "r", encoding="utf-8") as fh:
            final = json.load(fh)
        self.assertNotIn("state", final)
        self.assertNotIn("diag_decode_ts", final)
        self.assertEqual(final["bytes"], 2048)


class TestUsbPullIdleSuppression(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_usb_idle_")
        self.out_dir = os.path.join(self.tmpdir, "usb_ring")
        self.state_file = os.path.join(self.tmpdir, "usb_pull_state.json")
        self.remote_files = {"cap_001.dlf": b"A" * 1024}
        self.server_enabled = True
        tc = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                if not tc.server_enabled:
                    self.send_response(503)
                    self.end_headers()
                    return
                if self.path == "/":
                    links = "\n".join(f'<a href="{n}">{n}</a>' for n in sorted(tc.remote_files))
                    body = f"<html><body>{links}</body></html>".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                name = self.path.lstrip("/")
                if name in tc.remote_files:
                    data = tc.remote_files[name]
                    self.send_response(200)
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

        self._orig = {
            "BASE": usb_pull.BASE,
            "OUT": usb_pull.OUT,
            "STATE": usb_pull.STATE,
        }
        usb_pull.BASE = f"http://127.0.0.1:{self.port}/"
        usb_pull.OUT = self.out_dir
        usb_pull.STATE = self.state_file

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for k, v in self._orig.items():
            setattr(usb_pull, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_idle_sync_skips_atomic_update_and_fsync(self):
        with mock.patch("usb_pull.atomic_update_json", wraps=usb_pull.atomic_update_json) as spy_upd, mock.patch(
            "state_io.os.fsync", wraps=os.fsync
        ) as spy_fsync:
            # First sync downloads cap_001.dlf (1 fsync) and writes state (1 fsync)
            self.assertEqual(usb_pull.sync(), 1)
            self.assertEqual(spy_upd.call_count, 1)
            self.assertEqual(spy_fsync.call_count, 2)

            # Subsequent idle syncs: got==0, no evictions, files unchanged, status=="ok" -> 0 updates/fsyncs
            for _ in range(5):
                self.assertEqual(usb_pull.sync(), 0)
            self.assertEqual(spy_upd.call_count, 1)
            self.assertEqual(spy_fsync.call_count, 2)

            # New remote file triggers download (1 fsync) + state update (1 fsync)
            self.remote_files["cap_002.dlf"] = b"B" * 1024
            self.assertEqual(usb_pull.sync(), 1)
            self.assertEqual(spy_upd.call_count, 2)
            self.assertEqual(spy_fsync.call_count, 4)

            # Channel down writes once, repeated channel_down skips
            self.server_enabled = False
            self.assertEqual(usb_pull.sync(), "channel_down")
            self.assertEqual(spy_upd.call_count, 3)
            self.assertEqual(usb_pull.sync(), "channel_down")
            self.assertEqual(spy_upd.call_count, 3)


class TestLteDecodeIdleSuppression(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_lte_dec_idle_")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        self._orig = {
            "RING": lte_decode.RING,
            "RFDB": lte_decode.RFDB,
            "LTE_STATE": lte_decode.LTE_STATE,
            "STATE_F": lte_decode.STATE_F,
            "CELLS_F": lte_decode.CELLS_F,
            "MIB_F": lte_decode.MIB_F,
            "PAGE_F": lte_decode.PAGE_F,
            "PHY_F": lte_decode.PHY_F,
        }
        self._orig_sha = dict(lte_decode._sha_cache)
        lte_decode._sha_cache.clear()
        lte_decode.RING = self.ring_dir
        lte_decode.RFDB = os.path.join(self.tmpdir, "rf.db")
        lte_decode.LTE_STATE = os.path.join(self.tmpdir, "lte_state.json")
        lte_decode.STATE_F = os.path.join(self.tmpdir, "lte_decode_state.json")
        lte_decode.CELLS_F = os.path.join(self.tmpdir, "decoded_cells.json")
        lte_decode.MIB_F = os.path.join(self.tmpdir, "mib_obs.json")
        lte_decode.PAGE_F = os.path.join(self.tmpdir, "paging_obs.json")
        lte_decode.PHY_F = os.path.join(self.tmpdir, "phy_rssi.json")

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(lte_decode, k, v)
        lte_decode._sha_cache.clear()
        lte_decode._sha_cache.update(self._orig_sha)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_rrc_pkt(self, pci, earfcn):
        msg = b"SIB1"
        body = struct.pack("<BBBBH", 1, 10, 0, 0, pci) + struct.pack(
            "<HHBH", earfcn, 1, lte_decode.CH_BCCH_DLSCH, len(msg)
        ) + msg
        return struct.pack("<HHQ", 12 + len(body), lte_decode.LOG_RRC_OTA, 0x1000000000) + body

    def test_idle_cycles_skip_all_json_writes_fsyncs_and_duplicate_cells_inserts(self):
        dlf_path = os.path.join(self.ring_dir, "0001.dlf")
        with open(dlf_path, "wb") as fh:
            fh.write(self._make_rrc_pkt(101, 2100))

        fake_sib1 = lambda _msg: {"cell_id": 12345, "tac": 42, "mcc": [3, 1, 0], "mnc": [4, 1, 0]}

        with mock.patch.object(lte_decode, "dl_sch_facts", side_effect=fake_sib1):
            # Cycle 1: decodes 1 RRC cell -> writes JSONs and inserts 1 cells row
            lte_decode.decode_once()
            conn = sqlite3.connect(lte_decode.RFDB)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 1)
            conn.close()

            # Cycles 2..6: completely idle -> 0 JSON writes, 0 fsyncs, 0 duplicate cells inserts
            with mock.patch("state_io.os.fsync", wraps=os.fsync) as spy_fsync, mock.patch(
                "lte_decode.atomic_write_json", wraps=lte_decode.atomic_write_json
            ) as spy_write, mock.patch(
                "lte_decode.atomic_update_json", wraps=lte_decode.atomic_update_json
            ) as spy_upd:
                for _ in range(5):
                    lte_decode.decode_once()
                self.assertEqual(spy_fsync.call_count, 0)
                self.assertEqual(spy_write.call_count, 0)
                self.assertEqual(spy_upd.call_count, 0)

            conn = sqlite3.connect(lte_decode.RFDB)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 1)
            conn.close()

            # Cycle 7: new RRC cell appended -> writes JSONs and inserts 2nd cells row
            with open(dlf_path, "ab") as fh:
                fh.write(self._make_rrc_pkt(202, 2100))
            lte_decode.decode_once()
            conn = sqlite3.connect(lte_decode.RFDB)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 2)
            conn.close()


class TestStage2NestedTimestampHashing(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_s2_hash_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE wifi (bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
        )
        conn.execute("CREATE TABLE cells (ts REAL, sim TEXT, data TEXT)")
        conn.execute("CREATE TABLE gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
        conn.execute("CREATE TABLE sib1 (ts REAL, pci INT, data TEXT)")
        conn.commit()
        conn.close()

        self.sent_dir = os.path.join(self.tmpdir, "sent")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(self.sent_dir, exist_ok=True)
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring, exist_ok=True)

        self.state_file = os.path.join(self.sent_dir, "deck_state.json")
        self.wd_file = os.path.join(self.sent_dir, "watchdog_state.json")
        with open(self.state_file, "w", encoding="utf-8") as fh:
            json.dump({"ts": "2026-12-20T00:00:01+0000", "wifi": "LIVE", "wifi_networks": 2, "lte": "STANDBY"}, fh)
        with open(self.wd_file, "w", encoding="utf-8") as fh:
            json.dump({"ts": "2026-12-20T00:00:01+0000", "watch": "LIVE", "rules_active": ["NEW_BSSID"], "alerts": []}, fh)

        self._orig = {
            "RFDB": deck_server.RFDB,
            "SENT": deck_server.SENT,
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "S2_CACHE_TTL": deck_server.S2_CACHE_TTL,
            "WS_POLL_INTERVAL": deck_server.WS_POLL_INTERVAL,
            "WS_HEARTBEAT_INTERVAL": deck_server.WS_HEARTBEAT_INTERVAL,
        }
        deck_server.RFDB = self.db_path
        deck_server.SENT = self.sent_dir
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring
        deck_server.AUTH_TOKEN = "nested-ts-test-token-0123456789abcdef"
        deck_server.invalidate_s2_cache()

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        deck_server.invalidate_s2_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_serialize_s2_bundle_strips_nested_ts_from_hash_but_preserves_payload(self):
        b1 = {
            "ts": 1000.0,
            "cells_n": 1,
            "gnss_n": 0,
            "ha_ts": 999.0,
            "wifi": [{"bssid": "aa:bb:cc:dd:ee:01"}],
            "ring": [],
            "state": {"ts": "2026-12-20T00:00:01+0000", "lte": "STANDBY", "wifi": "LIVE"},
            "watchdog": {"ts": "2026-12-20T00:00:01+0000", "alerts": [], "rules_active": ["NEW_BSSID"]},
        }
        b2 = {
            "ts": 1015.0,
            "cells_n": 1,
            "gnss_n": 0,
            "ha_ts": 999.0,
            "wifi": [{"bssid": "aa:bb:cc:dd:ee:01"}],
            "ring": [],
            "state": {"ts": "2026-12-20T00:00:16+0000", "lte": "STANDBY", "wifi": "LIVE"},
            "watchdog": {"ts": "2026-12-20T00:00:16+0000", "alerts": [], "rules_active": ["NEW_BSSID"]},
        }
        p1, h1 = deck_server._serialize_s2_bundle(b1)
        p2, h2 = deck_server._serialize_s2_bundle(b2)
        self.assertEqual(h1, h2)

        # Payload schema and timestamps remain intact
        d1 = json.loads(p1.decode("utf-8"))
        d2 = json.loads(p2.decode("utf-8"))
        self.assertEqual(d1["ts"], 1000.0)
        self.assertEqual(d1["state"]["ts"], "2026-12-20T00:00:01+0000")
        self.assertEqual(d1["watchdog"]["ts"], "2026-12-20T00:00:01+0000")
        self.assertEqual(d2["ts"], 1015.0)
        self.assertEqual(d2["state"]["ts"], "2026-12-20T00:00:16+0000")
        self.assertEqual(d2["watchdog"]["ts"], "2026-12-20T00:00:16+0000")

        # Real semantic change must alter content_hash
        b3 = dict(b2, cells_n=2)
        _, h3 = deck_server._serialize_s2_bundle(b3)
        self.assertNotEqual(h1, h3)

    def test_ws_sends_only_heartbeat_when_only_nested_timestamps_change(self):
        deck_server.S2_CACHE_TTL = 0.01
        deck_server.WS_POLL_INTERVAL = 0.03
        deck_server.WS_HEARTBEAT_INTERVAL = 0.12
        deck_server.invalidate_s2_cache()

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        sock = None
        try:
            sock, buf = _ws_connect(port, deck_server.AUTH_TOKEN)
            op, payload = _ws_recv_frame(sock, buf, timeout=2.0)
            self.assertEqual(op, 1)
            first = json.loads(payload.decode("utf-8"))
            self.assertNotIn("hb", first)

            # Rewrite both JSON files with ONLY updated nested timestamps
            with open(self.state_file, "w", encoding="utf-8") as fh:
                json.dump({"ts": "2026-12-20T00:00:99+0000", "wifi": "LIVE", "wifi_networks": 2, "lte": "STANDBY"}, fh)
            with open(self.wd_file, "w", encoding="utf-8") as fh:
                json.dump({"ts": "2026-12-20T00:00:99+0000", "watch": "LIVE", "rules_active": ["NEW_BSSID"], "alerts": []}, fh)

            # Next frame must be a heartbeat, NOT a full snapshot
            op2, payload2 = _ws_recv_frame(sock, buf, timeout=2.0)
            self.assertEqual(op2, 1)
            msg2 = json.loads(payload2.decode("utf-8"))
            self.assertTrue(msg2.get("hb"), f"Expected heartbeat frame, got full snapshot: {msg2}")

            # Now write a genuine alert -> must push full snapshot immediately
            with open(self.wd_file, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "ts": "2026-12-20T00:01:05+0000",
                        "watch": "LIVE",
                        "rules_active": ["NEW_BSSID"],
                        "alerts": [{"rule": "NEW_BSSID", "sev": "INFO"}],
                    },
                    fh,
                )
            deadline = time.monotonic() + 2.0
            got_alert = False
            while time.monotonic() < deadline:
                _, p = _ws_recv_frame(sock, buf, timeout=1.0)
                m = json.loads(p.decode("utf-8"))
                if not m.get("hb") and len((m.get("watchdog") or {}).get("alerts") or []) == 1:
                    got_alert = True
                    break
            self.assertTrue(got_alert, "Expected full snapshot push on genuine alert")
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
