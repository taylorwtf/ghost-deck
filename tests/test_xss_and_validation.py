#!/usr/bin/env python3
"""Regression tests for DOM XSS escaping, quote escaping, and server input validation."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except Exception:
    HAS_PLAYWRIGHT = False


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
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
    conn.close()


class TestServerValidation(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_xss_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.deck_tmp = os.path.join(self.tmpdir, "deck")
        os.makedirs(os.path.join(self.deck_tmp, "assets"), exist_ok=True)
        shutil.copy2(os.path.join(DECK_DIR, "index.html"), os.path.join(self.deck_tmp, "index.html"))
        for fn in os.listdir(os.path.join(DECK_DIR, "assets")):
            src = os.path.join(DECK_DIR, "assets", fn)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(self.deck_tmp, "assets", fn))
        fonts_src = os.path.join(DECK_DIR, "fonts")
        if os.path.isdir(fonts_src):
            shutil.copytree(fonts_src, os.path.join(self.deck_tmp, "fonts"))

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        self.acks_file = os.path.join(self.tmpdir, "acks.json")
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "xss-test-token-0123456789abcdef0123456789"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_deck_dir = deck_server.DECK_DIR
        self._orig_rfdb = deck_server.RFDB
        self._orig_ring = deck_server.RING_DIR
        self._orig_acks = deck_server.ACKS_FILE
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        deck_server.DECK_DIR = self.deck_tmp
        deck_server.RFDB = self.db_path
        deck_server.RING_DIR = self.ring_dir
        deck_server.ACKS_FILE = self.acks_file
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.DECK_DIR = self._orig_deck_dir
        deck_server.RFDB = self._orig_rfdb
        deck_server.RING_DIR = self._orig_ring
        deck_server.ACKS_FILE = self._orig_acks
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _auth_headers(self):
        return {
            "Authorization": f"Bearer {self.token}",
            "Origin": self.base_url,
            "Content-Type": "application/json",
        }

    def _post(self, path, body):
        req = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(body).encode("utf-8"),
            headers=self._auth_headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_ack_accepts_only_known_states(self):
        code, data = self._post("/api/ack", {"id": "2026-01-01T00:00:00Z|RULE1", "state": "ACK"})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])

        code, data = self._post("/api/ack", {"id": "2026-01-01T00:00:00Z|RULE2", "state": "DIS"})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])

        for bad_state in [
            '<b data-marker="ack-bold">marker</b>',
            "ack",
            "CUSTOM",
            "",
            123,
            None,
        ]:
            code, data = self._post("/api/ack", {"id": "2026-01-01T00:00:00Z|BAD", "state": bad_state})
            self.assertEqual(code, 400, f"Expected 400 for state={bad_state!r}, got {code}")
            self.assertFalse(data["ok"])

        saved = json.loads(open(self.acks_file, encoding="utf-8").read())
        self.assertNotIn("2026-01-01T00:00:00Z|BAD", saved)

    def test_operator_select_validates_asset_paths(self):
        code, data = self._post(
            "/api/operator/select",
            {"name": "RECON01", "portrait": "/assets/operator_hud.png", "video": "/assets/operator_splash.mp4"},
        )
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])

        # Empty video is allowed for static portrait operators
        code, data = self._post(
            "/api/operator/select",
            {"name": "RIG02", "portrait": "/assets/operator_rig.png", "video": ""},
        )
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])

        bad_paths = [
            "javascript:alert(1)",
            "https://evil.example/x.png",
            "data:image/svg+xml,<svg/>",
            "/assets/../etc/passwd",
            "/assets/sub/dir.png",
            "assets/operator_hud.png",
            "/assets/bad\"quote.png",
            "/assets/bad?q=1",
        ]
        for bad in bad_paths:
            code, data = self._post("/api/operator/select", {"portrait": bad})
            self.assertEqual(code, 400, f"Expected 400 for portrait={bad!r}, got {code}")
            self.assertFalse(data["ok"])

            code, data = self._post("/api/operator/select", {"video": bad})
            self.assertEqual(code, 400, f"Expected 400 for video={bad!r}, got {code}")
            self.assertFalse(data["ok"])

    @unittest.skipUnless(HAS_PLAYWRIGHT, "playwright not installed")
    def test_dom_escaping_and_url_validation_in_chromium(self):
        inert_bold_ack = '<b data-marker="ack-bold">marker</b>'
        atlas_bold = '<b data-marker="atlas-bold">AA:BB:CC</b>'
        rule_with_quote = 'TEST_RULE" data-marker="quote-check'
        alert_ts = "2026-12-16T22:00:00Z"
        aid_quote = f"{alert_ts}|{rule_with_quote}"

        # 1. Verify server rejects invalid ack via POST /api/ack
        code, _ = self._post("/api/ack", {"id": aid_quote, "state": inert_bold_ack})
        self.assertEqual(code, 400)

        # 2. Pre-seed acks.json directly on disk to verify client-side DOM escaping independently
        with open(self.acks_file, "w", encoding="utf-8") as fh:
            json.dump({aid_quote: inert_bold_ack}, fh)

        # 3. Seed wifi + ring_manifest + cells in RFDB with HTML/quote markers
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (atlas_bold, "TestNet", 6, 2437, -55, "WPA2", "TestVendor", now - 600, now),
        )
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("11:22:33:44:55:66", "?", 36, 5180, -68, "WPA2", "HiddenVendor", now - 300, now),
        )
        conn.execute(
            "INSERT INTO ring_manifest (path, size, sha, ts) VALUES (?, ?, ?, ?)",
            ('cap" data-marker="vault-name.pcap', 4096, 'deadbeef" data-marker="vault-sha', now),
        )
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (now, '<b data-marker="lte-sim">ABSENT</b>', json.dumps([{"pci": '<b data-marker="lte-pci">42</b>', "earfcn": 1000}])),
        )
        conn.commit()
        conn.close()

        with sync_playwright() as p:
            browser = p.chromium.launch(
                executable_path="/usr/bin/google-chrome",
                headless=True,
                args=["--no-sandbox", "--disable-gpu"],
            )
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(f"{self.base_url}/index.html", wait_until="domcontentloaded")

            # Dismiss boot splash if present
            page.evaluate("""() => {
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
            }""")

            # Inject telemetry payload & trigger all rendering functions
            page.evaluate(
                """([alertTs, ruleWithQuote, inertBoldAck, atlasBold]) => {
                    window.ACKS = {};
                    window.ACKS[alertTs + '|' + ruleWithQuote] = inertBoldAck;
                    window.M = {
                        state: {
                            lte: 'LIVE',
                            wifi: 'LIVE',
                            ble: 'STANDBY',
                            gnss: 'STANDBY',
                            rtl_sdr: 'STANDBY',
                            lte_diag_bytes: 20480,
                            wifi_networks: 2,
                            lte_cells: [{
                                pci: '<b data-marker="lte-cell">7</b>',
                                earfcn: 1000,
                                rsrp: -85,
                                mib: {dl_bw: '<b data-marker="mib-bw">20MHz</b>', phich: '1/6', sched_br: '0', part_earfcn: '0'},
                                src: 'diag'
                            }]
                        },
                        watchdog: {
                            rules_active: ['RULE_A'],
                            alerts: [{
                                ts: alertTs,
                                sev: 'HIGH" data-marker="sev-breakout',
                                rule: ruleWithQuote,
                                data: '<b data-marker="alr-data">payload</b>'
                            }]
                        },
                        wifi: [
                            {bssid: atlasBold, ssid: 'TestNet', chan: 6, mhz: 2437, rssi: -55, cipher: 'WPA2', first: Date.now()/1000 - 600, last: Date.now()/1000},
                            {bssid: '11:22:33:44:55:66', ssid: '?', chan: 36, mhz: 5180, rssi: -68, cipher: 'WPA2', first: Date.now()/1000 - 300, last: Date.now()/1000}
                        ],
                        ring: [{name: 'ring1.pcap', size: 1048576}],
                        phy: {last_rssi: -72, vals: [-75, -72]}
                    };
                    window.HISTS = {};
                    window.HISTS['w:' + atlasBold + '" data-marker="sig-opt'] = [[Date.now()/1000 - 60, -60], [Date.now()/1000, -55]];
                    window.INS = {
                        arrivals: [],
                        approaching: [],
                        receding: [],
                        contacts: {}
                    };
                    window.INS.contacts['w:' + atlasBold + '" data-marker="pres-k'] = {
                        label: 'Target',
                        close: '<b data-marker="pres-close">-50</b>',
                        last_ago: 10,
                        dwell_h: '<b data-marker="pres-dwell">1.2</b>',
                        slope: 0.5,
                        n: 5
                    };
                    window.FXLOADED = true;
                    window.FXEXPORTS = [{dir: '2026-12-16', tables: {'<b data-marker="fx-tab">wifi</b>': ['<b data-marker="fx-cnt">12</b>']}}];
                    render();
                    drawFP();
                    drawLTETruth();
                    drawVault();
                    drawSigLab(true);
                    palList('');
                    loadPres();
                }""",
                [alert_ts, rule_with_quote, inert_bold_ack, atlas_bold],
            )

            # Wait for async drawFP / drawLTETruth / drawVault fetches to finish
            page.wait_for_function("() => document.querySelectorAll('#fpGrid .fp-card').length > 0", timeout=5000)
            page.wait_for_function("() => document.querySelectorAll('#vaultRows .alr-act').length > 0", timeout=5000)
            page.wait_for_function("() => document.getElementById('lteTruthKv').textContent.indexOf('ABSENT') >= 0", timeout=5000)

            # Key verification checks from task spec
            self.assertEqual(page.locator('#alrBox .alr-state b[data-marker="ack-bold"]').count(), 0)
            self.assertEqual(page.locator('#fpGrid .fp-mac b[data-marker="atlas-bold"]').count(), 0)
            self.assertEqual(page.locator('#alrBox .alr-act[data-marker="quote-check"]').count(), 0)

            # Verify literal text rendering
            self.assertIn(inert_bold_ack, page.locator("#alrBox .alr-state").first.inner_text())
            self.assertIn(atlas_bold, page.locator("#fpGrid .fp-mac").first.inner_text())

            # Verify data-id attribute round-trips accurately via getAttribute
            roundtrip_id = page.locator("#alrBox .alr-act").first.get_attribute("data-id")
            self.assertEqual(roundtrip_id, aid_quote)

            # Verify CSS class allowlist on a.sev
            alr_cls = page.locator("#alrBox .alr").first.get_attribute("class")
            self.assertIn("sev-OTHER", alr_cls)
            self.assertEqual(page.locator('#alrBox .alr[data-marker="sev-breakout"]').count(), 0)
            self.assertEqual(page.locator('#alertRows .alr[data-marker="sev-breakout"]').count(), 0)

            # Verify <hidden> SSID styling is preserved
            self.assertGreaterEqual(page.locator("#cb .hidden-ssid").count(), 1)
            self.assertEqual(page.locator("#cb .hidden-ssid").first.inner_text(), "<hidden>")

            # Verify no injected markers in other views/sinks
            for selector in [
                '#lteCells b[data-marker="lte-cell"]',
                '#lteCells b[data-marker="mib-bw"]',
                '#lteTruthKv b[data-marker="lte-sim"]',
                '#lteTruthKv b[data-marker="lte-pci"]',
                '#vaultRows [data-marker="vault-name.pcap"]',
                '#vaultRows [data-marker="vault-sha"]',
                '#sigSel option[data-marker="sig-opt"]',
                '#exportsList b[data-marker="fx-tab"]',
                '#exportsList b[data-marker="fx-cnt"]',
                '#presNow [data-marker="pres-k"]',
                '#presNow b[data-marker="pres-close"]',
                '#presGrid [data-marker="pres-k"]',
                '#presGrid b[data-marker="pres-dwell"]',
                '#palL [data-marker="atlas-bold"]',
            ]:
                self.assertEqual(page.locator(selector).count(), 0, f"Unexpected marker element for {selector}")

            # Verify vault data-vname / data-vsha round-trip via getAttribute
            v_act = page.locator("#vaultRows .alr-act").first
            self.assertEqual(v_act.get_attribute("data-vname"), 'cap" data-marker="vault-name.pcap')
            self.assertEqual(v_act.get_attribute("data-vsha"), 'deadbeef" data-marker="vault-sha')

            # Verify safeAssetUrl helper directly
            url_checks = page.evaluate("""() => ({
                goodPng: safeAssetUrl('/assets/operator_hud.png'),
                goodMp4: safeAssetUrl('/assets/operator_splash.mp4'),
                badJs: safeAssetUrl('javascript:alert(1)'),
                badHttp: safeAssetUrl('https://evil.example/x.png'),
                badTrav: safeAssetUrl('/assets/../etc/passwd'),
                badData: safeAssetUrl('data:image/png;base64,AAAA'),
                badSub: safeAssetUrl('/assets/sub/x.png')
            })""")
            self.assertEqual(url_checks["goodPng"], "/assets/operator_hud.png")
            self.assertEqual(url_checks["goodMp4"], "/assets/operator_splash.mp4")
            self.assertEqual(url_checks["badJs"], "")
            self.assertEqual(url_checks["badHttp"], "")
            self.assertEqual(url_checks["badTrav"], "")
            self.assertEqual(url_checks["badData"], "")
            self.assertEqual(url_checks["badSub"], "")

            screenshot_path = os.environ.get("GHOST_DECK_SCREENSHOT")
            if screenshot_path:
                page.screenshot(path=screenshot_path, full_page=False)

            browser.close()


if __name__ == "__main__":
    unittest.main()
