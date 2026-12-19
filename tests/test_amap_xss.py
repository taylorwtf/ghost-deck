import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server


class MockXSSHAHandler(BaseHTTPRequestHandler):
    """Mock Home Assistant /api/states returning inert HTML markers."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        states = [
            {
                "entity_id": "light.audit_lamp",
                "state": "on",
                "attributes": {
                    "friendly_name": '<b>lamp-marker</b> & "quoted"',
                    "brightness": 180,
                },
            },
            {
                "entity_id": "weather.home",
                "state": "<b>weather-marker</b>",
                "attributes": {
                    "temperature": 72,
                    "temperature_unit": "<b>°F</b>",
                    "humidity": 48,
                    "wind_speed": 9,
                    "wind_speed_unit": "<b>mph</b>",
                },
            },
        ]
        payload = json.dumps(states).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        if length:
            self.rfile.read(length)
        payload = b"[]"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class MiniCDPClient:
    """Minimal RFC 6455 WebSocket client for Chrome DevTools Protocol."""

    def __init__(self, ws_url, timeout=15):
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname
        port = parsed.port or 80
        path = parsed.path + (("?" + parsed.query) if parsed.query else "")

        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP WebSocket handshake closed")
            resp += chunk
        header, self._buf = resp.split(b"\r\n\r\n", 1)
        if b"101" not in header.splitlines()[0]:
            raise RuntimeError(f"CDP handshake failed: {header!r}")
        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if expected.encode("ascii") not in header:
            raise RuntimeError("Invalid Sec-WebSocket-Accept from Chrome")
        self._msg_id = 0

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def _recv_exact(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError("CDP WebSocket closed unexpectedly")
            self._buf += chunk
        data = self._buf[:n]
        self._buf = self._buf[n:]
        return data

    def _send_frame(self, text):
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def _recv_frame(self):
        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else None
            payload = self._recv_exact(length)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise RuntimeError("CDP WebSocket closed by peer")
            if opcode == 0x9:  # ping -> pong
                self.sock.sendall(b"\x8A\x00")
                continue
            if opcode in (0x1, 0x2):
                return payload.decode("utf-8")

    def call(self, method, params=None):
        self._msg_id += 1
        mid = self._msg_id
        self._send_frame(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self._recv_frame())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP error on {method}: {msg['error']}")
                return msg.get("result", {})

    def eval_js(self, expr):
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expr,
                "returnByValue": True,
                "awaitPromise": True,
            },
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")


def _find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestAmapXSS(unittest.TestCase):
    def test_helpers_and_chrome56_syntax(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        js_test = r"""
import assert from "node:assert";
import fs from "node:fs";
import { pathToFileURL } from "node:url";

const themeSrc = fs.readFileSync(process.argv[1], "utf8");
const bundleSrc = fs.readFileSync(process.argv[2], "utf8");
assert.ok(!themeSrc.includes("??"), "Helpers must stay Chrome 56 compatible (no ??)");
assert.ok(!themeSrc.includes("?."), "Helpers must stay Chrome 56 compatible (no ?.)");
assert.ok(!bundleSrc.includes("??"), "Built bundle must stay Chrome 56 compatible (no ??)");
assert.ok(!bundleSrc.includes("?."), "Built bundle must stay Chrome 56 compatible (no ?.)");

const { escHtml, safeImageUrl } = await import(pathToFileURL(process.argv[1]).href);

assert.strictEqual(escHtml(null), "");
assert.strictEqual(escHtml(undefined), "");
assert.strictEqual(escHtml(42), "42");
assert.strictEqual(escHtml(`<b>&"'</b>`), "&lt;b&gt;&amp;&quot;&#39;&lt;/b&gt;");

assert.strictEqual(safeImageUrl("https://example.com/icon.png"), "https://example.com/icon.png");
assert.strictEqual(safeImageUrl("http://127.0.0.1/icon.png"), "http://127.0.0.1/icon.png");
assert.strictEqual(safeImageUrl("/assets/icon.png"), "/assets/icon.png");
assert.strictEqual(safeImageUrl("./icon.png"), "./icon.png");
assert.strictEqual(safeImageUrl("../icon.png"), "../icon.png");
assert.strictEqual(safeImageUrl("icon.png"), "icon.png");
assert.strictEqual(safeImageUrl("data:image/png;base64,AAAA"), "data:image/png;base64,AAAA");

assert.strictEqual(safeImageUrl("javascript:alert(1)"), null);
assert.strictEqual(safeImageUrl("  JaVaScRiPt:alert(1)"), null);
assert.strictEqual(safeImageUrl("java\nscript:alert(1)"), null);
assert.strictEqual(safeImageUrl("vbscript:msgbox(1)"), null);
assert.strictEqual(safeImageUrl("data:text/html,<script>alert(1)</script>"), null);
assert.strictEqual(safeImageUrl("//evil.example/icon.png"), null);
assert.strictEqual(safeImageUrl(""), null);
assert.strictEqual(safeImageUrl(null), null);
"""
        proc = subprocess.run(
            [
                node,
                "--input-type=module",
                "-e",
                js_test,
                os.path.join(REPO_ROOT, "src", "amap", "theme.js"),
                os.path.join(DECK_DIR, "amap_es56.js"),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"Helper test failed:\n{proc.stdout}\n{proc.stderr}")

    def test_headless_browser_inert_markers_are_escaped(self):
        chrome = shutil.which("google-chrome") or shutil.which("chromium")
        if not chrome:
            self.skipTest("google-chrome/chromium not installed")

        tmpdir = tempfile.mkdtemp(prefix="ghost_deck_xss_")
        ha_token_file = os.path.join(tmpdir, "ha_token")
        with open(ha_token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN\n")

        orig_ha_token_file = deck_server.HA_TOKEN_FILE
        orig_ha_url = deck_server.HA_URL
        orig_auth_token = deck_server.AUTH_TOKEN
        orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), MockXSSHAHandler)
        mock_ha_thread = threading.Thread(target=mock_ha.serve_forever, daemon=True)
        mock_ha_thread.start()

        deck_token = "test-deck-xss-token-001"
        deck_server.AUTH_TOKEN = deck_token
        deck_server.HA_TOKEN_FILE = ha_token_file
        deck_server.HA_URL = f"http://127.0.0.1:{mock_ha.server_port}"

        deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        deck_thread = threading.Thread(target=deck_srv.serve_forever, daemon=True)
        deck_thread.start()

        cdp_port = _find_free_port()
        user_data_dir = os.path.join(tmpdir, "chrome_profile")
        chrome_proc = subprocess.Popen(
            [
                chrome,
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                "--disable-dev-shm-usage",
                f"--remote-debugging-port={cdp_port}",
                f"--user-data-dir={user_data_dir}",
                "--window-size=1280,800",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        cdp = None
        try:
            ws_url = None
            deadline = time.time() + 15
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=2) as r:
                        targets = json.loads(r.read().decode("utf-8"))
                    page = next((t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
                    if page:
                        ws_url = page["webSocketDebuggerUrl"]
                        break
                except Exception:
                    time.sleep(0.2)
            self.assertIsNotNone(ws_url, "Failed to connect to headless Chrome CDP")

            cdp = MiniCDPClient(ws_url, timeout=15)
            cdp.call("Page.enable")
            cdp.call("Runtime.enable")
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
            )

            base_url = f"http://127.0.0.1:{deck_srv.server_port}"
            map_url = f"{base_url}/map/?deck_token={deck_token}"

            # Navigate once to establish origin, seed localStorage with inert HTML/attribute markers, then reload.
            cdp.call("Page.navigate", {"url": map_url})
            time.sleep(1.0)

            layout = {
                "meta": {"name": "Apartment", "grid": 25, "planRev": 20261112},
                "rooms": [
                    {
                        "id": 'audit_room" data-audit-marker="1',
                        "name": '<b>room-marker</b> & "Living"',
                        "p": [[100, 100], [600, 100], [600, 500], [100, 500]],
                    }
                ],
                "lights": [
                    {"e": "light.audit_lamp", "x": 300, "y": 300, "kind": "spot"},
                ],
                "scenes": [
                    {"name": "<b>scene-marker</b>", "id": "scene.audit"},
                ],
            }
            amap_icon_payload = 'data:image/gif;base64,R0lGODlhAQABAAAAACw=" data-audit-marker="1'

            seed_js = f"""
(() => {{
  localStorage.setItem("amap_layout", {json.dumps(json.dumps(layout))});
  localStorage.setItem("amap_icon", {json.dumps(amap_icon_payload)});
  return true;
}})()
"""
            cdp.eval_js(seed_js)
            cdp.call("Page.reload", {"ignoreCache": True})

            # Wait for tray item & weather chip to render from mock HA /api/states.
            ready = False
            deadline = time.time() + 15
            while time.time() < deadline:
                ready = cdp.eval_js(
                    """
(() => {
  const it = document.querySelector('#tray .item[data-light="light.audit_lamp"] .nm');
  const chips = document.querySelector('#chips');
  return !!(it && it.textContent.includes('lamp-marker') && chips && chips.textContent.includes('weather-marker'));
})()
"""
                )
                if ready:
                    break
                time.sleep(0.25)
            self.assertTrue(ready, "Apartment map did not finish rendering mock HA states")

            # Verify live view sinks: tray, icon, scenes, chips.
            live_check = cdp.eval_js(
                """
(() => {
  const trayNm = document.querySelector('#tray .item[data-light="light.audit_lamp"] .nm');
  const trayBold = document.querySelector('#tray .item[data-light="light.audit_lamp"] .nm b');
  const iconImg = document.querySelector('#bHermes .hico img');
  const iconAttr = iconImg ? iconImg.getAttribute('data-audit-marker') : null;
  const sceneBolds = document.querySelectorAll('#sceneBtns b').length;
  const sceneText = document.querySelector('#sceneBtns') ? document.querySelector('#sceneBtns').textContent : '';
  const chipsText = document.querySelector('#chips') ? document.querySelector('#chips').textContent : '';
  const chipNestedBolds = document.querySelectorAll('#chips b b').length;
  const chipWeatherBolds = Array.from(document.querySelectorAll('#chips b')).filter((el) =>
    el.textContent === 'weather-marker' || el.textContent === '°F' || el.textContent === 'mph'
  ).length;
  const anyAuditAttr = document.querySelectorAll('[data-audit-marker]').length;
  return {
    trayText: trayNm ? trayNm.textContent : null,
    trayBoldIsNull: trayBold === null,
    iconImgExists: !!iconImg,
    iconAttrIsNull: iconAttr === null,
    sceneBolds,
    sceneText,
    chipsText,
    chipNestedBolds,
    chipWeatherBolds,
    anyAuditAttr,
  };
})()
"""
            )
            self.assertTrue(live_check["trayBoldIsNull"], f"Injected <b> in #tray: {live_check}")
            self.assertEqual(live_check["trayText"], '<b>lamp-marker</b> & "quoted"')
            self.assertTrue(live_check["iconImgExists"], "Valid data:image/ icon should still render <img>")
            self.assertTrue(live_check["iconAttrIsNull"], f"Injected attribute on icon <img>: {live_check}")
            self.assertEqual(live_check["sceneBolds"], 0, f"Injected <b> in #sceneBtns: {live_check}")
            self.assertIn("<b>scene-marker</b>", live_check["sceneText"])
            self.assertEqual(live_check["chipNestedBolds"], 0, f"Injected nested <b> in #chips: {live_check}")
            self.assertEqual(live_check["chipWeatherBolds"], 0, f"Injected weather <b> in #chips: {live_check}")
            self.assertIn("<b>weather-marker</b>", live_check["chipsText"])
            self.assertIn("<b>°F</b>", live_check["chipsText"])
            self.assertIn("<b>mph</b>", live_check["chipsText"])
            self.assertEqual(live_check["anyAuditAttr"], 0, f"Injected data-audit-marker attribute: {live_check}")

            shot_dir = os.environ.get("AMAP_SCREENSHOT_DIR")
            if shot_dir:
                shot1 = cdp.call("Page.captureScreenshot", {"format": "png"})
                with open(os.path.join(shot_dir, "amap_live.png"), "wb") as f:
                    f.write(base64.b64decode(shot1["data"]))

            # Open Light Sheet by clicking the tray item.
            light_sheet = cdp.eval_js(
                """
(() => {
  document.querySelector('#tray .item[data-light="light.audit_lamp"]').click();
  const hdB = document.querySelector('#sheet .hd b');
  const hdSpan = document.querySelector('#sheet .hd span');
  return {
    sheetShown: document.querySelector('#sheet').classList.contains('show'),
    sheetLampBoldIsNull: document.querySelector('#sheet .hd b > b') === null,
    sheetSpanBoldIsNull: document.querySelector('#sheet .hd span b') === null,
    hdBText: hdB ? hdB.textContent : null,
    hdSpanText: hdSpan ? hdSpan.textContent : null,
  };
})()
"""
            )
            self.assertTrue(light_sheet["sheetShown"])
            self.assertTrue(light_sheet["sheetLampBoldIsNull"], f"Injected <b> in light sheet title: {light_sheet}")
            self.assertTrue(light_sheet["sheetSpanBoldIsNull"], f"Injected <b> in light sheet room span: {light_sheet}")
            self.assertEqual(light_sheet["hdBText"], '<b>lamp-marker</b> & "quoted"')
            self.assertIn('<b>room-marker</b> & "Living"', light_sheet["hdSpanText"])

            if shot_dir:
                shot2 = cdp.call("Page.captureScreenshot", {"format": "png"})
                with open(os.path.join(shot_dir, "amap_light_sheet.png"), "wb") as f:
                    f.write(base64.b64decode(shot2["data"]))

            # Close sheet and test Edit mode (buildTrayEdit) round-tripping & attribute escaping.
            edit_check = cdp.eval_js(
                """
(() => {
  const closeBtn = document.querySelector('#sheet [data-act="close"]');
  if (closeBtn) closeBtn.click();
  document.querySelector('#bEdit').click();
  const roomInput = document.querySelector('#tray input');
  const lampNm = document.querySelector('#tray .item[data-light="light.audit_lamp"] .nm');
  const lampBold = document.querySelector('#tray .item[data-light="light.audit_lamp"] .nm b');
  const auditAttrs = document.querySelectorAll('#tray [data-audit-marker]').length;
  const delBtn = document.querySelector('#tray button[data-del]');
  return {
    roomInputVal: roomInput ? roomInput.value : null,
    delAttr: delBtn ? delBtn.getAttribute('data-del') : null,
    lampText: lampNm ? lampNm.textContent : null,
    lampBoldIsNull: lampBold === null,
    auditAttrs,
  };
})()
"""
            )
            self.assertEqual(edit_check["roomInputVal"], '<b>room-marker</b> & "Living"')
            self.assertEqual(edit_check["delAttr"], 'audit_room" data-audit-marker="1')
            self.assertEqual(edit_check["lampText"], '<b>lamp-marker</b> & "quoted"')
            self.assertTrue(edit_check["lampBoldIsNull"], f"Injected <b> in edit tray: {edit_check}")
            self.assertEqual(edit_check["auditAttrs"], 0, f"Injected attribute in edit tray: {edit_check}")

            # Verify javascript: scheme in amap_icon is rejected and falls back to ◇.
            cdp.eval_js('localStorage.setItem("amap_icon", "javascript:alert(1)"); true;')
            cdp.call("Page.reload", {"ignoreCache": True})
            deadline = time.time() + 10
            icon_fallback = None
            while time.time() < deadline:
                icon_fallback = cdp.eval_js(
                    """
(() => {
  const hico = document.querySelector('#bHermes .hico');
  if (!hico) return null;
  return { hasImg: !!hico.querySelector('img'), text: hico.textContent };
})()
"""
                )
                if icon_fallback is not None:
                    break
                time.sleep(0.2)
            self.assertIsNotNone(icon_fallback)
            self.assertFalse(icon_fallback["hasImg"], "javascript: URL must not render an <img>")
            self.assertEqual(icon_fallback["text"], "\u25C7")
        finally:
            if cdp is not None:
                cdp.close()
            chrome_proc.terminate()
            try:
                chrome_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                chrome_proc.kill()
            deck_srv.shutdown()
            deck_srv.server_close()
            mock_ha.shutdown()
            mock_ha.server_close()
            deck_server.HA_TOKEN_FILE = orig_ha_token_file
            deck_server.HA_URL = orig_ha_url
            deck_server.AUTH_TOKEN = orig_auth_token
            if orig_kiosk_token is None:
                os.environ.pop("DECK_KIOSK_TOKEN", None)
            else:
                os.environ["DECK_KIOSK_TOKEN"] = orig_kiosk_token
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
