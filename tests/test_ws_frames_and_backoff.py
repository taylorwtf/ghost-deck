#!/usr/bin/env python3
"""Tests for RFC 6455 WebSocket frame parsing in deck_server.py and client reconnect/backoff in deck/index.html."""

import base64
import json
import os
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


def _make_client_frame(opcode, payload=b"", mask_key=b"\x12\x34\x56\x78"):
    """Build a masked RFC 6455 client-to-server WebSocket frame."""
    n = len(payload)
    b0 = 0x80 | (opcode & 0x0f)
    if n < 126:
        hdr = bytes([b0, 0x80 | n])
    elif n < 65536:
        hdr = bytes([b0, 0x80 | 126]) + n.to_bytes(2, "big")
    else:
        hdr = bytes([b0, 0x80 | 127]) + n.to_bytes(8, "big")
    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return hdr + mask_key + masked


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("socket closed")
        buf += chunk
    return buf


def _read_server_frame(sock):
    """Read a single unmasked server-to-client WebSocket frame."""
    hdr = _recv_exact(sock, 2)
    opcode = hdr[0] & 0x0f
    plen = hdr[1] & 0x7f
    if plen == 126:
        plen = int.from_bytes(_recv_exact(sock, 2), "big")
    elif plen == 127:
        plen = int.from_bytes(_recv_exact(sock, 8), "big")
    payload = _recv_exact(sock, plen) if plen else b""
    return opcode, payload


class TestWebSocketFrameParsing(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_ws_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        self.acks_file = os.path.join(self.tmpdir, "acks.json")
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "ws-test-token-0123456789abcdef0123456789"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_rfdb = deck_server.RFDB
        self._orig_ring = deck_server.RING_DIR
        self._orig_acks = deck_server.ACKS_FILE
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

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
        deck_server.RFDB = self._orig_rfdb
        deck_server.RING_DIR = self._orig_ring
        deck_server.ACKS_FILE = self._orig_acks
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file

    def _connect_ws(self):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        sock.settimeout(5)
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
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(1)
            if not chunk:
                raise EOFError("handshake closed")
            buf += chunk
        self.assertTrue(buf.startswith(b"HTTP/1.0 101") or buf.startswith(b"HTTP/1.1 101"), buf)
        # Consume initial s2_bundle text frame
        op, payload = _read_server_frame(sock)
        self.assertEqual(op, 0x1)
        json.loads(payload.decode("utf-8"))
        return sock

    def test_ws_parse_frames_unit(self):
        f_text8 = _make_client_frame(0x1, b"12345678")
        f_ping = _make_client_frame(0x9, b"hello")
        f_close = _make_client_frame(0x8, b"\x03\xe8")
        parsed = deck_server.H._ws_parse_frames(f_text8 + f_ping + f_close)
        self.assertEqual(parsed, [(0x1, b"12345678"), (0x9, b"hello"), (0x8, b"\x03\xe8")])

    def test_text_frames_with_length_low_nibble_8_do_not_close(self):
        """8-byte, 24-byte, and 40-byte text frames (data[1] & 0x0f == 8) must keep socket open."""
        sock = self._connect_ws()
        try:
            for size in (8, 24, 40):
                frame = _make_client_frame(0x1, b"A" * size)
                self.assertEqual(frame[1] & 0x0f, 8)
                sock.sendall(frame)
            # Confirm socket is still alive by sending a ping and expecting a pong
            sock.sendall(_make_client_frame(0x9, b"alive"))
            op, payload = _read_server_frame(sock)
            self.assertEqual(op, 0xA)
            self.assertEqual(payload, b"alive")
        finally:
            sock.close()

    def test_ping_returns_pong_with_identical_payload(self):
        sock = self._connect_ws()
        try:
            # Empty ping
            sock.sendall(_make_client_frame(0x9, b""))
            op, payload = _read_server_frame(sock)
            self.assertEqual(op, 0xA)
            self.assertEqual(payload, b"")

            # Ping with payload
            sock.sendall(_make_client_frame(0x9, b"ping-payload-99"))
            op, payload = _read_server_frame(sock)
            self.assertEqual(op, 0xA)
            self.assertEqual(payload, b"ping-payload-99")
        finally:
            sock.close()

    def test_close_frame_closes_cleanly(self):
        sock = self._connect_ws()
        try:
            sock.sendall(_make_client_frame(0x8, b"\x03\xe8"))
            op, payload = _read_server_frame(sock)
            self.assertEqual(op, 0x8)
            self.assertEqual(payload, b"\x03\xe8")
            # Server should close the TCP connection right after the close frame
            rest = sock.recv(1024)
            self.assertEqual(rest, b"")
        finally:
            sock.close()


class TestClientBackoffAndPolling(unittest.TestCase):
    """Run the actual connect()/poll()/auth logic extracted from deck/index.html in Node.js."""

    def test_client_backoff_recovery_polling_and_401_pause(self):
        index_path = os.path.join(DECK_DIR, "index.html")
        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const html = fs.readFileSync(process.argv[1], "utf8");

// Extract the auth IIFE and the connect()/poll() block directly from deck/index.html
const authStart = html.indexOf("window.deckToken=function()");
assert(authStart > 0, "deckToken not found");
const authBlockStart = html.lastIndexOf("(function(){", authStart);
const authBlockEnd = html.indexOf("})();", authStart) + 5;
const authCode = html.slice(authBlockStart, authBlockEnd);

const connStart = html.indexOf("var _wsRetryTimer=null,_pollTimer=null,_wsAttempt=0;");
assert(connStart > 0, "connect/poll block not found");
const connEnd = html.indexOf('setTimeout(function(){fetch("/api/hist")', connStart);
assert(connEnd > connStart, "end of connect/poll block not found");
const connCode = html.slice(connStart, connEnd);

// Build a deterministic fake timer + fake WebSocket + fake fetch harness
let now = 100000;
let nextTimerId = 1;
const timers = new Map();
const scheduledDelays = [];

function fakeSetTimeout(fn, delay) {
  const id = nextTimerId++;
  timers.set(id, { id, fn, at: now + delay, delay });
  scheduledDelays.push(delay);
  return id;
}
function fakeClearTimeout(id) {
  timers.delete(id);
}
function runNextTimer() {
  if (!timers.size) return null;
  let earliest = null;
  for (const t of timers.values()) {
    if (!earliest || t.at < earliest.at) earliest = t;
  }
  timers.delete(earliest.id);
  now = earliest.at;
  earliest.fn();
  return earliest;
}

const storage = new Map();
const fetchLog = [];
let fetchResponder = null;
const wsInstances = [];
let wsServerUp = false;
let renderCount = 0;
let subText = "CACHED 5m · SYNC · TB-X704V · OK";

class FakeWebSocket {
  constructor(url) {
    this.url = url;
    this.readyState = FakeWebSocket.CONNECTING;
    wsInstances.push(this);
  }
  triggerOpen() {
    this.readyState = FakeWebSocket.OPEN;
    if (this.onopen) this.onopen();
  }
  triggerClose() {
    this.readyState = FakeWebSocket.CLOSED;
    if (this.onclose) this.onclose();
  }
}
FakeWebSocket.CONNECTING = 0;
FakeWebSocket.OPEN = 1;
FakeWebSocket.CLOSING = 2;
FakeWebSocket.CLOSED = 3;

const elements = {};
const sandbox = {
  console,
  Math,
  Date: { now: () => now },
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClearTimeout,
  WebSocket: FakeWebSocket,
  location: { protocol: "http:", host: "127.0.0.1:8400", pathname: "/", search: "", hash: "" },
  history: { replaceState: () => {} },
  sessionStorage: {
    getItem: (k) => storage.get("s:" + k) || null,
    setItem: (k, v) => storage.set("s:" + k, String(v)),
  },
  localStorage: {
    getItem: (k) => storage.get("l:" + k) || null,
    setItem: (k, v) => storage.set("l:" + k, String(v)),
  },
  document: {
    querySelector: () => null,
    getElementById: (id) => elements[id] || null,
    createElement: (tag) => ({
      tag,
      id: "",
      style: {},
      innerHTML: "",
      focus: () => {},
    }),
    body: {
      appendChild: (el) => { if (el.id) elements[el.id] = el; },
    },
  },
  M: null,
  ws: null,
  lastMsg: 0,
  VIEW: "field",
  IS_CACHED: true,
  CACHE_TS: 90000,
  _lastSave: 0,
  OCC: {},
  PRES: 0,
  WATCH: {},
  INS: null,
  saveCache: function() {
    if (!sandbox.M || sandbox.IS_CACHED) return;
    if (now - sandbox._lastSave < 4000) return;
    sandbox._lastSave = now;
    sandbox.localStorage.setItem("deck_swr_v1", JSON.stringify({ ts: now, M: sandbox.M }));
  },
  render: function() {
    renderCount++;
    subText = sandbox.IS_CACHED ? "CACHED 5m · SYNC · TB-X704V" : "CONTACTS LIVE · TB-X704V";
  },
  fetch: function(url, init) {
    fetchLog.push(url);
    return Promise.resolve(fetchResponder(url, init));
  },
};
sandbox.window = sandbox;
sandbox.window.fetch = sandbox.fetch;

vm.createContext(sandbox);
vm.runInContext(authCode + "\n" + connCode, sandbox);

async function flushPromises() {
  for (let i = 0; i < 6; i++) await Promise.resolve();
}

(async () => {
  // 1. Setup stage2 responder (200 OK)
  fetchResponder = (url) => {
    if (url === "/api/stage2") {
      return {
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          state: { lte: "DIAG_LIVE" },
          watchdog: { alerts: [] },
          wifi: [{ bssid: "aa:bb:cc:dd:ee:ff", ssid: "LAB" }],
          ring: [],
        }),
      };
    }
    if (url === "/api/wifi") {
      return {
        ok: true,
        status: 200,
        json: () => Promise.resolve([{ bssid: "11:22:33:44:55:66", ssid: "WIFI_TAB" }]),
      };
    }
    return { ok: true, status: 200, json: () => Promise.resolve({}) };
  };

  // Start initial connect() while on FIELD tab with IS_CACHED = true
  sandbox.VIEW = "field";
  sandbox.IS_CACHED = true;
  sandbox.connect();
  assert.strictEqual(wsInstances.length, 1);

  // Calling connect() while CONNECTING must NOT open a second WebSocket
  sandbox.connect();
  assert.strictEqual(wsInstances.length, 1, "must not open duplicate WS while CONNECTING");

  // Simulate 1st close -> starts polling bridge and schedules ~2s backoff
  wsInstances[0].triggerClose();
  await flushPromises();

  assert.strictEqual(sandbox.pollOn, 1, "polling bridge should activate on disconnect");
  assert.strictEqual(sandbox.IS_CACHED, false, "poll() must clear IS_CACHED on first successful /api/stage2");
  assert(!subText.includes("CACHED"), "offline cache banner text must clear after poll()");
  assert(sandbox.localStorage.getItem("deck_swr_v1"), "poll() must refresh localStorage cache via saveCache()");
  assert(fetchLog.includes("/api/stage2"), "poll() must fetch /api/stage2");
  assert(!fetchLog.includes("/api/wifi"), "poll() must NOT fetch /api/wifi while on FIELD tab");

  // Switch to WI-FI tab and verify /api/wifi IS fetched during polling
  sandbox.VIEW = "wifi";
  sandbox._lastSave = 0;
  // Advance to next poll or WS retry
  let wsRetryDelays = [];
  for (let step = 0; step < 25 && wsInstances.length < 6; step++) {
    const prevWsCount = wsInstances.length;
    const t = runNextTimer();
    assert(t, "expected a timer to be scheduled");
    await flushPromises();
    if (wsInstances.length > prevWsCount) {
      wsRetryDelays.push(t.delay);
      // Fail the next 4 reconnects to verify exponential backoff up to 30s cap (far past old WCL >= 2 lockout!)
      if (wsInstances.length <= 5) {
        wsInstances[wsInstances.length - 1].triggerClose();
        await flushPromises();
      }
    }
  }
  assert(fetchLog.includes("/api/wifi"), "poll() must fetch /api/wifi when VIEW === 'wifi'");
  assert.strictEqual(wsInstances.length, 6, "client must keep retrying WebSocket past 2 closes");
  assert(wsRetryDelays[0] >= 2000 && wsRetryDelays[0] <= 2500, "1st backoff ~2s: " + wsRetryDelays[0]);
  assert(wsRetryDelays[1] >= 4000 && wsRetryDelays[1] <= 4800, "2nd backoff ~4s: " + wsRetryDelays[1]);
  assert(wsRetryDelays[2] >= 8000 && wsRetryDelays[2] <= 9200, "3rd backoff ~8s: " + wsRetryDelays[2]);
  assert(wsRetryDelays[3] >= 16000 && wsRetryDelays[3] <= 17200, "4th backoff ~16s: " + wsRetryDelays[3]);
  assert(wsRetryDelays[4] >= 28000 && wsRetryDelays[4] <= 30000, "5th backoff capped <=30s: " + wsRetryDelays[4]);

  // 2. Server recovers -> 6th WebSocket opens!
  const recoveredWs = wsInstances[wsInstances.length - 1];
  recoveredWs.triggerOpen();
  assert.strictEqual(sandbox.pollOn, 0, "polling must stop immediately on ws.onopen");
  assert.strictEqual(timers.size, 0, "all poll and retry timers must be cleared on ws.onopen");

  // Calling connect() while OPEN must NOT open a second WebSocket
  const countWhenOpen = wsInstances.length;
  sandbox.connect();
  assert.strictEqual(wsInstances.length, countWhenOpen, "must not open duplicate WS while OPEN");

  // Verify backoff counter was reset by triggering another disconnect and checking delay is ~2s again
  scheduledDelays.length = 0;
  recoveredWs.triggerClose();
  await flushPromises();
  const wsTimersAfterReset = Array.from(timers.values()).filter((t) => t.delay !== 3000);
  assert.strictEqual(wsTimersAfterReset.length, 1);
  assert(wsTimersAfterReset[0].delay >= 2000 && wsTimersAfterReset[0].delay <= 2500,
    "backoff must reset to ~2s after onopen, got " + wsTimersAfterReset[0].delay);

  // 3. HTTP 401 pauses polling and WS retry loops cleanly and shows auth prompt
  fetchResponder = () => ({ ok: false, status: 401, json: () => Promise.resolve({ ok: false, err: "unauthorized" }) });
  // Run poll timer (which will get 401)
  const pollTimer = Array.from(timers.values()).find((t) => t.delay === 3000);
  assert(pollTimer, "expected poll timer");
  timers.delete(pollTimer.id);
  now = pollTimer.at;
  pollTimer.fn();
  await flushPromises();

  assert.strictEqual(sandbox._deckAuthRequired, true, "HTTP 401 must set _deckAuthRequired");
  assert.strictEqual(sandbox.pollOn, 0, "HTTP 401 must stop polling");
  assert.strictEqual(timers.size, 0, "HTTP 401 must clear both poll and WS retry timers");
  assert(elements["deckAuthOverlay"], "HTTP 401 must display auth prompt overlay");

  // Further connect() or poll() calls while auth-paused must be no-ops
  const wsCountBefore = wsInstances.length;
  const fetchCountBefore = fetchLog.length;
  sandbox.connect();
  sandbox.poll();
  assert.strictEqual(wsInstances.length, wsCountBefore, "connect() must not spin on 401");
  assert.strictEqual(fetchLog.length, fetchCountBefore, "poll() must not spin on 401");

  console.log("ALL_CLIENT_CHECKS_PASSED");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run(
            ["node", "-e", node_script, index_path],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("ALL_CLIENT_CHECKS_PASSED", proc.stdout)


if __name__ == "__main__":
    unittest.main()
