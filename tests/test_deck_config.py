#!/usr/bin/env python3
"""Unit and off-chroot integration tests for deck_config.py and migrated daemons."""

import http.client
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_config  # noqa: E402
import deck_server  # noqa: E402


class _MockHAStatesHandler(BaseHTTPRequestHandler):
    received = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length else b""
        _MockHAStatesHandler.received.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "body": json.loads(body.decode("utf-8")) if body else None,
            }
        )
        resp = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)


class TestDeckConfig(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_cfg_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_canonical_defaults_when_unset(self):
        missing = os.path.join(self.tmpdir, "nonexistent.env")
        cfg = deck_config.load_config(config_path=missing, environ={})
        self.assertEqual(cfg["DECK_DIR"], "/root/deck")
        self.assertEqual(cfg["DECK_DATA_DIR"], "/data/local")
        self.assertEqual(cfg["DECK_STATE_DIR"], "/data/adb/edge-core")
        self.assertEqual(cfg["DECK_CHROOT_DIR"], "/data/local/linux")
        self.assertEqual(cfg["DECK_HA_URL"], "http://192.168.137.1:8123")
        self.assertEqual(cfg["DECK_HEARTBEAT_HOST"], "192.168.0.103")
        self.assertEqual(cfg["DECK_HEARTBEAT_PORT"], "18080")
        self.assertEqual(cfg["DECK_HERMES_URL"], "http://172.20.10.5:8321")
        self.assertEqual(cfg["DECK_NTP_HOST"], "129.6.1.1")
        self.assertEqual(cfg["DECK_RNDIS_CIDR"], "10.77.77.2/24")

    def test_config_file_parsing_and_env_override_precedence(self):
        env_file = os.path.join(self.tmpdir, "ghost-deck.env")
        with open(env_file, "w", encoding="utf-8") as fh:
            fh.write(
                "# Comment line\n"
                "\n"
                "DECK_DIR=/opt/custom-deck\n"
                'DECK_DATA_DIR="/var/tmp/deck-data"\n'
                "DECK_STATE_DIR='/var/tmp/deck-state'\n"
                "export DECK_HA_URL = http://10.0.0.5:8123\n"
                "DECK_HEARTBEAT_HOST=10.0.0.9\n"
                "DECK_HEARTBEAT_PORT=19090\n"
                "DECK_HERMES_URL=http://10.0.0.10:8321\n"
                "DECK_NTP_HOST=10.0.0.123\n"
                "DECK_RNDIS_CIDR=10.88.88.2/24\n"
                "INVALID LINE WITHOUT EQUALS\n"
                "123BADKEY=ignored\n"
            )

        # File values override defaults
        cfg_file_only = deck_config.load_config(config_path=env_file, environ={})
        self.assertEqual(cfg_file_only["DECK_DIR"], "/opt/custom-deck")
        self.assertEqual(cfg_file_only["DECK_DATA_DIR"], "/var/tmp/deck-data")
        self.assertEqual(cfg_file_only["DECK_STATE_DIR"], "/var/tmp/deck-state")
        self.assertEqual(cfg_file_only["DECK_HA_URL"], "http://10.0.0.5:8123")
        self.assertEqual(cfg_file_only["DECK_HEARTBEAT_HOST"], "10.0.0.9")
        self.assertEqual(cfg_file_only["DECK_HEARTBEAT_PORT"], "19090")
        self.assertEqual(cfg_file_only["DECK_HERMES_URL"], "http://10.0.0.10:8321")
        self.assertEqual(cfg_file_only["DECK_NTP_HOST"], "10.0.0.123")
        self.assertEqual(cfg_file_only["DECK_RNDIS_CIDR"], "10.88.88.2/24")
        # Unspecified key still falls back to default
        self.assertEqual(cfg_file_only["DECK_CHROOT_DIR"], "/data/local/linux")

        # Environment variables take precedence over DECK_CONFIG file
        env = {
            "DECK_CONFIG": env_file,
            "DECK_DIR": "/env/deck",
            "DECK_HA_URL": "http://10.9.9.9:8123",
            "DECK_HEARTBEAT_PORT": "20001",
        }
        cfg_override = deck_config.load_config(environ=env)
        self.assertEqual(cfg_override["DECK_DIR"], "/env/deck")
        self.assertEqual(cfg_override["DECK_HA_URL"], "http://10.9.9.9:8123")
        self.assertEqual(cfg_override["DECK_HEARTBEAT_PORT"], "20001")
        # Non-overridden file entries still apply
        self.assertEqual(cfg_override["DECK_DATA_DIR"], "/var/tmp/deck-data")
        self.assertEqual(cfg_override["DECK_RNDIS_CIDR"], "10.88.88.2/24")

    def test_invalid_heartbeat_port_falls_back(self):
        env_file = os.path.join(self.tmpdir, "bad_port.env")
        with open(env_file, "w", encoding="utf-8") as fh:
            fh.write("DECK_HEARTBEAT_PORT=notaport\n")
        try:
            deck_config.reload(config_path=env_file, environ={})
            self.assertEqual(deck_config.HEARTBEAT_PORT, 18080)
            self.assertEqual(deck_config.HEARTBEAT_TARGET, ("192.168.0.103", 18080))
        finally:
            deck_config.reload()

    def test_off_chroot_daemons_initialize_in_temp_dir(self):
        tmp_deck = os.path.join(self.tmpdir, "deck")
        tmp_data = os.path.join(self.tmpdir, "data")
        tmp_state = os.path.join(self.tmpdir, "state")
        tmp_chroot = os.path.join(self.tmpdir, "chroot")
        os.makedirs(os.path.join(tmp_deck, "lte", "ring"), exist_ok=True)
        os.makedirs(tmp_data, exist_ok=True)
        os.makedirs(tmp_state, exist_ok=True)
        os.makedirs(tmp_chroot, exist_ok=True)

        env = dict(os.environ)
        env["DECK_CONFIG"] = os.path.join(self.tmpdir, "missing.env")
        env["DECK_DIR"] = tmp_deck
        env["DECK_DATA_DIR"] = tmp_data
        env["DECK_STATE_DIR"] = tmp_state
        env["DECK_CHROOT_DIR"] = tmp_chroot
        env["DECK_HA_URL"] = "http://127.0.0.1:18123"
        env["DECK_HEARTBEAT_HOST"] = "127.0.0.1"
        env["DECK_HEARTBEAT_PORT"] = "18888"
        env["DECK_HERMES_URL"] = "http://127.0.0.1:18321"
        env["DECK_NTP_HOST"] = "127.0.0.1"
        env["DECK_RNDIS_CIDR"] = "10.99.99.2/24"

        probe = r"""
import json, os, sys
sys.path.insert(0, os.environ["REPO_DECK_DIR"])
import deck_config, deck_server, deck_supervisor, rf_watchdog, rf_collector, lte_decode, rndis_keep
sys.path.insert(0, os.path.join(os.environ["REPO_DECK_DIR"], "lte"))
import lte_watch

# Initialize collector DB in temp dir
db = rf_collector.db_init()
db.close()

# Run lte_decode.decode_once() against empty temp ring
lte_decode.decode_once()

# Run lte_watch.write_state() in temp state dir
lte_watch.write_state({"status": "TEST_OK", "sim": "ABSENT"})

res = {
    "server_rfdb": deck_server.RFDB,
    "server_sent": deck_server.SENT,
    "server_acks": deck_server.ACKS_FILE,
    "server_ha_url": deck_server.HA_URL,
    "server_hermes_url": deck_server.HERMES_URL,
    "server_hb": list(deck_server.HEARTBEAT_TARGET),
    "sup_deck": deck_supervisor.DECK,
    "sup_log": deck_supervisor.LOG,
    "sup_ntp": deck_supervisor.NTP_HOST,
    "sup_daemons": deck_supervisor.DAEMONS,
    "wd_db": rf_watchdog.DB,
    "wd_out": rf_watchdog.OUT,
    "wd_ha_url": rf_watchdog.HA_URL,
    "col_db_exists": os.path.isfile(rf_collector.DB),
    "col_out": rf_collector.OUT,
    "dec_state_exists": os.path.isfile(lte_decode.STATE_F),
    "lte_watch_state_exists": os.path.isfile(lte_watch.STATE),
    "rndis_cidr": rndis_keep.RNDIS_CIDR,
    "rndis_ip": rndis_keep.RNDIS_IP,
}
print("PROBE_JSON:" + json.dumps(res))
"""
        env["REPO_DECK_DIR"] = DECK_DIR
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"Probe failed:\n{proc.stdout}\n{proc.stderr}")
        line = [ln for ln in proc.stdout.splitlines() if ln.startswith("PROBE_JSON:")][-1]
        res = json.loads(line[len("PROBE_JSON:"):])

        self.assertEqual(res["server_rfdb"], os.path.join(tmp_deck, "rf.db"))
        self.assertEqual(res["server_sent"], tmp_state)
        self.assertEqual(res["server_acks"], os.path.join(tmp_data, "acks.json"))
        self.assertEqual(res["server_ha_url"], "http://127.0.0.1:18123")
        self.assertEqual(res["server_hermes_url"], "http://127.0.0.1:18321")
        self.assertEqual(res["server_hb"], ["127.0.0.1", 18888])
        self.assertEqual(res["sup_deck"], tmp_deck)
        self.assertEqual(res["sup_log"], os.path.join(tmp_deck, "logs", "deck.log"))
        self.assertEqual(res["sup_ntp"], "127.0.0.1")
        for d in res["sup_daemons"]:
            self.assertTrue(d.startswith(tmp_deck + os.sep), d)
        self.assertEqual(res["wd_db"], os.path.join(tmp_deck, "rf.db"))
        self.assertEqual(res["wd_out"], os.path.join(tmp_state, "watchdog_state.json"))
        self.assertEqual(res["wd_ha_url"], "http://127.0.0.1:18123")
        self.assertTrue(res["col_db_exists"])
        self.assertEqual(res["col_out"], os.path.join(tmp_state, "deck_state.json"))
        self.assertTrue(res["dec_state_exists"])
        self.assertTrue(res["lte_watch_state_exists"])
        self.assertEqual(res["rndis_cidr"], "10.99.99.2/24")
        self.assertEqual(res["rndis_ip"], "10.99.99.2")

    def test_rf_watchdog_ha_push_uses_config_url_and_logs_errors_to_stderr(self):
        tmp_deck = os.path.join(self.tmpdir, "deck")
        os.makedirs(tmp_deck, exist_ok=True)
        ha_tok = "TEST_WATCHDOG_HA_TOKEN_98765"
        with open(os.path.join(tmp_deck, "ha_token"), "w", encoding="utf-8") as fh:
            fh.write(ha_tok + "\n")

        _MockHAStatesHandler.received.clear()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockHAStatesHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            env = dict(os.environ)
            env["DECK_CONFIG"] = os.path.join(self.tmpdir, "missing.env")
            env["DECK_DIR"] = tmp_deck
            env["DECK_HA_URL"] = f"http://127.0.0.1:{srv.server_port}"

            # 1. Successful push hits configured HA_URL with token
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    f"import sys; sys.path.insert(0, {DECK_DIR!r}); "
                    "import rf_watchdog; rf_watchdog.ha_push('sensor.rfdeck_alert', 'NEW_BSSID', {'sev': 'INFO'})",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(len(_MockHAStatesHandler.received), 1)
            req = _MockHAStatesHandler.received[0]
            self.assertEqual(req["path"], "/api/states/sensor.rfdeck_alert")
            self.assertEqual(req["authorization"], f"Bearer {ha_tok}")
            self.assertEqual(req["body"]["state"], "NEW_BSSID")

            # 2. Failed push logs error to stderr instead of swallowing silently
            env_bad = dict(env)
            env_bad["DECK_HA_URL"] = "http://127.0.0.1:1"
            proc_bad = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    f"import sys; sys.path.insert(0, {DECK_DIR!r}); "
                    "import rf_watchdog; rf_watchdog.ha_push('sensor.rfdeck_alert', 'ERR_TEST', {})",
                ],
                env=env_bad,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc_bad.returncode, 0)
            self.assertIn("ha_push failed", proc_bad.stderr)
            self.assertIn("sensor.rfdeck_alert", proc_bad.stderr)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_client_config_endpoint_and_map_injection_never_leak_secrets(self):
        orig_auth = deck_server.AUTH_TOKEN
        orig_hermes = deck_server.HERMES_URL
        orig_ha_tok_file = deck_server.HA_TOKEN_FILE

        secret_deck_tok = "SUPER_SECRET_DECK_AUTH_TOKEN_XYZ"
        secret_ha_tok = "SUPER_SECRET_HA_TOKEN_ABC"
        ha_tf = os.path.join(self.tmpdir, "ha_token")
        with open(ha_tf, "w", encoding="utf-8") as fh:
            fh.write(secret_ha_tok + "\n")

        deck_server.AUTH_TOKEN = secret_deck_tok
        deck_server.HERMES_URL = "http://10.55.55.5:8321"
        deck_server.HA_TOKEN_FILE = ha_tf

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
            conn.request("GET", "/api/config", headers={"Authorization": f"Bearer {secret_deck_tok}"})
            resp = conn.getresponse()
            body = resp.read().decode("utf-8")
            conn.close()

            self.assertEqual(resp.status, 200)
            data = json.loads(body)
            self.assertEqual(data["hermes_url"], "http://10.55.55.5:8321")
            self.assertEqual(data["ha_origin_placeholder"], "http://homeassistant.local:8123")
            self.assertNotIn(secret_deck_tok, body)
            self.assertNotIn(secret_ha_tok, body)

            # /map/?kiosk=1 injects __DECK_CONFIG__ with hermes_url and never leaks ha_token
            conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
            conn.request("GET", "/map/?kiosk=1", headers={"Authorization": f"Bearer {secret_deck_tok}"})
            resp = conn.getresponse()
            html_body = resp.read().decode("utf-8")
            conn.close()
            self.assertEqual(resp.status, 200)
            self.assertIn("window.__DECK_CONFIG__", html_body)
            self.assertIn("http://10.55.55.5:8321", html_body)
            self.assertNotIn(secret_ha_tok, html_body)
        finally:
            httpd.shutdown()
            httpd.server_close()
            deck_server.AUTH_TOKEN = orig_auth
            deck_server.HERMES_URL = orig_hermes
            deck_server.HA_TOKEN_FILE = orig_ha_tok_file

    def test_no_banned_ips_or_unconfigurable_paths_in_active_daemons(self):
        # Verify banned/stale IPs are gone
        for rel in ("deck/rf_watchdog.py", "deck/amap_es56.js"):
            src = open(os.path.join(REPO_ROOT, rel), "r", encoding="utf-8").read()
            self.assertNotIn("172.20.10.8:8123", src, rel)
            self.assertNotIn("192.168.0.127:8123", src, rel)

        # Verify active daemons contain zero unconfigurable /root/deck or /data/local/ literals in code
        active_daemons = (
            "deck/deck_server.py",
            "deck/deck_supervisor.py",
            "deck/rf_watchdog.py",
            "deck/rf_collector.py",
            "deck/lte_decode.py",
            "deck/lte/lte_watch.py",
            "deck/rndis_keep.py",
        )
        for rel in active_daemons:
            path = os.path.join(REPO_ROOT, rel)
            with open(path, "r", encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, 1):
                    code_part = line.split("#", 1)[0]
                    self.assertNotIn("/root/deck", code_part, f"{rel}:{lineno}: {line.strip()}")
                    self.assertNotIn("/data/local/", code_part, f"{rel}:{lineno}: {line.strip()}")


if __name__ == "__main__":
    unittest.main()
