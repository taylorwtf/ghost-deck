#!/usr/bin/env python3
"""Tests for structured WebSocket error frames, ES5 client validation, guarded polling, and backoff recovery."""

import base64
import json
import os
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_full_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ring_manifest (path TEXT, size INT, sha TEXT, ts REAL)"
    )
    now = time.time()
    conn.execute(
        "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
        (
            "aa:bb:cc:dd:ee:01",
            "GHOST_AP_01",
            6,
            2437,
            -55,
            "WPA2",
            "TestVendor",
            now - 600,
            now - 3,
        ),
    )
    conn.execute(
        "INSERT INTO cells VALUES (?,?,?)",
        (now, "ABSENT", json.dumps([{"pci": 101, "earfcn": 2100}])),
    )
    conn.execute(
        "INSERT INTO sib1 VALUES (?,?,?)",
        (now, 101, json.dumps({"cell_id": 98765, "tac": 42, "mcc": 310, "mnc": 260})),
    )
    conn.commit()
    conn.close()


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


def _extract_ws_poll_block():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        html = fh.read()
    m = re.search(
        r"(var _pollTimer=null.*?)(?=\nsetTimeout\(function\(\)\{fetch\(\"/api/hist\")",
        html,
        re.DOTALL,
    )
    if not m:
        raise AssertionError("Could not extract WS/poll block from deck/index.html")
    return m.group(1) + "\n"


class TestWsErrorGuardAndBackoff(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_ws_guard_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_full_test_db(self.db_path)

        self.sent_dir = os.path.join(self.tmpdir, "sent")
        os.makedirs(self.sent_dir, exist_ok=True)
        with open(
            os.path.join(self.sent_dir, "deck_state.json"), "w", encoding="utf-8"
        ) as fh:
            json.dump(
                {
                    "lte": "DIAG_LIVE_VIA_USB",
                    "wifi": "LIVE",
                    "wifi_networks": 1,
                    "lte_diag_bytes": 131072,
                    "lte_cells": [{"pci": 101, "earfcn": 2100, "rsrp": -79}],
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
                fh,
            )
        with open(
            os.path.join(self.sent_dir, "watchdog_state.json"), "w", encoding="utf-8"
        ) as fh:
            json.dump({"rules_active": ["NEW_BSSID"], "alerts": []}, fh)

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring = os.path.join(self.tmpdir, "usb_ring")
        self.export_dir = os.path.join(self.tmpdir, "export")
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring, exist_ok=True)
        os.makedirs(self.export_dir, exist_ok=True)
        self.acks_file = os.path.join(self.tmpdir, "acks.json")

        self.token = "ws-guard-test-token-0123456789abcdef01234567"
        self._orig = {
            "RFDB": deck_server.RFDB,
            "SENT": deck_server.SENT,
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "EXPORT_DIR": deck_server.EXPORT_DIR,
            "ACKS_FILE": deck_server.ACKS_FILE,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "S2_CACHE_TTL": deck_server.S2_CACHE_TTL,
            "WS_POLL_INTERVAL": deck_server.WS_POLL_INTERVAL,
            "WS_HEARTBEAT_INTERVAL": deck_server.WS_HEARTBEAT_INTERVAL,
            "get_s2_snapshot": deck_server.get_s2_snapshot,
        }
        deck_server.RFDB = self.db_path
        deck_server.SENT = self.sent_dir
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring
        deck_server.EXPORT_DIR = self.export_dir
        deck_server.ACKS_FILE = self.acks_file
        deck_server.AUTH_TOKEN = self.token
        deck_server.invalidate_s2_cache()

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        deck_server.invalidate_s2_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_ws_snapshot_runtime_error_emits_structured_error_and_logs(self):
        deck_server.WS_POLL_INTERVAL = 0.08
        deck_server.WS_HEARTBEAT_INTERVAL = 10.0

        orig_get_s2 = deck_server.get_s2_snapshot
        fail_flag = {"fail": True}

        def flaky_snapshot():
            if fail_flag["fail"]:
                raise RuntimeError("simulated snapshot boom")
            return orig_get_s2()

        deck_server.get_s2_snapshot = flaky_snapshot

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        sock = None
        try:
            with self.assertLogs("deck_server", level="ERROR") as cm:
                sock, buf = _ws_connect(port, self.token)
                opcode, raw_err = _ws_recv_frame(sock, buf, timeout=2.0)

            self.assertEqual(opcode, 0x1)
            self.assertNotEqual(raw_err, b"{}")
            err_obj = json.loads(raw_err.decode("utf-8"))
            self.assertEqual(err_obj.get("err"), "snapshot_unavailable")
            self.assertIsInstance(err_obj.get("ts"), (int, float))
            self.assertTrue(
                any("simulated snapshot boom" in line for line in cm.output),
                f"Expected exception log, got: {cm.output}",
            )

            # Recover snapshot and verify the same WS stream resumes sending telemetry
            fail_flag["fail"] = False
            got_valid = False
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                _, raw_next = _ws_recv_frame(sock, buf, timeout=1.0)
                parsed = json.loads(raw_next.decode("utf-8"))
                if "state" in parsed and "wifi" in parsed:
                    self.assertEqual(parsed["state"]["lte_diag_bytes"], 131072)
                    self.assertEqual(len(parsed["wifi"]), 1)
                    got_valid = True
                    break
            self.assertTrue(got_valid, "Expected valid snapshot after recovery")
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            httpd.shutdown()
            httpd.server_close()

    def test_client_es5_syntax_and_node_state_machine(self):
        block = _extract_ws_poll_block()

        es6_patterns = [
            (r"\blet\b", "let"),
            (r"\bconst\b", "const"),
            (r"=>", "arrow function"),
            (r"\basync\b", "async"),
            (r"\bawait\b", "await"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\bclass\b", "class"),
        ]
        for pat, label in es6_patterns:
            self.assertIsNone(
                re.search(pat, block),
                f"Found non-ES5 {label} in WS/poll block",
            )

        harness = r"""
const assert = require("assert");
const vm = require("vm");
const fs = require("fs");

const block = fs.readFileSync(process.argv[2], "utf8");

let fakeNow = 1700000000000;
let nextTimerId = 1;
const timers = new Map();
const scheduledDelays = [];
const wsInstances = [];
let activeWsCount = 0;
let fetchHandler = null;
const fetchLog = [];
const storage = {};
let renderCount = 0;

function MockWebSocket(url) {
  this.url = url;
  this.readyState = 0;
  this.closedByClient = false;
  activeWsCount++;
  assert.ok(activeWsCount <= 1, "More than one active WebSocket at the same time: " + activeWsCount);
  wsInstances.push(this);
}
MockWebSocket.prototype.close = function() {
  if (this.readyState !== 3) {
    this.readyState = 3;
    this.closedByClient = true;
    activeWsCount--;
  }
};
MockWebSocket.prototype._open = function() {
  this.readyState = 1;
  if (this.onopen) this.onopen();
};
MockWebSocket.prototype._msg = function(data) {
  if (this.onmessage) this.onmessage({ data: typeof data === "string" ? data : JSON.stringify(data) });
};
MockWebSocket.prototype._drop = function() {
  if (this.readyState !== 3) {
    this.readyState = 3;
    activeWsCount--;
  }
  if (this.onclose) this.onclose();
};

const ctx = {
  window: {},
  location: { protocol: "http:", host: "127.0.0.1:8400" },
  Date: { now: () => fakeNow },
  WebSocket: MockWebSocket,
  M: null,
  ws: null,
  lastMsg: 0,
  IS_CACHED: false,
  OCC: {},
  PRES: 0,
  WATCH: {},
  localStorage: {
    getItem: (k) => (Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null),
    setItem: (k, v) => { storage[k] = String(v); },
  },
  saveCache: function() {
    if (!ctx.M || ctx.IS_CACHED) return;
    ctx.localStorage.setItem("deck_swr_v1", JSON.stringify({ ts: fakeNow, M: ctx.M }));
  },
  render: function() { renderCount++; },
  setTimeout: function(fn, ms) {
    const id = nextTimerId++;
    timers.set(id, { id, fn, ms });
    scheduledDelays.push(ms);
    return id;
  },
  clearTimeout: function(id) {
    timers.delete(id);
  },
  fetch: function(url) {
    fetchLog.push(url);
    return fetchHandler(url);
  },
  encodeURIComponent,
  JSON,
  Array,
  Object,
  Error,
  Math,
};
ctx.window = ctx;

vm.createContext(ctx);
vm.runInContext(block, ctx);

async function flushPromises() {
  for (let i = 0; i < 6; i++) {
    await new Promise((r) => setImmediate(r));
  }
}

function runTimersWithDelay(delay) {
  const toRun = [];
  for (const [id, t] of timers.entries()) {
    if (t.ms === delay) toRun.push(t);
  }
  for (const t of toRun) {
    if (timers.has(t.id)) {
      timers.delete(t.id);
      t.fn();
    }
  }
}

(async () => {
  // 1. Connect, open, receive valid snapshot -> populates M and localStorage
  ctx.connect();
  assert.strictEqual(wsInstances.length, 1);
  const ws0 = wsInstances[0];
  ws0._open();
  assert.strictEqual(ctx.window.WCL, 0);

  const validSnap = {
    state: { lte: "DIAG_LIVE_VIA_USB", lte_diag_bytes: 5000 },
    watchdog: { alerts: [] },
    wifi: [{ bssid: "aa:bb:cc:dd:ee:01", ssid: "AP1", rssi: -55 }],
    ring: [],
  };
  fakeNow += 1000;
  ws0._msg(validSnap);
  assert.strictEqual(ctx.M.state.lte_diag_bytes, 5000);
  assert.strictEqual(ctx.lastMsg, fakeNow);
  assert.strictEqual(ctx.IS_CACHED, false);
  const savedBefore = storage["deck_swr_v1"];
  assert.ok(savedBefore && JSON.parse(savedBefore).M.state.lte_diag_bytes === 5000);

  // 2. Receiving "{}" or {"err":"snapshot_unavailable"} leaves M, localStorage, and lastMsg unchanged
  const lastMsgBefore = ctx.lastMsg;
  const rendersBefore = renderCount;
  fakeNow += 5000;
  ws0._msg("{}");
  ws0._msg({ err: "snapshot_unavailable", ts: 12345 });
  ws0._msg("not-json");
  assert.strictEqual(ctx.M.state.lte_diag_bytes, 5000);
  assert.strictEqual(storage["deck_swr_v1"], savedBefore);
  assert.strictEqual(ctx.lastMsg, lastMsgBefore);
  assert.strictEqual(renderCount, rendersBefore);

  // Heartbeat updates lastMsg without mutating M or cache
  fakeNow += 1000;
  ws0._msg({ hb: true, ts: 12346 });
  assert.strictEqual(ctx.lastMsg, fakeNow);
  assert.strictEqual(storage["deck_swr_v1"], savedBefore);
  assert.strictEqual(renderCount, rendersBefore);

  // 3. Three isolated disconnects separated by healthy onopen NEVER trigger poll()
  for (let i = 0; i < 3; i++) {
    wsInstances[wsInstances.length - 1]._drop();
    assert.strictEqual(ctx.window.WCL, 1);
    assert.ok(!ctx.window.pollOn, "Isolated disconnect must not start poll()");
    runTimersWithDelay(2000);
    wsInstances[wsInstances.length - 1]._open();
    assert.strictEqual(ctx.window.WCL, 0);
  }
  assert.ok(!ctx.window.pollOn);

  // 4. Two consecutive disconnects without onopen enter poll() once
  let stage2Payload = {
    state: { lte: "DIAG_LIVE_VIA_USB", lte_diag_bytes: 9000 },
    watchdog: { alerts: [] },
    wifi: [{ bssid: "aa:bb:cc:dd:ee:01", ssid: "AP1", rssi: -52 }],
    ring: [],
  };
  let wifiResponse = { ok: true, status: 200, body: [{ bssid: "11:22:33:44:55:66" }] };
  fetchHandler = (url) => {
    if (url === "/api/stage2") {
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(stage2Payload) });
    }
    if (url === "/api/wifi") {
      return Promise.resolve({
        ok: wifiResponse.ok,
        status: wifiResponse.status,
        json: () => Promise.resolve(wifiResponse.body),
      });
    }
    return Promise.reject(new Error("unexpected url " + url));
  };

  wsInstances[wsInstances.length - 1]._drop(); // WCL -> 1
  runTimersWithDelay(2000);
  wsInstances[wsInstances.length - 1]._drop(); // WCL -> 2 -> poll()
  await flushPromises();

  assert.strictEqual(ctx.window.pollOn, 1);
  assert.strictEqual(fetchLog.filter((u) => u === "/api/stage2").length, 1);
  assert.strictEqual(fetchLog.filter((u) => u === "/api/wifi").length, 0);
  assert.strictEqual(ctx.M.state.lte_diag_bytes, 9000);
  assert.strictEqual(JSON.parse(storage["deck_swr_v1"]).M.state.lte_diag_bytes, 9000);

  // Re-entering poll() must be a no-op (single timer loop)
  ctx.poll();
  await flushPromises();
  assert.strictEqual(fetchLog.filter((u) => u === "/api/stage2").length, 1);
  const pollTimers = Array.from(timers.values()).filter((t) => t.ms === 3000);
  assert.strictEqual(pollTimers.length, 1);

  // 5. Preserve M.wifi when /api/stage2 omits wifi and /api/wifi returns HTTP 500 or JSON object
  stage2Payload = {
    state: { lte: "DIAG_LIVE_VIA_USB", lte_diag_bytes: 9100 },
    watchdog: { alerts: [] },
    ring: [],
  };
  wifiResponse = { ok: false, status: 500, body: { error: "internal server error" } };
  runTimersWithDelay(3000);
  await flushPromises();
  assert.strictEqual(ctx.M.wifi.length, 1);
  assert.strictEqual(ctx.M.wifi[0].bssid, "aa:bb:cc:dd:ee:01");

  wifiResponse = { ok: true, status: 200, body: { err: "not_an_array" } };
  runTimersWithDelay(3000);
  await flushPromises();
  assert.strictEqual(ctx.M.wifi.length, 1);
  assert.strictEqual(ctx.M.wifi[0].bssid, "aa:bb:cc:dd:ee:01");

  // 6. Exponential backoff WS probes: 5000 -> 10000 -> 20000 -> 40000 -> 60000 -> 60000
  const expectedBackoffs = [5000, 10000, 20000, 40000, 60000, 60000];
  for (const delay of expectedBackoffs) {
    const probeTimers = Array.from(timers.values()).filter((t) => t.ms === delay);
    assert.strictEqual(probeTimers.length, 1, "Expected WS probe timer with delay " + delay);
    runTimersWithDelay(delay);
    wsInstances[wsInstances.length - 1]._drop();
  }

  // 7. Server recovers on next 60s probe: open + valid snapshot cancels poll timer and clears pollOn
  runTimersWithDelay(60000);
  const recoveredWs = wsInstances[wsInstances.length - 1];
  recoveredWs._open();
  // Error frame during probe must NOT stop polling yet
  recoveredWs._msg({ err: "snapshot_unavailable", ts: 999 });
  assert.strictEqual(ctx.window.pollOn, 1);

  // Valid snapshot stops polling and clears timer
  recoveredWs._msg({
    state: { lte: "DIAG_LIVE_VIA_USB", lte_diag_bytes: 12000 },
    watchdog: { alerts: [] },
    wifi: [{ bssid: "aa:bb:cc:dd:ee:01", ssid: "AP1", rssi: -50 }],
    ring: [],
  });
  assert.strictEqual(ctx.window.pollOn, 0);
  assert.strictEqual(timers.size, 0, "Expected all polling and reconnect timers to be cancelled");
  assert.strictEqual(ctx.M.state.lte_diag_bytes, 12000);
  assert.strictEqual(activeWsCount, 1);
  console.log("NODE_ES5_WS_GUARD_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        block_path = os.path.join(self.tmpdir, "ws_poll_block.js")
        harness_path = os.path.join(self.tmpdir, "harness.js")
        with open(block_path, "w", encoding="utf-8") as fh:
            fh.write(block)
        with open(harness_path, "w", encoding="utf-8") as fh:
            fh.write(harness)

        # Syntax check extracted block directly with node --check
        chk = subprocess.run(
            ["node", "--check", block_path],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(chk.returncode, 0, f"node --check failed: {chk.stderr}")

        res = subprocess.run(
            ["node", harness_path, block_path],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            res.returncode,
            0,
            f"Node harness failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
        )
        self.assertIn("NODE_ES5_WS_GUARD_OK", res.stdout)

    def test_playwright_e2e_preserves_telemetry_on_ws_snapshot_error(self):
        deck_server.WS_POLL_INTERVAL = 0.1
        deck_server.WS_HEARTBEAT_INTERVAL = 10.0

        orig_get_s2 = deck_server.get_s2_snapshot
        fail_flag = {"fail": False}

        def toggleable_snapshot():
            if fail_flag["fail"]:
                raise RuntimeError("e2e transient snapshot error")
            return orig_get_s2()

        deck_server.get_s2_snapshot = toggleable_snapshot

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        pw = sync_playwright().start()
        browser = pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        try:
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            page = context.new_page()
            page_errors = []
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            page.goto(
                f"http://127.0.0.1:{port}/?token={self.token}",
                wait_until="domcontentloaded",
            )
            page.evaluate(
                "var b=document.getElementById('bootz'); if(b) b.style.display='none';"
            )

            # Wait for initial live WS snapshot
            page.wait_for_function(
                "() => M && M.state && M.state.lte_diag_bytes === 131072 && Array.isArray(M.wifi) && M.wifi.length === 1"
            )
            page.evaluate("() => saveCache(true)")
            before = page.evaluate(
                """
                () => ({
                    lastMsg: lastMsg,
                    cache: localStorage.getItem("deck_swr_v1"),
                    sub: document.getElementById("sub") ? document.getElementById("sub").textContent : "",
                })
                """
            )
            self.assertIsNotNone(before["cache"])

            # Trigger server snapshot RuntimeError and wait several WS poll ticks
            fail_flag["fail"] = True
            page.wait_for_timeout(350)

            after = page.evaluate(
                """
                () => ({
                    diagBytes: M && M.state ? M.state.lte_diag_bytes : null,
                    wifiLen: M && Array.isArray(M.wifi) ? M.wifi.length : -1,
                    lastMsg: lastMsg,
                    cache: localStorage.getItem("deck_swr_v1"),
                    pollOn: window.pollOn || 0,
                })
                """
            )
            self.assertEqual(after["diagBytes"], 131072)
            self.assertEqual(after["wifiLen"], 1)
            self.assertEqual(after["lastMsg"], before["lastMsg"])
            self.assertEqual(after["cache"], before["cache"])
            self.assertEqual(after["pollOn"], 0)
            self.assertEqual(page_errors, [])
            context.close()
        finally:
            browser.close()
            pw.stop()
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
