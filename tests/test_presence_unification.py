#!/usr/bin/env python3
"""Unit and Playwright regression tests for unified Presence sorting, live ages, and note persistence."""

import http.server
import json
import os
import re
import shutil
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DECK_DIR, **kwargs)

    def log_message(self, format, *args):
        pass


class _ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


def _init_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.commit()
    conn.close()


class TestPresenceBackend(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_pres_uni_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_db(self.db_path)
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = "test-secret-token"

    def tearDown(self):
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_insights_bundle_includes_last_epoch_and_last_ago(self):
        now = time.time()
        last_ts = now - 75.5
        conn = sqlite3.connect(self.db_path)
        for idx in range(5):
            ts = last_ts - (4 - idx) * 30
            conn.execute(
                "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
                ("w:aa:bb:cc:dd:ee:01", ts, -52.0 - idx),
            )
        conn.execute(
            "INSERT INTO wifi VALUES (?, ?, 6, 2437, -52, 'WPA2', 'Vendor', ?, ?)",
            ("aa:bb:cc:dd:ee:01", "GateAP", now - 600, last_ts),
        )
        conn.commit()
        conn.close()

        bundle = deck_server.insights_bundle()
        contact = bundle["contacts"]["w:aa:bb:cc:dd:ee:01"]
        self.assertIn("last", contact)
        self.assertIn("last_ago", contact)
        self.assertAlmostEqual(contact["last"], last_ts, places=3)
        self.assertGreaterEqual(contact["last_ago"], 74)
        self.assertLessEqual(contact["last_ago"], 80)

    def test_note_set_trims_and_deletes_whitespace_only_notes(self):
        key = "w:aa:bb:cc:dd:ee:01"
        res1 = deck_server.do_action(
            {"action": "note_set", "key": key, "txt": "  North Gate  \n"},
            auth_token="test-secret-token",
        )
        self.assertEqual(res1, {"ok": True})
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT txt FROM notes WHERE key=?", (key,)).fetchone()
        self.assertEqual(row, ("North Gate",))

        res2 = deck_server.do_action(
            {"action": "note_set", "key": key, "txt": "   \t  "},
            auth_token="test-secret-token",
        )
        self.assertEqual(res2, {"ok": True})
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT txt FROM notes WHERE key=?", (key,)).fetchone()
        self.assertIsNone(row)

        # Also verify empty string and None delete rows cleanly
        deck_server.do_action(
            {"action": "note_set", "key": key, "txt": "Temp"},
            auth_token="test-secret-token",
        )
        res3 = deck_server.do_action(
            {"action": "note_set", "key": key, "txt": None},
            auth_token="test-secret-token",
        )
        self.assertEqual(res3, {"ok": True})
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT txt FROM notes WHERE key=?", (key,)).fetchone()
        self.assertIsNone(row)


class TestPresenceFrontendPlaywright(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = _ReusableTCPServer(("127.0.0.1", 0), _QuietHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )

    @classmethod
    def tearDownClass(cls):
        try:
            cls.browser.close()
        finally:
            cls.pw.stop()
            cls.httpd.shutdown()
            cls.httpd.server_close()

    def _new_page(self, insights_fn=None, action_fn=None, contact_fn=None, init_script=None):
        context = self.browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.add_init_script(
            """
            window.WebSocket = function() {
                this.readyState = 1;
                this.close = function() {};
                this.send = function() {};
            };
            """
        )
        if init_script:
            page.add_init_script(init_script)

        def handle_api(route):
            url = route.request.url
            if "/api/action" in url and action_fn:
                status, body = action_fn(route.request)
                route.fulfill(status=status, content_type="application/json", body=json.dumps(body))
                return
            if "/api/contact" in url and contact_fn:
                body = contact_fn(route.request)
            elif "/api/insights" in url:
                body = insights_fn() if insights_fn else {"now": time.time(), "contacts": {}, "arrivals": [], "approaching": [], "receding": []}
            elif "/api/stage2" in url:
                body = {"state": {}, "watchdog": {"alerts": []}, "wifi": [], "ring": []}
            elif "/api/meta" in url:
                body = {"watch": [], "occ": {}, "presence_1h": 0}
            elif "/api/hists" in url or "/api/hist" in url:
                body = {}
            elif "/api/estate" in url:
                body = {"battery_pct": 90, "usb_online": "1", "daemons_up": 4, "daemons_total": 4, "rfdb_bytes": 1024, "alerts_n": 0}
            else:
                body = {}
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        page.route("**/api/**", handle_api)
        page.goto(f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded")
        page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none';")
        return context, page, page_errors

    def test_es5_syntax_and_full_script_parse(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        m_age = re.search(r"var HERE_THRESHOLD_S=120;[\s\S]*?\nfunction ago\(", html)
        m_pres = re.search(r"function loadPres\(\)\{[\s\S]*?\n// ================= W4", html)
        self.assertIsNotNone(m_age, "Missing HERE_THRESHOLD_S / contactAgeSec block")
        self.assertIsNotNone(m_pres, "Missing loadPres block")
        for label, snippet in [("age", m_age.group(0)), ("loadPres", m_pres.group(0))]:
            self.assertNotIn("=>", snippet, f"{label} uses arrow function")
            self.assertNotRegex(snippet, r"\b(let|const)\b", f"{label} uses let/const")
            self.assertNotIn("`", snippet, f"{label} uses template literal")

        scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, re.S)
        for idx, script in enumerate(scripts):
            if not script.strip():
                continue
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
                tf.write(script)
                tf_path = tf.name
            try:
                proc = subprocess.run(["node", "--check", tf_path], capture_output=True, text=True, check=False)
                self.assertEqual(proc.returncode, 0, f"Script #{idx} failed node --check:\n{proc.stderr}")
            finally:
                os.unlink(tf_path)

    def test_25_active_contacts_descending_sort_and_shared_120s_threshold(self):
        now = time.time()
        contacts = {}
        # 25 active contacts with close dBm from -35 (strongest) down to -59 (weakest), inserted in scrambled order
        for idx in range(25):
            rssi = -59 + idx
            key = f"w:aa:bb:cc:00:00:{idx:02x}"
            contacts[key] = {
                "n": 50 + idx,
                "last": now - 20,
                "last_ago": 20,
                "close": rssi,
                "close_ago": 20,
                "slope": 0.0,
                "dwell_h": 2,
                "note": "",
                "labeled": False,
                "label": f"AP_{abs(rssi)}",
            }
        # Boundary contacts: 105s (<= 120 -> HERE) and 135s (> 120 -> 2m)
        contacts["w:bb:00:00:00:01:05"] = {
            "n": 100,
            "last": now - 105,
            "last_ago": 105,
            "close": -75,
            "close_ago": 105,
            "slope": 0.0,
            "dwell_h": 1,
            "note": "",
            "labeled": False,
            "label": "BOUNDARY_105S",
        }
        contacts["w:bb:00:00:00:01:35"] = {
            "n": 99,
            "last": now - 135,
            "last_ago": 135,
            "close": -40,
            "close_ago": 135,
            "slope": 0.0,
            "dwell_h": 1,
            "note": "",
            "labeled": False,
            "label": "BOUNDARY_135S",
        }

        payload = {"now": now, "contacts": contacts, "arrivals": [], "approaching": [], "receding": []}
        context, page, errors = self._new_page(insights_fn=lambda: payload)
        try:
            page.evaluate("setView('pres');")
            page.wait_for_function("document.querySelectorAll('#presNow .chip').length === 20")

            chips = page.eval_on_selector_all("#presNow .chip", "els => els.map(e => e.textContent)")
            self.assertEqual(len(chips), 20)
            dbms = [int(re.search(r"(-?\d+)\s*dBm", c).group(1)) for c in chips]
            self.assertEqual(dbms, list(range(-35, -55, -1)))

            grid_rows = page.eval_on_selector_all(
                "#presGrid .prow",
                "els => els.map(e => ({ label: e.querySelector('.pl').textContent, pt: e.querySelector('.pt').textContent.trim() }))",
            )
            by_label = {r["label"]: r["pt"] for r in grid_rows}
            self.assertEqual(by_label["BOUNDARY_105S"], "HERE")
            self.assertEqual(by_label["BOUNDARY_135S"], "2m")

            ledger_html = page.inner_html("#presLedger")
            # 25 active + BOUNDARY_105S = 26 HERE NOW (BOUNDARY_135S is not HERE)
            self.assertIn("HERE NOW <b>26</b>", ledger_html)
            self.assertIn("BOUNDARY_135S", ledger_html)
            self.assertIn("last 2m", ledger_html)
            self.assertEqual(errors, [])
        finally:
            context.close()

    def test_cached_ins_ages_advance_300s_and_setview_pres_syncs_ledger_immediately(self):
        now = time.time()
        five_min_ago = now - 300
        cached_ins = {
            "now": five_min_ago,
            "contacts": {
                "w:cc:00:00:00:00:01": {
                    "n": 30,
                    "last": five_min_ago - 30,
                    "last_ago": 30,
                    "close": -50,
                    "slope": 0.0,
                    "dwell_h": 1,
                    "note": "",
                    "labeled": False,
                    "label": "WITH_LAST",
                },
                "w:cc:00:00:00:00:02": {
                    "n": 25,
                    "last_ago": 30,
                    "close": -55,
                    "slope": 0.0,
                    "dwell_h": 1,
                    "note": "",
                    "labeled": False,
                    "label": "LEGACY_NO_LAST",
                },
                "w:cc:00:00:00:00:03": {
                    "n": 20,
                    "last": now + 15,  # future clock skew -> clamped at 0
                    "last_ago": -10,
                    "close": -48,
                    "slope": 0.0,
                    "dwell_h": 1,
                    "note": "",
                    "labeled": False,
                    "label": "SKEW_CLAMPED",
                },
            },
            "arrivals": [],
            "approaching": [],
            "receding": [],
        }

        context, page, errors = self._new_page()
        try:
            # Seed localStorage cache and verify loadCache + setView('pres')
            res = page.evaluate(
                """(cachedIns) => {
                    localStorage.setItem('deck_swr_v1', JSON.stringify({ M: { state: {}, watchdog: { alerts: [] }, wifi: [] }, ts: Date.now() - 300000 }));
                    localStorage.setItem('deck_swr_ins_v1', JSON.stringify(cachedIns));
                    loadCache();
                    // Simulate presLedger having been drawn 1 second ago (within 60s staleness gate)
                    _LAST_FETCH.presLedger = Date.now();
                    _LAST_FETCH.ins = Date.now();
                    $('presLedger').innerHTML = 'STALE_LEDGER_CONTENT';
                    setView('pres');
                    return {
                        ageWithLast: contactAgeSec(INS.contacts['w:cc:00:00:00:00:01']),
                        ageLegacy: contactAgeSec(INS.contacts['w:cc:00:00:00:00:02']),
                        ageSkew: contactAgeSec(INS.contacts['w:cc:00:00:00:00:03']),
                        gridHtml: $('presGrid').innerHTML,
                        ledgerHtml: $('presLedger').innerHTML,
                        nowHtml: $('presNow').innerHTML
                    };
                }""",
                cached_ins,
            )
            # 30s + 300s elapsed = ~330s -> 6m (fmtDur(330) = Math.round(330/60) + "m" = "6m")
            self.assertGreaterEqual(res["ageWithLast"], 328)
            self.assertLessEqual(res["ageWithLast"], 335)
            self.assertGreaterEqual(res["ageLegacy"], 328)
            self.assertLessEqual(res["ageLegacy"], 335)
            self.assertEqual(res["ageSkew"], 0)

            # Ledger must have updated immediately despite _LAST_FETCH.presLedger being fresh
            self.assertNotIn("STALE_LEDGER_CONTENT", res["ledgerHtml"])
            self.assertIn("HERE NOW <b>1</b>", res["ledgerHtml"])
            self.assertIn("last 6m", res["ledgerHtml"])
            self.assertIn("SKEW_CLAMPED", res["nowHtml"])
            self.assertNotIn("WITH_LAST", res["nowHtml"])
            self.assertNotIn("LEGACY_NO_LAST", res["nowHtml"])
            self.assertEqual(errors, [])
        finally:
            context.close()

    def test_note_set_errors_show_toast_and_success_trims_and_refreshes_presence(self):
        now = time.time()
        state = {"mode": "http500", "label": "OrigSSID", "note": "", "labeled": False, "last_body": None}

        def insights_fn():
            return {
                "now": now,
                "contacts": {
                    "w:dd:00:00:00:00:01": {
                        "n": 40,
                        "last": now - 10,
                        "last_ago": 10,
                        "close": -42,
                        "slope": 0.0,
                        "dwell_h": 1,
                        "note": state["note"],
                        "labeled": state["labeled"],
                        "label": state["label"],
                    }
                },
                "arrivals": [],
                "approaching": [],
                "receding": [],
            }

        def contact_fn(req):
            return {
                "key": "w:dd:00:00:00:00:01",
                "facts": {"ssid": "OrigSSID"},
                "note": state["note"],
                "watch": False,
                "hist": [],
            }

        def action_fn(req):
            body = json.loads(req.post_data or "{}")
            state["last_body"] = body
            if state["mode"] == "http500":
                return 500, {"ok": False, "err": "db busy"}
            if state["mode"] == "ok_false":
                return 200, {"ok": False, "err": "unauthorized"}
            txt = (body.get("txt") or "").strip()
            state["note"] = txt
            state["labeled"] = bool(txt)
            state["label"] = txt or "OrigSSID"
            return 200, {"ok": True}

        context, page, errors = self._new_page(
            insights_fn=insights_fn, action_fn=action_fn, contact_fn=contact_fn
        )
        try:
            page.evaluate("setView('pres');")
            page.wait_for_function("document.querySelector('#presNow').textContent.indexOf('OrigSSID') !== -1")

            # Open drawer for the contact
            page.click("#presNow .chip")
            page.wait_for_function("document.querySelector('#drawer').style.display === 'block'")

            # 1. HTTP 500 -> error toast, NOT 'note saved'
            page.fill("#dwN", "  Lobby AP  ")
            page.click("#dwNB")
            page.wait_for_function("document.querySelector('#toast').textContent.indexOf('Failed') !== -1")
            toast_500 = page.text_content("#toast")
            self.assertNotEqual(toast_500, "note saved")
            self.assertIn("db busy", toast_500)
            self.assertEqual(state["last_body"]["txt"], "Lobby AP")

            # 2. HTTP 200 {ok: false} -> error toast, NOT 'note saved'
            state["mode"] = "ok_false"
            page.click("#dwNB")
            page.wait_for_function("document.querySelector('#toast').textContent.indexOf('unauthorized') !== -1")
            toast_false = page.text_content("#toast")
            self.assertNotEqual(toast_false, "note saved")
            self.assertIn("unauthorized", toast_false)

            # 3. Success -> 'note saved', fetchINS() refreshes presNow, presGrid, presLedger
            state["mode"] = "ok"
            page.fill("#dwN", "  Lobby AP  ")
            page.click("#dwNB")
            page.wait_for_function("document.querySelector('#presNow').textContent.indexOf('Lobby AP') !== -1")
            self.assertEqual(page.text_content("#toast"), "note saved")
            self.assertEqual(page.input_value("#dwN"), "Lobby AP")
            self.assertIn("Lobby AP", page.text_content("#presNow"))
            self.assertIn("Lobby AP", page.text_content("#presGrid"))
            self.assertIn("Lobby AP", page.text_content("#presLedger"))
            self.assertEqual(errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
