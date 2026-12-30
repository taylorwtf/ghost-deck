#!/usr/bin/env python3
"""Unit and browser tests for unifying LTE contacts on c:<pci> with per-EARFCN waterfall tracks."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright

    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz REAL, rssi INT, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS ring_manifest (path TEXT, size INT, sha TEXT, ts REAL)")
    conn.commit()
    return conn


class TestLteContactUnification(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_lte_unify_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_db(self.db_path).close()

        self.token = "test-lte-unify-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get_json(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def _post_action(self, payload):
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.base_url + "/api/action",
            data=body,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def test_contact_api_canonicalizes_lte_track_key_and_matches_canonical_dossier(self):
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        for idx, rsrp in enumerate((-92, -90, -88)):
            ts = float(now - (3 - idx) * 120)
            conn.execute(
                "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
                (ts, "READY", json.dumps([{"pci": 248, "earfcn": 66786, "rsrp": rsrp}])),
            )
            conn.execute(
                "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
                ("c:248", ts, float(rsrp)),
            )
        conn.execute(
            "INSERT INTO sib1 (ts, pci, data) VALUES (?, ?, ?)",
            (float(now - 60), 248, json.dumps({"cell_id": 44123456, "tac": 15432, "mcc": "310", "mnc": "410"})),
        )
        conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("c:248", "Macro B66 sector"))
        conn.execute("INSERT INTO watch (key, ts) VALUES (?, ?)", ("c:248", float(now - 30)))
        conn.commit()
        conn.close()

        from_track = self._get_json("/api/contact?key=L:248:66786")
        from_canonical = self._get_json("/api/contact?key=c:248")

        self.assertEqual(from_track["key"], "c:248")
        self.assertEqual(from_track, from_canonical)
        self.assertIsNotNone(from_track["facts"])
        self.assertEqual(from_track["facts"]["pci"], 248)
        self.assertEqual(from_track["facts"]["earfcn"], 66786)
        self.assertEqual(from_track["facts"]["cell_id"], 44123456)
        self.assertEqual(len(from_track["hist"]), 3)
        self.assertEqual([pt[1] for pt in from_track["hist"]], [-92.0, -90.0, -88.0])
        self.assertEqual(from_track["note"], "Macro B66 sector")
        self.assertTrue(from_track["watch"])
        self.assertGreaterEqual(from_track["active_days_7d"], 1)

    def test_legacy_lte_watch_and_notes_rows_read_normalized_and_cleaned_up_on_write(self):
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        n_samples = max(8, getattr(deck_server, "INSIGHTS_MIN_SAMPLES", 6) + 2)
        for idx in range(n_samples):
            ts = float(now - (n_samples - idx) * 60)
            conn.execute(
                "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
                ("c:248", ts, float(-94 + (idx % 5))),
            )
        # Seed legacy L:<pci>:<earfcn> rows on two carriers for PCI 248
        conn.execute("INSERT INTO watch (key, ts) VALUES (?, ?)", ("L:248:66786", float(now - 200)))
        conn.execute("INSERT INTO watch (key, ts) VALUES (?, ?)", ("L:248:5110", float(now - 100)))
        conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("L:248:66786", "Legacy B66 note"))
        conn.commit()
        conn.close()

        # Lookups via both c:248 and L:248:66786 read legacy state and return canonical key
        d_c = self._get_json("/api/contact?key=c:248")
        d_l = self._get_json("/api/contact?key=L:248:66786")
        self.assertEqual(d_c["key"], "c:248")
        self.assertEqual(d_c, d_l)
        self.assertTrue(d_c["watch"])
        self.assertEqual(d_c["note"], "Legacy B66 note")

        # meta_api() and field_bundle() normalize and deduplicate legacy watch rows to c:248
        meta = self._get_json("/api/meta")
        self.assertEqual(meta["watch"], ["c:248"])
        bundle = deck_server.field_bundle()
        self.assertEqual(bundle["watch"], ["c:248"])

        # insights_bundle() surfaces legacy note under c:248
        ins = deck_server.insights_bundle()
        self.assertIn("c:248", ins["contacts"])
        self.assertEqual(ins["contacts"]["c:248"]["note"], "Legacy B66 note")

        # watch_add via legacy L:248:66786 writes only c:248 and removes legacy L:248:* rows
        self.assertEqual(self._post_action({"action": "watch_add", "key": "L:248:66786"}), {"ok": True})
        with sqlite3.connect(self.db_path) as check:
            watch_keys = [r[0] for r in check.execute("SELECT key FROM watch ORDER BY key")]
        self.assertEqual(watch_keys, ["c:248"])

        # note_set via legacy L:248:66786 writes only c:248 and removes legacy L:248:* rows
        self.assertEqual(
            self._post_action({"action": "note_set", "key": "L:248:66786", "txt": "Unified note"}),
            {"ok": True},
        )
        with sqlite3.connect(self.db_path) as check:
            note_rows = check.execute("SELECT key, txt FROM notes ORDER BY key").fetchall()
        self.assertEqual(note_rows, [("c:248", "Unified note")])

        # Seed another legacy row alongside canonical c:248, then verify watch_del and empty note_set clear all
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("INSERT INTO watch (key, ts) VALUES (?, ?)", ("L:248:5110", float(now)))
            conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("L:248:5110", "Stale B12 note"))
            conn.commit()

        # Canonical c:248 note takes precedence over legacy row on read
        self.assertEqual(self._get_json("/api/contact?key=c:248")["note"], "Unified note")

        self.assertEqual(self._post_action({"action": "watch_del", "key": "L:248:66786"}), {"ok": True})
        self.assertEqual(self._post_action({"action": "note_set", "key": "L:248:66786", "txt": ""}), {"ok": True})
        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(check.execute("SELECT key FROM watch").fetchall(), [])
            self.assertEqual(check.execute("SELECT key FROM notes").fetchall(), [])

    def test_field_bundle_measured_lte_signal_fallback_presence_floor_and_multi_earfcn(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        base_t = now - 600

        # 1. PCI 248 on two carriers (Band 66 EARFCN 66786 and Band 12 EARFCN 5110) with measured RSRP
        # 2. PCI 101 with rsrp=None, rssi=-74 in cells
        # 3. PCI 102 with no signal in cells, but measured rssi_hist under c:102 (-98, -96, -94)
        # 4. PCI 103 presence-only (no signal in cells or rssi_hist) -> minimum-presence floor chr(33) (-110 dBm)
        for idx, (rsrp248, hist102) in enumerate(((-92, -98), (-90, -96), (-88, -94))):
            ts = base_t + idx * 120
            payload = [
                {"pci": 248, "earfcn": 66786, "rsrp": rsrp248},
                {"pci": 248, "earfcn": 5110, "rsrp": rsrp248 - 6},
                {"pci": 101, "earfcn": 1950, "rsrp": None, "rssi": -74},
                {"pci": 102, "earfcn": 900},
                {"pci": 103, "earfcn": 5180},
            ]
            conn.execute("INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)", (ts, "READY", json.dumps(payload)))
            conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("c:102", ts, float(hist102)))
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        by_key = {item["k"]: item for item in bundle["keys"]}

        # Multi-EARFCN PCI 248 stays separate on MHz axis, both sharing ck="c:248"
        self.assertIn("L:248:66786", by_key)
        self.assertIn("L:248:5110", by_key)
        self.assertEqual(by_key["L:248:66786"]["ck"], "c:248")
        self.assertEqual(by_key["L:248:5110"]["ck"], "c:248")
        self.assertAlmostEqual(by_key["L:248:66786"]["mhz"], 2145.0, places=1)
        self.assertAlmostEqual(by_key["L:248:5110"]["mhz"], 739.0, places=1)

        decoded_b66 = [ord(ch) - 143 for ch in by_key["L:248:66786"]["row"] if ch != " "]
        decoded_b12 = [ord(ch) - 143 for ch in by_key["L:248:5110"]["row"] if ch != " "]
        self.assertEqual(decoded_b66, [-92, -90, -88])
        self.assertEqual(decoded_b12, [-98, -96, -94])
        self.assertNotIn(-45, decoded_b66)
        self.assertNotIn(-45, decoded_b12)

        # RSSI fallback when RSRP is None
        self.assertEqual(by_key["L:101:1950"]["ck"], "c:101")
        decoded_101 = [ord(ch) - 143 for ch in by_key["L:101:1950"]["row"] if ch != " "]
        self.assertEqual(decoded_101, [-74, -74, -74])

        # rssi_hist fallback under c:102
        self.assertEqual(by_key["L:102:900"]["ck"], "c:102")
        decoded_102 = [ord(ch) - 143 for ch in by_key["L:102:900"]["row"] if ch != " "]
        self.assertEqual(decoded_102, [-98, -96, -94])

        # Presence-only PCI 103 uses minimum-presence floor chr(33) (-110 dBm), never -45 dBm
        self.assertEqual(by_key["L:103:5180"]["ck"], "c:103")
        raw_103 = [ord(ch) for ch in by_key["L:103:5180"]["row"] if ch != " "]
        self.assertEqual(raw_103, [33, 33, 33])
        self.assertNotIn(ord(chr(-45 + 143)), raw_103)

    @unittest.skipUnless(HAS_PLAYWRIGHT, "playwright not installed")
    def test_playwright_field_waterfall_click_opens_canonical_drawer_and_syncs_watch(self):
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        for idx in range(6):
            ts = float(now - (6 - idx) * 60)
            rsrp = -94 + idx
            conn.execute(
                "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
                (
                    ts,
                    "READY",
                    json.dumps(
                        [
                            {"pci": 248, "earfcn": 66786, "rsrp": rsrp},
                            {"pci": 248, "earfcn": 5110, "rsrp": rsrp - 4},
                        ]
                    ),
                ),
            )
            conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("c:248", ts, float(rsrp)))
        conn.execute(
            "INSERT INTO sib1 (ts, pci, data) VALUES (?, ?, ?)",
            (float(now - 30), 248, json.dumps({"cell_id": 44123456, "tac": 15432, "mcc": "310", "mnc": "410"})),
        )
        conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("L:248:66786", "Legacy waterfall note"))
        conn.commit()
        conn.close()

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=["--no-sandbox"])
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            page = context.new_page()
            try:
                page.goto(f"{self.base_url}/?token={self.token}", wait_until="domcontentloaded")
                page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none';")
                page.evaluate("setView('field');")
                page.wait_for_function("() => window.F && F.keys && F.keys.length === 2", timeout=10000)

                # Verify both per-EARFCN tracks carry canonical ck="c:248"
                tracks = page.evaluate("() => F.keys.map(function(x){return {k:x.k, ck:x.ck, mhz:x.mhz};})")
                self.assertEqual(len(tracks), 2)
                self.assertEqual({t["k"] for t in tracks}, {"L:248:66786", "L:248:5110"})
                self.assertEqual({t["ck"] for t in tracks}, {"c:248"})
                self.assertEqual(page.evaluate("() => F_WATCH_PTS.length"), 0)

                # Click the Band 66 (2145.0 MHz) LTE track on the waterfall canvas
                click_pt = page.evaluate(
                    """() => {
                        var c = document.getElementById('field');
                        var r = c.getBoundingClientRect();
                        var ke = F.keys.filter(function(x){return x.k === 'L:248:66786';})[0];
                        var mi = lastMi(ke.row);
                        return {
                            x: r.left + fX(ke.mhz) * (r.width / FW),
                            y: r.top + fY(mi) * (r.height / FH)
                        };
                    }"""
                )
                page.mouse.click(click_pt["x"], click_pt["y"])
                page.wait_for_function(
                    "() => document.getElementById('drawer').style.display === 'block' && DW && DW.key === 'c:248'",
                    timeout=10000,
                )

                drawer_state = page.evaluate(
                    """() => ({
                        key: DW.key,
                        body: document.getElementById('dwB').textContent,
                        note: document.getElementById('dwN').value,
                        watchBtn: document.getElementById('dwS').textContent,
                        histLen: (DW.hist || []).length
                    })"""
                )
                self.assertEqual(drawer_state["key"], "c:248")
                self.assertIn("44123456", drawer_state["body"])
                self.assertIn("15432", drawer_state["body"])
                self.assertIn("310/410", drawer_state["body"])
                self.assertEqual(drawer_state["note"], "Legacy waterfall note")
                self.assertEqual(drawer_state["watchBtn"], "WATCH *")
                self.assertEqual(drawer_state["histLen"], 6)

                # Toggle WATCH from the drawer -> both Band 12 and Band 66 tracks light up immediately
                page.eval_on_selector("#dwS", "el => el.click()")
                page.wait_for_function(
                    "() => document.getElementById('dwS').textContent === 'UNWATCH' && F_WATCH_PTS.length === 2",
                    timeout=10000,
                )

                # Save updated note from the drawer -> persists only under c:248
                page.fill("#dwN", "Unified PCI 248 dossier")
                page.eval_on_selector("#dwNB", "el => el.click()")
                page.wait_for_timeout(300)

                with sqlite3.connect(self.db_path) as check:
                    watch_rows = [r[0] for r in check.execute("SELECT key FROM watch ORDER BY key")]
                    note_rows = check.execute("SELECT key, txt FROM notes ORDER BY key").fetchall()
                self.assertEqual(watch_rows, ["c:248"])
                self.assertEqual(note_rows, [("c:248", "Unified PCI 248 dossier")])
            finally:
                browser.close()

    @unittest.skipUnless(HAS_PLAYWRIGHT, "playwright not installed")
    def test_playwright_field_multiband_streak_click_preserves_earfcn_facts(self):
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        conn.execute("ALTER TABLE sib1 ADD COLUMN earfcn INT")
        # Older Band 7 carrier (EARFCN 2850, 2630.0 MHz) for PCI 101
        for idx in range(4):
            ts = float(now - (18 - idx) * 60)
            conn.execute(
                "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
                (ts, "READY", json.dumps([{"pci": 101, "earfcn": 2850, "rsrp": -98 + idx}])),
            )
            conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("c:101", ts, float(-98 + idx)))
        conn.execute(
            "INSERT INTO sib1 (ts, pci, earfcn, data) VALUES (?, ?, ?, ?)",
            (
                float(now - 15 * 60),
                101,
                2850,
                json.dumps({"cell_id": 7001, "tac": 701, "mcc": "310", "mnc": "410"}),
            ),
        )
        # Newer Band 3 carrier (EARFCN 1300, 1815.0 MHz) for the same PCI 101
        for idx in range(4):
            ts = float(now - (5 - idx) * 60)
            conn.execute(
                "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
                (ts, "READY", json.dumps([{"pci": 101, "earfcn": 1300, "rsrp": -86 + idx}])),
            )
            conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("c:101", ts, float(-86 + idx)))
        conn.execute(
            "INSERT INTO sib1 (ts, pci, earfcn, data) VALUES (?, ?, ?, ?)",
            (
                float(now - 2 * 60),
                101,
                1300,
                json.dumps({"cell_id": 3001, "tac": 301, "mcc": "310", "mnc": "260"}),
            ),
        )
        conn.commit()
        conn.close()

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=["--no-sandbox"])
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            page = context.new_page()
            try:
                page.goto(f"{self.base_url}/?token={self.token}", wait_until="domcontentloaded")
                page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none';")
                page.evaluate("setView('field');")
                page.wait_for_function("() => window.F && F.keys && F.keys.length === 2", timeout=10000)

                tracks = page.evaluate("() => F.keys.map(function(x){return {k:x.k, ck:x.ck, mhz:x.mhz};})")
                self.assertEqual({t["k"] for t in tracks}, {"L:101:2850", "L:101:1300"})
                self.assertEqual({t["ck"] for t in tracks}, {"c:101"})

                # Click the older Band 7 (2630.0 MHz, EARFCN 2850) LTE streak on the waterfall canvas
                click_pt = page.evaluate(
                    """() => {
                        var c = document.getElementById('field');
                        var r = c.getBoundingClientRect();
                        var ke = F.keys.filter(function(x){return x.k === 'L:101:2850';})[0];
                        var mi = lastMi(ke.row);
                        return {
                            x: r.left + fX(ke.mhz) * (r.width / FW),
                            y: r.top + fY(mi) * (r.height / FH)
                        };
                    }"""
                )
                page.mouse.click(click_pt["x"], click_pt["y"])
                page.wait_for_function(
                    "() => document.getElementById('drawer').style.display === 'block' && DW && DW.key === 'c:101'",
                    timeout=10000,
                )

                drawer_state = page.evaluate(
                    """() => ({
                        drawk: DRAWK,
                        key: DW.key,
                        facts: DW.facts,
                        body: document.getElementById('dwB').textContent,
                        watchBtn: document.getElementById('dwS').textContent
                    })"""
                )
                self.assertEqual(drawer_state["drawk"], "L:101:2850")
                self.assertEqual(drawer_state["key"], "c:101")
                self.assertEqual(drawer_state["facts"]["earfcn"], 2850)
                self.assertAlmostEqual(drawer_state["facts"]["mhz"], 2630.0, places=1)
                self.assertEqual(drawer_state["facts"]["cell_id"], 7001)
                self.assertIn("EARFCN 2850", drawer_state["body"])
                self.assertIn("2630 MHz", drawer_state["body"])
                self.assertIn("7001", drawer_state["body"])
                self.assertIn("310/410", drawer_state["body"])
                self.assertNotIn("EARFCN 1300", drawer_state["body"])
                self.assertNotIn("3001", drawer_state["body"])

                # Triggering WATCH targets canonical c:101, highlights both bands, and refresh preserves Band 7 facts
                page.eval_on_selector("#dwS", "el => el.click()")
                page.wait_for_function(
                    "() => document.getElementById('dwS').textContent === 'UNWATCH' && F_WATCH_PTS.length === 2",
                    timeout=10000,
                )
                page.wait_for_timeout(300)

                refreshed_state = page.evaluate(
                    """() => ({
                        drawk: DRAWK,
                        key: DW.key,
                        earfcn: DW.facts && DW.facts.earfcn,
                        cell_id: DW.facts && DW.facts.cell_id,
                        body: document.getElementById('dwB').textContent
                    })"""
                )
                self.assertEqual(refreshed_state["drawk"], "L:101:2850")
                self.assertEqual(refreshed_state["key"], "c:101")
                self.assertEqual(refreshed_state["earfcn"], 2850)
                self.assertEqual(refreshed_state["cell_id"], 7001)
                self.assertIn("EARFCN 2850", refreshed_state["body"])

                # Saving a note still persists under canonical c:101
                page.fill("#dwN", "Band 7 tapped on multiband PCI 101")
                page.eval_on_selector("#dwNB", "el => el.click()")
                page.wait_for_timeout(300)

                with sqlite3.connect(self.db_path) as check:
                    watch_rows = [r[0] for r in check.execute("SELECT key FROM watch ORDER BY key")]
                    note_rows = check.execute("SELECT key, txt FROM notes ORDER BY key").fetchall()
                self.assertEqual(watch_rows, ["c:101"])
                self.assertEqual(note_rows, [("c:101", "Band 7 tapped on multiband PCI 101")])
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
