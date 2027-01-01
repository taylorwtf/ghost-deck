#!/usr/bin/env python3
"""Unit and integration tests for chroot TLS reverse proxy, Secure cookies, HSTS, and nonce CSP."""

import base64
import http.client
import json
import os
import re
import select
import shutil
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import deck_supervisor  # noqa: E402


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


class _MiniTlsReverseProxy:
    """Minimal TLS 1.2+ reverse proxy that injects X-Forwarded-Proto: https and relays HTTP + WS."""

    def __init__(self, cert_path, key_path, backend_host, backend_port):
        self.backend_host = backend_host
        self.backend_port = backend_port
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self.ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(16)
        self.sock.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                raw_conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(raw_conn,), daemon=True).start()

    def _handle_client(self, raw_conn):
        tls_conn = None
        up = None
        try:
            tls_conn = self.ctx.wrap_socket(raw_conn, server_side=True)
            tls_conn.settimeout(3.0)
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = tls_conn.recv(4096)
                if not chunk:
                    return
                buf += chunk
            head, rest = buf.split(b"\r\n\r\n", 1)
            lines = head.split(b"\r\n")
            filtered = [lines[0]]
            for ln in lines[1:]:
                if not ln.lower().startswith(b"x-forwarded-proto:"):
                    filtered.append(ln)
            filtered.append(b"X-Forwarded-Proto: https")
            filtered.append(b"X-Forwarded-For: 192.168.0.50")
            forwarded = b"\r\n".join(filtered) + b"\r\n\r\n" + rest

            up = socket.create_connection((self.backend_host, self.backend_port), timeout=3.0)
            up.sendall(forwarded)
            tls_conn.setblocking(False)
            up.setblocking(False)
            while not self._stop.is_set():
                r, _, _ = select.select([tls_conn, up], [], [], 0.2)
                if not r:
                    continue
                for s in r:
                    dst = up if s is tls_conn else tls_conn
                    try:
                        data = s.recv(16384)
                    except ssl.SSLWantReadError:
                        continue
                    except OSError:
                        return
                    if not data:
                        return
                    dst.setblocking(True)
                    dst.sendall(data)
                    dst.setblocking(False)
        except Exception:
            pass
        finally:
            for s in (up, tls_conn, raw_conn):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass


class TestTlsProxyAndSecurityHeaders(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_tls_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "test-tls-token-0123456789abcdef0123456789"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        deck_server.RFDB = self.db_path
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
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _http_request(self, method, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, headers=headers or {})
            resp = conn.getresponse()
            body = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, body, hdrs
        finally:
            conn.close()

    def test_tls_proxy_mode_forces_loopback_bind_host(self):
        with mock.patch.dict(os.environ, {"DECK_BIND_HOST": "0.0.0.0", "DECK_TLS_PROXY": "1"}):
            self.assertTrue(deck_server.is_tls_proxy_enabled())
            self.assertEqual(deck_server.get_bind_host(), "127.0.0.1")
        with mock.patch.dict(os.environ, {"DECK_BIND_HOST": "192.168.0.55", "DECK_TLS_PROXY": "0"}):
            self.assertFalse(deck_server.is_tls_proxy_enabled())
            self.assertEqual(deck_server.get_bind_host(), "192.168.0.55")

    def test_loopback_trusted_https_proxy_emits_secure_cookie_and_hsts(self):
        for path, expected_status in (
            ("/", 200),
            ("/map", 302),
            ("/map/", 200),
        ):
            with self.subTest(path=path):
                status, _body, hdrs = self._http_request(
                    "GET",
                    path,
                    headers={
                        "Host": f"127.0.0.1:{self.port}",
                        "X-Forwarded-Proto": "https",
                        "Authorization": f"Bearer {self.token}",
                    },
                )
                self.assertEqual(status, expected_status)
                self.assertIn("set-cookie", hdrs)
                self.assertIn("SameSite=Strict", hdrs["set-cookie"])
                self.assertIn("Secure", hdrs["set-cookie"])
                self.assertIn("strict-transport-security", hdrs)
                self.assertIn("max-age=", hdrs["strict-transport-security"])

    def test_direct_loopback_http_omits_secure_and_hsts_for_kiosk_compatibility(self):
        status, body, hdrs = self._http_request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("set-cookie", hdrs)
        self.assertIn("SameSite=Strict", hdrs["set-cookie"])
        self.assertNotIn("Secure", hdrs["set-cookie"])
        self.assertNotIn("strict-transport-security", hdrs)
        self.assertIn(b'meta name="deck-token"', body)

    def test_proxied_unauth_client_does_not_receive_kiosk_token_bootstrap(self):
        status, body, hdrs = self._http_request(
            "GET",
            "/",
            headers={
                "Host": f"127.0.0.1:{self.port}",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-For": "192.168.0.42",
            },
        )
        self.assertEqual(status, 200)
        self.assertNotIn(b'meta name="deck-token"', body)
        self.assertNotIn("set-cookie", hdrs)
        self.assertIn("strict-transport-security", hdrs)

    def test_non_loopback_spoofed_x_forwarded_proto_is_ignored(self):
        with mock.patch.object(deck_server.H, "_client_is_loopback", return_value=False):
            for path, expected_status in (
                ("/", 200),
                ("/map", 302),
                ("/map/", 200),
                ("/api/version", 200),
            ):
                with self.subTest(path=path):
                    status, _body, hdrs = self._http_request(
                        "GET",
                        path,
                        headers={
                            "Host": f"127.0.0.1:{self.port}",
                            "X-Forwarded-Proto": "https",
                            "Authorization": f"Bearer {self.token}",
                        },
                    )
                    self.assertEqual(status, expected_status)
                    self.assertNotIn("strict-transport-security", hdrs)
                    if "set-cookie" in hdrs:
                        self.assertNotIn("Secure", hdrs["set-cookie"])

    def test_html_routes_emit_unique_per_request_csp_nonce_matching_script_tags(self):
        for path in ("/", "/index.html", "/map/"):
            with self.subTest(path=path):
                nonces = []
                for _ in range(2):
                    status, body, hdrs = self._http_request(
                        "GET",
                        path,
                        headers={"Authorization": f"Bearer {self.token}"},
                    )
                    self.assertEqual(status, 200)
                    csp = hdrs.get("content-security-policy", "")
                    self.assertTrue(csp, f"Missing CSP header on {path}")
                    m = re.search(r"script-src[^;]*'nonce-([^']+)'", csp)
                    self.assertIsNotNone(m, f"Missing script-src nonce in CSP: {csp}")
                    nonce = m.group(1)
                    self.assertGreaterEqual(len(nonce), 16)
                    self.assertIn("blob:", csp)
                    self.assertNotIn("script-src 'self' 'unsafe-inline'", csp)
                    self.assertIn("object-src 'none'", csp)
                    self.assertIn("frame-ancestors 'self'", csp)
                    nonces.append(nonce)

                    # Every <script> opening tag in the HTML body must carry the exact nonce
                    html_text = body.decode("utf-8", "replace")
                    script_tags = re.findall(r"<script\b[^>]*>", html_text, re.IGNORECASE)
                    self.assertGreaterEqual(len(script_tags), 1)
                    for tag in script_tags:
                        self.assertIn(f'nonce="{nonce}"', tag)
                self.assertNotEqual(nonces[0], nonces[1], "CSP nonce must rotate per request")

    def test_trusted_https_proxy_allows_tls_port_host_and_rejects_dns_rebinding(self):
        status, _body, hdrs = self._http_request(
            "GET",
            "/api/version",
            headers={
                "Host": "127.0.0.1:8443",
                "X-Forwarded-Proto": "https",
                "Authorization": f"Bearer {self.token}",
            },
        )
        self.assertEqual(status, 200)
        self.assertIn("strict-transport-security", hdrs)

        status_bad, _body_bad, _hdrs_bad = self._http_request(
            "GET",
            "/api/version",
            headers={
                "Host": "evil.example:8443",
                "X-Forwarded-Proto": "https",
                "Authorization": f"Bearer {self.token}",
            },
        )
        self.assertEqual(status_bad, 403)

    def test_map_es56_html_appends_secure_cookie_on_https(self):
        with open(os.path.join(DECK_DIR, "map_es56.html"), "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn(
            'document.cookie = "deck_token=" + encodeURIComponent(v) + "; Path=/; SameSite=Strict" + (location.protocol === "https:" ? "; Secure" : "");',
            content,
        )

    def test_nginx_config_and_offline_cert_generator(self):
        conf_path = os.path.join(DECK_DIR, "tls", "nginx-deck.conf")
        with open(conf_path, "r", encoding="utf-8") as fh:
            conf = fh.read()
        self.assertIn("listen 0.0.0.0:8443 ssl;", conf)
        self.assertIn("ssl_protocols TLSv1.2 TLSv1.3;", conf)
        self.assertIn("server 127.0.0.1:8400;", conf)
        self.assertIn("proxy_set_header X-Forwarded-Proto https;", conf)
        self.assertIn("proxy_set_header Upgrade $http_upgrade;", conf)
        self.assertIn("proxy_set_header Connection $connection_upgrade;", conf)
        self.assertIn("ssl_certificate /root/deck/tls/deck.crt;", conf)
        self.assertIn("ssl_certificate_key /root/deck/tls/deck.key;", conf)

        gen_script = os.path.join(DECK_DIR, "tls", "gen_self_signed_cert.sh")
        tls_dir = os.path.join(self.tmpdir, "tls")
        env = dict(os.environ, TLS_DIR=tls_dir)
        res = subprocess.run(
            ["sh", gen_script, "192.168.0.111", "ghost-deck.local"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("Generated offline TLS cert", res.stdout)
        cert_path = os.path.join(tls_dir, "deck.crt")
        key_path = os.path.join(tls_dir, "deck.key")
        self.assertTrue(os.path.isfile(cert_path))
        self.assertTrue(os.path.isfile(key_path))
        self.assertEqual(stat.S_IMODE(os.stat(key_path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(cert_path).st_mode), 0o644)

        cert_text = subprocess.check_output(
            ["openssl", "x509", "-in", cert_path, "-noout", "-text"],
            text=True,
        )
        self.assertIn("IP Address:192.168.0.111", cert_text)
        self.assertIn("IP Address:127.0.0.1", cert_text)

    def test_end_to_end_tls_proxy_http_and_wss(self):
        tls_dir = os.path.join(self.tmpdir, "e2e_tls")
        gen_script = os.path.join(DECK_DIR, "tls", "gen_self_signed_cert.sh")
        subprocess.run(
            ["sh", gen_script, "127.0.0.1", "localhost"],
            env=dict(os.environ, TLS_DIR=tls_dir),
            check=True,
            capture_output=True,
        )
        cert_path = os.path.join(tls_dir, "deck.crt")
        key_path = os.path.join(tls_dir, "deck.key")

        proxy = _MiniTlsReverseProxy(cert_path, key_path, "127.0.0.1", self.port)
        proxy.start()
        try:
            with mock.patch.dict(os.environ, {"DECK_TLS_PORT": str(proxy.port)}):
                client_ctx = ssl.create_default_context(cafile=cert_path)
                client_ctx.minimum_version = ssl.TLSVersion.TLSv1_2

                # 1. HTTPS GET / with Bearer token -> Secure cookie, HSTS, nonce CSP
                conn = http.client.HTTPSConnection("127.0.0.1", proxy.port, context=client_ctx, timeout=5)
                try:
                    conn.connect()
                    tls_ver = conn.sock.version()
                    conn.request("GET", "/", headers={"Authorization": f"Bearer {self.token}"})
                    resp = conn.getresponse()
                    body = resp.read()
                    hdrs = {k.lower(): v for k, v in resp.getheaders()}
                finally:
                    conn.close()
                self.assertEqual(resp.status, 200)
                self.assertIn(tls_ver, ("TLSv1.2", "TLSv1.3"))
                self.assertIn("Secure", hdrs.get("set-cookie", ""))
                self.assertIn("SameSite=Strict", hdrs.get("set-cookie", ""))
                self.assertIn("max-age=", hdrs.get("strict-transport-security", ""))
                self.assertIn("'nonce-", hdrs.get("content-security-policy", ""))
                self.assertIn(b'nonce="', body)

                # 2. WSS WebSocket upgrade through TLS proxy -> HTTP 101 Switching Protocols
                raw_sock = socket.create_connection(("127.0.0.1", proxy.port), timeout=5)
                with client_ctx.wrap_socket(raw_sock, server_hostname="localhost") as ws_sock:
                    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
                    req = (
                        f"GET /ws?token={self.token} HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{proxy.port}\r\n"
                        f"Origin: https://127.0.0.1:{proxy.port}\r\n"
                        f"Upgrade: websocket\r\n"
                        f"Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Key: {ws_key}\r\n"
                        f"Sec-WebSocket-Version: 13\r\n\r\n"
                    )
                    ws_sock.sendall(req.encode("ascii"))
                    ws_sock.settimeout(3.0)
                    ws_resp = ws_sock.recv(4096)
                    self.assertTrue(
                        ws_resp.startswith(b"HTTP/1.0 101") or ws_resp.startswith(b"HTTP/1.1 101"),
                        ws_resp[:120],
                    )
        finally:
            proxy.stop()

    def test_deck_supervisor_tls_proxy_trust_and_relaunch(self):
        uid = os.getuid()
        sup_dir = os.path.join(self.tmpdir, "sup_deck")
        tls_dir = os.path.join(sup_dir, "tls")
        log_dir = os.path.join(sup_dir, "logs")
        os.makedirs(tls_dir, mode=0o700)
        os.makedirs(log_dir, mode=0o700)
        os.chmod(sup_dir, 0o700)
        os.chmod(tls_dir, 0o700)
        os.chmod(log_dir, 0o700)

        proxy_bin = os.path.join(sup_dir, "mock_nginx")
        conf_path = os.path.join(tls_dir, "nginx-deck.conf")
        cert_path = os.path.join(tls_dir, "deck.crt")
        key_path = os.path.join(tls_dir, "deck.key")
        server_py = os.path.join(sup_dir, "deck_server.py")

        for p, mode in (
            (proxy_bin, 0o700),
            (conf_path, 0o644),
            (cert_path, 0o644),
            (key_path, 0o600),
            (server_py, 0o700),
        ):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\nsleep 1\n")
            os.chmod(p, mode)

        ok, err = deck_supervisor.verify_trusted_tls_proxy(
            proxy_bin, conf_path, cert_path, key_path, expected_uid=uid
        )
        self.assertTrue(ok, err)

        # Group-readable key must be rejected
        os.chmod(key_path, 0o640)
        ok_bad, err_bad = deck_supervisor.verify_trusted_tls_proxy(
            proxy_bin, conf_path, cert_path, key_path, expected_uid=uid
        )
        self.assertFalse(ok_bad)
        self.assertIn("group/world-accessible", err_bad)
        os.chmod(key_path, 0o600)

        # run_cycle launches deck_server.py with DECK_BIND_HOST=127.0.0.1 and launches tls_proxy
        spawned = []

        def fake_spawn(cmd, log_path, kmsg_path, expected_uid, env=None):
            spawned.append((cmd, env))
            m = mock.MagicMock()
            m.pid = 40000 + len(spawned)
            return m

        log_path = os.path.join(log_dir, "deck.log")
        with mock.patch.object(deck_supervisor, "_spawn_daemon", side_effect=fake_spawn), \
             mock.patch.object(deck_supervisor, "snapshot_proc", return_value=[]), \
             mock.patch.object(deck_supervisor, "is_kiosk_alive", return_value=True), \
             mock.patch.object(deck_supervisor, "is_shell_daemon_alive", return_value=True):
            deck_supervisor.run_cycle(
                deck_dir=sup_dir,
                daemons=[server_py],
                log_path=log_path,
                expected_uid=uid,
                refusal_state={},
                run_periodic=False,
                enable_sensor_daemon=False,
                enable_wifi_motion_lab=False,
                enable_tls_proxy=True,
                tls_proxy_bin=proxy_bin,
                tls_proxy_conf=conf_path,
                tls_cert=cert_path,
                tls_key=key_path,
            )

        self.assertEqual(len(spawned), 2)
        self.assertEqual(spawned[0][0], [deck_supervisor.PYTHON_BIN, "-u", server_py])
        self.assertEqual(spawned[0][1]["DECK_BIND_HOST"], "127.0.0.1")
        self.assertEqual(spawned[0][1]["DECK_TLS_PROXY"], "1")
        self.assertEqual(spawned[1][0], [proxy_bin, "-c", conf_path, "-g", "daemon off;"])


if __name__ == "__main__":
    unittest.main()
