#!/usr/bin/env python3
"""Tests enforcing ZERO-MOCK telemetry and OFFLINE-FIRST contracts."""

import ast
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import lte_decode  # noqa: E402


def _init_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.commit()
    conn.close()


class TestZeroMockAndOfflineFirst(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_zm_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_db(self.db_path)
        self.token = "zero-mock-test-token-0123456789abcdef"
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE
        self._orig_env_online = os.environ.pop("DECK_ALLOW_ONLINE_PORTRAITS", None)
        self._orig_env_xai = os.environ.pop("XAI_API_KEY", None)

        deck_server.RFDB = self.db_path
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file
        if self._orig_env_online is not None:
            os.environ["DECK_ALLOW_ONLINE_PORTRAITS"] = self._orig_env_online
        else:
            os.environ.pop("DECK_ALLOW_ONLINE_PORTRAITS", None)
        if self._orig_env_xai is not None:
            os.environ["XAI_API_KEY"] = self._orig_env_xai
        else:
            os.environ.pop("XAI_API_KEY", None)

    def _req(self, path, method="GET", body=None):
        headers = {"Authorization": f"Bearer {self.token}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_api_field_lte_without_rsrp_uses_presence_marker_not_minus_45(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        # Insert 4 minute buckets of LTE cells without RSRP (presence-only)
        # and 4 minute buckets of an LTE cell with real RSRP (-92 dBm).
        for offset_min in (10, 8, 6, 4):
            ts = now - offset_min * 60
            cells = [
                {"pci": 101, "earfcn": 2050, "src": "diag"},
                {"pci": 202, "earfcn": 2050, "rsrp": -92, "src": "diag"},
            ]
            conn.execute("INSERT INTO cells VALUES (?, ?, ?)", (ts, "UNKNOWN", json.dumps(cells)))
        conn.commit()
        conn.close()

        status, payload = self._req("/api/field")
        self.assertEqual(status, 200)
        for key in ("t0", "t1", "mins", "keys", "evts", "watch"):
            self.assertIn(key, payload)

        by_key = {item["k"]: item for item in payload["keys"]}
        self.assertIn("L:101:2050", by_key)
        self.assertIn("L:202:2050", by_key)

        presence_row = by_key["L:101:2050"]["row"]
        # -45 dBm encodes to chr(-45 + 140) == chr(95) == '_'
        self.assertNotIn("_", presence_row)
        self.assertIn("~", presence_row)
        self.assertEqual(set(presence_row), {".", "~"})

        measured_row = by_key["L:202:2050"]["row"]
        expected_char = chr(-92 + 140)
        self.assertIn(expected_char, measured_row)
        self.assertNotIn("~", measured_row)
        self.assertNotIn("_", measured_row)

    def test_operator_list_reports_offline_and_generate_blocks_outbound_by_default(self):
        status, info = self._req("/api/operator/list")
        self.assertEqual(status, 200)
        self.assertTrue(info["offline_mode"])
        self.assertFalse(info["online_enabled"])
        self.assertFalse(info["grok_ready"])

        status, res = self._req(
            "/api/operator/generate",
            method="POST",
            body={"prompt": "cyberpunk recon operator", "api_key": "xai-test-key"},
        )
        self.assertEqual(status, 200)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("offline"))
        self.assertIn("offline", res["err"].lower())

        # Direct call with urlopen patched to fail if any outbound request is attempted
        handler = object.__new__(deck_server.H)
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("outbound call attempted")):
            direct_res = handler._op_generate({"prompt": "test", "api_key": "xai-key"})
        self.assertFalse(direct_res["ok"])
        self.assertTrue(direct_res.get("offline"))

    def test_lte_decode_records_unknown_when_sim_unverified(self):
        ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(ring_dir, exist_ok=True)
        rfdb = os.path.join(self.tmpdir, "decode_rf.db")
        lte_state = os.path.join(self.tmpdir, "lte_state.json")
        state_f = os.path.join(self.tmpdir, "decode_state.json")
        cells_f = os.path.join(self.tmpdir, "decoded_cells.json")
        missing_side = os.path.join(self.tmpdir, "no_rf_state.json")

        # Seed a known decoded cell in decoded_cells.json so decode_once() persists to rf.db & lte_state.json
        with open(cells_f, "w", encoding="utf-8") as fh:
            json.dump([{"pci": 303, "earfcn": 600, "src": "diag", "t": time.time()}], fh)

        with mock.patch.object(lte_decode, "RING", ring_dir), \
             mock.patch.object(lte_decode, "RFDB", rfdb), \
             mock.patch.object(lte_decode, "LTE_STATE", lte_state), \
             mock.patch.object(lte_decode, "STATE_F", state_f), \
             mock.patch.object(lte_decode, "CELLS_F", cells_f), \
             mock.patch.object(lte_decode, "SIM_SIDE", missing_side):
            lte_decode.decode_once()

        with open(lte_state, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["sim"], "UNKNOWN")

        conn = sqlite3.connect(rfdb)
        rows = conn.execute("SELECT sim FROM cells").fetchall()
        conn.close()
        self.assertTrue(rows)
        self.assertEqual(rows[-1][0], "UNKNOWN")

        # When sidecar provides verified SIM state, probe_sim_state() uses it
        real_side = os.path.join(self.tmpdir, "rf_state.json")
        with open(real_side, "w", encoding="utf-8") as fh:
            json.dump({"sim": "READY"}, fh)
        with mock.patch.object(lte_decode, "SIM_SIDE", real_side):
            self.assertEqual(lte_decode.probe_sim_state(), "READY")

    def test_deck_supervisor_has_no_sntp_or_external_ntp(self):
        sup_path = os.path.join(DECK_DIR, "deck_supervisor.py")
        with open(sup_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("129.6.1.1", src)
        self.assertNotIn("def sntp", src)
        self.assertNotIn("sntp(", src)
        # Ensure valid Python syntax
        tree = ast.parse(src, filename=sup_path)
        func_names = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        self.assertNotIn("sntp", func_names)

    def test_index_html_has_zero_synthetic_fallbacks_or_scope_noise(self):
        idx_path = os.path.join(DECK_DIR, "index.html")
        with open(idx_path, "r", encoding="utf-8") as fh:
            html_src = fh.read()
        self.assertNotIn(":1950", html_src)
        self.assertNotIn("||2437", html_src)
        self.assertNotIn("||-82", html_src)
        self.assertNotIn("mapBin(1950)", html_src)
        self.assertNotIn("Math.sin(i*12.9898", html_src)
        self.assertNotIn("Math.sin(k*12.9898", html_src)
        self.assertNotIn('d.sim||"ABSENT"', html_src)
        self.assertIn('d.sim||"UNKNOWN"', html_src)
        self.assertIn("STANDBY", html_src)


if __name__ == "__main__":
    unittest.main()
