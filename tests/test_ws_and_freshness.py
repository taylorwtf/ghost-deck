#!/usr/bin/env python3
"""Regression tests for RFC 6455 WebSocket opcode handling and collector freshness."""

import base64
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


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


def _build_client_frame(opcode, payload=b"", mask_key=b"\x37\xfa\x21\x3d"):
    """Build a masked RFC 6455 client frame."""
    b0 = 0x80 | (opcode & 0x0f)
    n = len(payload)
    if n < 126:
        hdr = bytes([b0, 0x80 | n])
    elif n < 65536:
        hdr = bytes([b0, 0x80 | 126]) + n.to_bytes(2, "big")
    else:
        hdr = bytes([b0, 0x80 | 127]) + n.to_bytes(8, "big")
    masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    return hdr + mask_key + masked


def _recv_exact(sock, buf, n):
    while len(buf) < n:
        chunk = sock.recv(4096)
        if not chunk:
            raise EOFError("socket closed before frame completed")
        buf.extend(chunk)
    out = bytes(buf[:n])
    del buf[:n]
    return out


def _read_server_frame(sock, buf):
    """Read one unmasked RFC 6455 server frame -> (opcode, payload)."""
    hdr = _recv_exact(sock, buf, 2)
    opcode = hdr[0] & 0x0f
    plen = hdr[1] & 0x7f
    if plen == 126:
        plen = int.from_bytes(_recv_exact(sock, buf, 2), "big")
    elif plen == 127:
        plen = int.from_bytes(_recv_exact(sock, buf, 8), "big")
    payload = _recv_exact(sock, buf, plen)
    return opcode, payload


class TestWebSocketOpcodesAndFreshness(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_ws_test_")
        self.sent_dir = os.path.join(self.tmpdir, "edge-core")
        os.makedirs(self.sent_dir, exist_ok=True)
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        self.acks_file = os.path.join(self.tmpdir, "acks.json")
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "ws-test-token-0123456789abcdef"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_sent = deck_server.SENT
        self._orig_rfdb = deck_server.RFDB
        self._orig_ring = deck_server.RING_DIR
        self._orig_acks = deck_server.ACKS_FILE
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        deck_server.SENT = self.sent_dir
        deck_server.RFDB = self.db_path
        deck_server.RING_DIR = self.ring_dir
        deck_server.ACKS_FILE = self.acks_file
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.SENT = self._orig_sent
        deck_server.RFDB = self._orig_rfdb
        deck_server.RING_DIR = self._orig_ring
        deck_server.ACKS_FILE = self._orig_acks
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _ws_connect(self):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        sock.settimeout(4.0)
        ws_key = base64.b64encode(b"0123456789abcdef").decode("ascii")
        req = (
            f"GET /ws?token={self.token} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            f"Origin: http://127.0.0.1:{self.port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise EOFError("closed during handshake")
            buf.extend(chunk)
        sep = buf.index(b"\r\n\r\n") + 4
        hdr = bytes(buf[:sep])
        del buf[:sep]
        self.assertIn(b"101", hdr.splitlines()[0], hdr)
        return sock, buf

    def _read_next_non_text_or_specific(self, sock, buf, expected_opcode, max_frames=5):
        for _ in range(max_frames):
            op, payload = _read_server_frame(sock, buf)
            if op == expected_opcode:
                return op, payload
        self.fail(f"Did not receive expected opcode 0x{expected_opcode:x} within {max_frames} frames")

    def test_ws_masked_text_frames_8_24_40_stay_open(self):
        """8-byte, 24-byte, and 40-byte masked Text frames must not drop the WS connection."""
        sock, buf = self._ws_connect()
        try:
            op, first_msg = _read_server_frame(sock, buf)
            self.assertEqual(op, 0x1)
            self.assertIn("ts", json.loads(first_msg.decode("utf-8")))

            for size in (8, 24, 40):
                payload = (b"A" * size)
                frame = _build_client_frame(0x1, payload)
                # Confirm byte 1 low nibble is 8 (the old buggy condition)
                self.assertEqual(frame[1] & 0x0f, 8)
                sock.sendall(frame)

            # Verify connection is still alive by sending a Ping and receiving Pong
            ping_payload = b"still-open"
            sock.sendall(_build_client_frame(0x9, ping_payload))
            op, pong_payload = self._read_next_non_text_or_specific(sock, buf, 0xA)
            self.assertEqual(op, 0xA)
            self.assertEqual(pong_payload, ping_payload)
        finally:
            sock.close()

    def test_ws_ping_unmasks_payload_and_replies_pong(self):
        """Ping frames (including fragmented reads) must reply with Pong containing unmasked payload."""
        sock, buf = self._ws_connect()
        try:
            op, _ = _read_server_frame(sock, buf)
            self.assertEqual(op, 0x1)

            # Single-write Ping with non-zero mask
            ping_data = b"rf-deck-ping-42"
            sock.sendall(_build_client_frame(0x9, ping_data, mask_key=b"\xab\xcd\xef\x12"))
            op, pong_data = self._read_next_non_text_or_specific(sock, buf, 0xA)
            self.assertEqual(op, 0xA)
            self.assertEqual(pong_data, ping_data)

            # Fragmented Ping delivered in small chunks
            frag_data = b"split-ping"
            frag_frame = _build_client_frame(0x9, frag_data, mask_key=b"\x11\x22\x33\x44")
            sock.sendall(frag_frame[:1])
            time.sleep(0.03)
            sock.sendall(frag_frame[1:5])
            time.sleep(0.03)
            sock.sendall(frag_frame[5:])

            op, pong_data2 = self._read_next_non_text_or_specific(sock, buf, 0xA)
            self.assertEqual(op, 0xA)
            self.assertEqual(pong_data2, frag_data)
        finally:
            sock.close()

    def test_ws_close_frame_replies_close_and_terminates(self):
        """Close frame (opcode 0x8) must reply with Close frame and close the connection."""
        sock, buf = self._ws_connect()
        try:
            op, _ = _read_server_frame(sock, buf)
            self.assertEqual(op, 0x1)

            close_payload = b"\x03\xe8normal-close"
            sock.sendall(_build_client_frame(0x8, close_payload))
            op, reply_payload = self._read_next_non_text_or_specific(sock, buf, 0x8)
            self.assertEqual(op, 0x8)
            self.assertEqual(reply_payload, b"\x03\xe8")

            # Server should close the socket cleanly after replying
            trailing = sock.recv(1024)
            self.assertEqual(trailing, b"")
        finally:
            sock.close()

    def test_ws_fragmented_close_frame(self):
        """Fragmented Close frame must still be parsed, echoed, and closed cleanly."""
        sock, buf = self._ws_connect()
        try:
            op, _ = _read_server_frame(sock, buf)
            self.assertEqual(op, 0x1)

            frame = _build_client_frame(0x8, b"\x03\xe8")
            for idx in range(len(frame)):
                sock.sendall(frame[idx:idx + 1])
                time.sleep(0.01)

            op, reply_payload = self._read_next_non_text_or_specific(sock, buf, 0x8)
            self.assertEqual(op, 0x8)
            self.assertEqual(reply_payload, b"\x03\xe8")
            self.assertEqual(sock.recv(1024), b"")
        finally:
            sock.close()

    def test_s2_bundle_fresh_state(self):
        state_path = os.path.join(self.sent_dir, "deck_state.json")
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": time.strftime("%FT%T%z"), "wifi": "LIVE", "lte": "DIAG_LIVE_VIA_USB"}, fh)

        bundle = deck_server.s2_bundle()
        self.assertIsInstance(bundle["state"], dict)
        self.assertIsNotNone(bundle["state_age_s"])
        self.assertGreaterEqual(bundle["state_age_s"], 0.0)
        self.assertLessEqual(bundle["state_age_s"], 5.0)
        self.assertFalse(bundle["collector_stale"])

    def test_s2_bundle_stale_state(self):
        state_path = os.path.join(self.sent_dir, "deck_state.json")
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump({"ts": "2020-01-01T00:00:00+0000", "wifi": "LIVE", "lte": "LIVE"}, fh)
        old_mtime = time.time() - 125.0
        os.utime(state_path, (old_mtime, old_mtime))

        bundle = deck_server.s2_bundle()
        self.assertIsInstance(bundle["state"], dict)
        self.assertIsNotNone(bundle["state_age_s"])
        self.assertGreater(bundle["state_age_s"], 60.0)
        self.assertTrue(bundle["collector_stale"])

    def test_s2_bundle_missing_and_corrupt_state(self):
        state_path = os.path.join(self.sent_dir, "deck_state.json")
        if os.path.exists(state_path):
            os.remove(state_path)

        missing = deck_server.s2_bundle()
        self.assertIsNone(missing["state"])
        self.assertIsNone(missing["state_age_s"])
        self.assertTrue(missing["collector_stale"])

        with open(state_path, "w", encoding="utf-8") as fh:
            fh.write("{not valid json")
        corrupt = deck_server.s2_bundle()
        self.assertIsNone(corrupt["state"])
        self.assertIsNone(corrupt["state_age_s"])
        self.assertTrue(corrupt["collector_stale"])

    def test_index_html_es5_syntax_and_stale_hud_logic(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html_src = fh.read()

        # Verify poll() forwards state_age_s and collector_stale using ES5 syntax
        poll_match = re.search(r"function poll\(\)\{.*?\n\}\)\s*\.catch\(.*?\);\}", html_src, re.S)
        self.assertIsNotNone(poll_match, "poll() function not found in deck/index.html")
        poll_src = poll_match.group(0)
        self.assertIn("state_age_s", poll_src)
        self.assertIn("collector_stale", poll_src)

        # Verify render() and poll() avoid ES6+ constructs (Chrome 56 / ES5 compatibility)
        render_match = re.search(r"function render\(\)\{.*?\nfunction shortSt\(", html_src, re.S)
        self.assertIsNotNone(render_match, "render() function not found in deck/index.html")
        render_src = render_match.group(0)

        for label, snippet in (("render()", render_src), ("poll()", poll_src)):
            self.assertNotRegex(snippet, r"\b(?:const|let)\s+", f"ES6 declaration found in {label}")
            self.assertNotIn("=>", snippet, f"Arrow function found in {label}")
            self.assertNotIn("`", snippet, f"Template literal found in {label}")

        # Parse all inline scripts with Node and exercise freshness logic
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html_src, re.S)
        self.assertTrue(scripts, "No inline scripts found in deck/index.html")

        node_bin = shutil.which("node")
        if node_bin:
            # 1. Syntax-check every inline <script> block
            check_js = r"""
const fs = require("fs");
const vm = require("vm");
const html = fs.readFileSync(process.argv[1], "utf8");
const re = /<script[^>]*>([\s\S]*?)<\/script>/g;
let m, idx = 0;
while ((m = re.exec(html)) !== null) {
  new vm.Script(m[1], { filename: "index.html#script" + idx });
  idx++;
}
if (idx === 0) throw new Error("no scripts parsed");
"""
            res = subprocess.run([node_bin, "-e", check_js, INDEX_HTML], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"JS syntax check failed: {res.stderr}")

            # 2. Run extracted render() freshness + rbItem() behavior across fresh/stale/missing/bad-ts cases
            harness = r"""
const fs = require("fs");
const html = fs.readFileSync(process.argv[1], "utf8");
const shortStMatch = html.match(/function shortSt\(x\)\{[\s\S]*?\}(?=\nfunction stTile\()/);
const escMatch = html.match(/function esc\(s\)\{[^\n]*\}/);
const bodyMatch = html.match(/var word="MONITORING",light=\$\("light"\);[\s\S]*?\$\("ribbon"\)\.innerHTML=html;/);
if (!shortStMatch || !bodyMatch) throw new Error("Could not extract render freshness snippet");

const evalSnippet =
  (escMatch ? escMatch[0] : "function esc(s){return String(s==null?'':s);}") + "\n" +
  shortStMatch[0] + "\n" +
  "function ago(t){return '0s';}\n" +
  "function runCase(M, opts){\n" +
  "  var els={light:{className:''},sub:{textContent:''},ribbon:{innerHTML:''}};\n" +
  "  function $(id){return els[id];}\n" +
  "  var s=M.state||{};\n" +
  "  var IS_CACHED=!!opts.isCached, CACHE_TS=opts.cacheTs||0;\n" +
  "  var nowS=opts.nowS, lastMsg=opts.lastMsg, freshAl=opts.freshAl||0, cons=opts.cons||[];\n" +
  "  " + bodyMatch[0] + "\n" +
  "  return {word:word, light:els.light.className, sub:els.sub.textContent, ribbon:els.ribbon.innerHTML};\n" +
  "}\n";

const vm = require("vm");
const ctx = {};
vm.runInNewContext(evalSnippet, ctx);
const nowS = 1700000000;
const freshIso = new Date((nowS - 5) * 1000).toISOString();

// Case 1: Fresh telemetry with contacts -> CONTACTS LIVE, sensors st-live, WS LIVE
const rFresh = ctx.runCase(
  {state:{ts:freshIso, lte:"DIAG_LIVE_VIA_USB", wifi:"LIVE", wifi_networks:4, ble:"STANDBY_STACK_LOCKED", gnss:"STANDBY_NO_CLIENT_PATH", rtl_sdr:"STANDBY"}, state_age_s:5.0, collector_stale:false},
  {nowS:nowS, lastMsg:(nowS - 1)*1000, cons:[{key:"k1"}]}
);
if (rFresh.word !== "CONTACTS LIVE") throw new Error("Expected CONTACTS LIVE, got " + rFresh.word);
if (rFresh.light !== "") throw new Error("Expected empty light class on fresh, got " + rFresh.light);
if (rFresh.ribbon.indexOf('rb-item st-live"><i class="led"></i><span class="rb-k">WI-FI</span><span class="rb-v">LIVE</span>') < 0)
  throw new Error("Expected WI-FI st-live on fresh: " + rFresh.ribbon);
if (rFresh.ribbon.indexOf('rb-item st-live"><i class="led"></i><span class="rb-k">LINK</span><span class="rb-v">WS LIVE</span>') < 0)
  throw new Error("Expected LINK WS LIVE on fresh: " + rFresh.ribbon);

// Case 2: Stale collector -> COLLECTOR STALE, alert light, sensors downgraded to STALE st-sb, LINK stays WS LIVE st-live
const rStale = ctx.runCase(
  {state:{ts:freshIso, lte:"DIAG_LIVE_VIA_USB", wifi:"LIVE", wifi_networks:4, ble:"STANDBY_STACK_LOCKED", gnss:"STANDBY_NO_CLIENT_PATH", rtl_sdr:"STANDBY"}, state_age_s:125.0, collector_stale:true},
  {nowS:nowS, lastMsg:(nowS - 1)*1000, cons:[{key:"k1"}]}
);
if (rStale.word !== "COLLECTOR STALE") throw new Error("Expected COLLECTOR STALE, got " + rStale.word);
if (rStale.light !== "alert") throw new Error("Expected alert light on stale, got " + rStale.light);
if (rStale.ribbon.indexOf('rb-item st-sb"><i class="led"></i><span class="rb-k">LTE</span><span class="rb-v">STALE</span>') < 0)
  throw new Error("Expected LTE STALE st-sb: " + rStale.ribbon);
if (rStale.ribbon.indexOf('rb-item st-sb"><i class="led"></i><span class="rb-k">WI-FI</span><span class="rb-v">STALE</span>') < 0)
  throw new Error("Expected WI-FI STALE st-sb: " + rStale.ribbon);
if (rStale.ribbon.indexOf('rb-item st-live"><i class="led"></i><span class="rb-k">LINK</span><span class="rb-v">WS LIVE</span>') < 0)
  throw new Error("Expected LINK WS LIVE to remain st-live when collector is stale: " + rStale.ribbon);

// Case 3: Missing state (null) -> COLLECTOR STALE, alert light, no throw
const rMissing = ctx.runCase(
  {state:null, state_age_s:null, collector_stale:true},
  {nowS:nowS, lastMsg:(nowS - 1)*1000, cons:[]}
);
if (rMissing.word !== "COLLECTOR STALE" || rMissing.light !== "alert")
  throw new Error("Expected COLLECTOR STALE + alert on missing state: " + JSON.stringify(rMissing));

// Case 4: Unparseable s.ts without state_age_s -> COLLECTOR STALE, alert light, no throw
const rBadTs = ctx.runCase(
  {state:{ts:"not-a-timestamp", lte:"LIVE", wifi:"LIVE"}},
  {nowS:nowS, lastMsg:(nowS - 1)*1000, cons:[{key:"k1"}]}
);
if (rBadTs.word !== "COLLECTOR STALE" || rBadTs.light !== "alert")
  throw new Error("Expected COLLECTOR STALE + alert on bad s.ts: " + JSON.stringify(rBadTs));
"""
            res2 = subprocess.run([node_bin, "-e", harness, INDEX_HTML], capture_output=True, text=True)
            self.assertEqual(res2.returncode, 0, f"HUD freshness harness failed: {res2.stderr}")


if __name__ == "__main__":
    unittest.main()
