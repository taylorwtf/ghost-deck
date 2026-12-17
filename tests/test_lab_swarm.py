#!/usr/bin/env python3
"""Unit and dual-process integration tests for the isolated LAN swarm spike (deck/lab/)."""

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAB_DIR = os.path.join(REPO_ROOT, "deck", "lab")
sys.path.insert(0, LAB_DIR)

import p2p_probe  # noqa: E402
import swarm_node  # noqa: E402


def _free_port(sock_type=socket.SOCK_STREAM):
    s = socket.socket(socket.AF_INET, sock_type)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _create_rf_db(path, wifi_rows=None, rssi_hist_rows=None, cell_rows=None, phy_rows=None, mib_rows=None):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS wifi(
            bssid TEXT, ssid TEXT, chan INTEGER, mhz INTEGER, rssi INTEGER,
            cipher TEXT, vendor TEXT, first REAL, last REAL, PRIMARY KEY(bssid)
        );
        CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT, ts REAL, v REAL);
        CREATE TABLE IF NOT EXISTS cells(ts REAL, sim TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS phy(ts REAL, rssi INTEGER);
        CREATE TABLE IF NOT EXISTS mib(ts REAL, json TEXT);
        """
    )
    if wifi_rows:
        conn.executemany("INSERT OR REPLACE INTO wifi VALUES(?,?,?,?,?,?,?,?,?)", wifi_rows)
    if rssi_hist_rows:
        conn.executemany("INSERT INTO rssi_hist VALUES(?,?,?)", rssi_hist_rows)
    if cell_rows:
        conn.executemany("INSERT INTO cells VALUES(?,?,?)", cell_rows)
    if phy_rows:
        conn.executemany("INSERT INTO phy VALUES(?,?)", phy_rows)
    if mib_rows:
        conn.executemany("INSERT INTO mib VALUES(?,?)", mib_rows)
    conn.commit()
    conn.close()


def _wait_for_json_condition(path, predicate, timeout=10.0, interval=0.2):
    deadline = time.time() + timeout
    last_data = None
    while time.time() < deadline:
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                last_data = data
                if predicate(data):
                    return data
            except (OSError, ValueError):
                pass
        time.sleep(interval)
    return last_data


def _http_get(url, token=None):
    headers = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = body
        return exc.code, parsed


class TestLabSwarmUnit(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_swarm_unit_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_deterministic_node_id_and_override(self):
        id1 = swarm_node.derive_node_id()
        id2 = swarm_node.derive_node_id()
        self.assertEqual(id1, id2)
        self.assertTrue(id1.startswith("node-"))
        self.assertEqual(len(id1), len("node-") + 12)
        self.assertEqual(swarm_node.derive_node_id("tablet-alpha"), "tablet-alpha")

    def test_fail_closed_without_lab_token(self):
        missing_file = os.path.join(self.tmpdir, "no_such_token")
        empty_file = os.path.join(self.tmpdir, "empty_token")
        with open(empty_file, "w", encoding="utf-8") as fh:
            fh.write("   \n")

        orig_env = os.environ.pop("SWARM_AUTH_TOKEN", None)
        try:
            with self.assertRaises(RuntimeError):
                swarm_node.init_lab_token(bind_host="0.0.0.0", token=None, token_file=missing_file)
            with self.assertRaises(RuntimeError):
                swarm_node.init_lab_token(bind_host="127.0.0.1", token=None, token_file=missing_file)
            with self.assertRaises(RuntimeError):
                swarm_node.init_lab_token(bind_host="0.0.0.0", token=None, token_file=empty_file)
        finally:
            if orig_env is not None:
                os.environ["SWARM_AUTH_TOKEN"] = orig_env

    def test_subprocess_fails_closed_on_non_loopback_without_token(self):
        missing_file = os.path.join(self.tmpdir, "missing_token")
        env = dict(os.environ)
        env.pop("SWARM_AUTH_TOKEN", None)
        proc = subprocess.run(
            [
                sys.executable,
                os.path.join(LAB_DIR, "swarm_node.py"),
                "--bind-host",
                "0.0.0.0",
                "--token-file",
                missing_file,
                "--once",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Refusing to start swarm lab node", proc.stderr)

    def test_http_auth_401_on_non_loopback_and_200_with_token(self):
        rf_db = os.path.join(self.tmpdir, "rf.db")
        state_db = os.path.join(self.tmpdir, "lab.db")
        status_file = os.path.join(self.tmpdir, "status.json")
        _create_rf_db(rf_db)

        token = "lab-secret-token-987654321"
        node = swarm_node.SwarmNode(
            node_id="node-auth-test",
            auth_token=token,
            rf_db=rf_db,
            state_db=state_db,
            status_file=status_file,
            bind_host="0.0.0.0",
            udp_port=0,
            http_port=0,
            beacon_interval=60.0,
            sync_interval=60.0,
        )
        node.start()
        try:
            base = f"http://127.0.0.1:{node.http_port}"
            for path in ("/lab/swarm/delta", "/lab/swarm/status", "/lab/swarm/health"):
                code, _ = _http_get(base + path, token=None)
                self.assertEqual(code, 401, f"Expected 401 without token for {path}")
                code, _ = _http_get(base + path, token="wrong-token")
                self.assertEqual(code, 401, f"Expected 401 with wrong token for {path}")
                code, body = _http_get(base + path, token=token)
                self.assertEqual(code, 200, f"Expected 200 with valid token for {path}")
                self.assertIsInstance(body, dict)
        finally:
            node.stop()

    def test_clock_alignment_metadata_and_skew_flagging(self):
        now = time.time()
        rf_db = os.path.join(self.tmpdir, "rf.db")
        state_db = os.path.join(self.tmpdir, "lab.db")
        status_file = os.path.join(self.tmpdir, "status.json")
        decode_state = os.path.join(self.tmpdir, "decode_state.json")
        sup_log = os.path.join(self.tmpdir, "deck.log")

        _create_rf_db(
            rf_db,
            wifi_rows=[
                ("aa:bb:cc:dd:ee:01", "CORP-AP", 6, 2437, -55, "WPA2", "Cisco", now - 5, now),
            ],
        )
        with open(decode_state, "w", encoding="utf-8") as fh:
            json.dump({"qc_offset": 0.4}, fh)
        with open(sup_log, "w", encoding="utf-8") as fh:
            fh.write(f"[SUP] NTP step to {int(now - 120)}\n")

        # Start a tiny fake peer HTTP server with a 12-second shifted wall_ts
        skewed_token = "skew-test-token"
        skewed_payload = {
            "proto": swarm_node.PROTO_VERSION,
            "node_id": "node-skewed-peer",
            "clock": {
                "wall_ts": now - 12.0,
                "qc_offset": 0.5,
                "sntp_status": "UNVERIFIED_OFFLINE",
                "sntp_last_step_ts": None,
            },
            "wifi": [
                {
                    "bssid": "aa:bb:cc:dd:ee:01",
                    "ssid": "CORP-AP",
                    "chan": 6,
                    "mhz": 2437,
                    "rssi": -68.0,
                    "ts": now - 1.0,
                }
            ],
            "rssi_hist": [],
            "lte_cells": [],
            "lte_phy": [],
            "lte_mib": [],
            "watermark": {"wifi_ts": now - 1.0, "lte_ts": 0.0},
            "rf_db_available": True,
        }

        class SkewedHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                raw = json.dumps(skewed_payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        peer_srv = ThreadingHTTPServer(("127.0.0.1", 0), SkewedHandler)
        peer_port = peer_srv.server_address[1]
        t = threading.Thread(target=peer_srv.serve_forever, daemon=True)
        t.start()

        try:
            node = swarm_node.SwarmNode(
                node_id="node-local",
                auth_token=skewed_token,
                rf_db=rf_db,
                state_db=state_db,
                status_file=status_file,
                decode_state=decode_state,
                supervisor_log=sup_log,
                skew_threshold=2.0,
            )
            delta_out = node.build_delta_response()
            self.assertEqual(delta_out["clock"]["qc_offset"], 0.4)
            self.assertEqual(delta_out["clock"]["sntp_status"], "DISCIPLINED")
            self.assertEqual(delta_out["clock"]["sntp_last_step_ts"], float(int(now - 120)))

            node.store.record_beacon(
                node_id="node-skewed-peer",
                host="127.0.0.1",
                http_port=peer_port,
                clock_meta=skewed_payload["clock"],
                watermark=skewed_payload["watermark"],
            )
            status = node.run_sync_cycle()
            self.assertEqual(status["state"], "SWARM_ACTIVE")
            self.assertEqual(len(status["rssi_deltas"]), 1)
            d = status["rssi_deltas"][0]
            self.assertEqual(d["target_key"], "aa:bb:cc:dd:ee:01")
            self.assertEqual(d["rssi_delta"], 13.0)  # -55 - (-68) = +13.0
            self.assertTrue(d["skew_flagged"])
            self.assertGreater(d["clock_skew_s"], 10.0)
        finally:
            peer_srv.shutdown()
            peer_srv.server_close()

    def test_p2p_probe_parser_and_off_device_standby(self):
        sample_iw = (
            "Wiphy phy0\n"
            "\tSupported interface modes:\n"
            "\t\t * IBSS\n"
            "\t\t * managed\n"
            "\t\t * P2P-client\n"
            "\t\t * P2P-GO\n"
            "\tvalid interface combinations:\n"
            "\t\t * #{ managed } <= 1, #{ P2P-client, P2P-GO } <= 1, total <= 2, #channels <= 1\n"
        )
        caps = p2p_probe.parse_iw_phy_capabilities(sample_iw)
        self.assertTrue(caps["supports_p2p_with_managed"])
        self.assertFalse(caps["supports_ibss_with_managed"])

        report = p2p_probe.run_probe(
            wpa_sock=os.path.join(self.tmpdir, "missing_wlan0"),
            active_p2p_test=False,
            poll_count=1,
            poll_interval=0.0,
        )
        self.assertEqual(report["state"], "STANDBY")
        self.assertEqual(report["feasible"], "UNVERIFIED_OFF_DEVICE")


class TestLabSwarmDualProcess(unittest.TestCase):
    """End-to-end dual-process integration tests for real-signal sync, STANDBY, and self-healing."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_swarm_e2e_")
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=5)
            for stream in (p.stdout, p.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _spawn_node(self, node_id, udp_port, http_port, target_udp_port, token_file, rf_db, state_db, status_file,
                    decode_state, sup_log, peer_ttl=15.0):
        cmd = [
            sys.executable,
            "-u",
            os.path.join(LAB_DIR, "swarm_node.py"),
            "--node-id", node_id,
            "--bind-host", "127.0.0.1",
            "--advertise-host", "127.0.0.1",
            "--udp-port", str(udp_port),
            "--http-port", str(http_port),
            "--token-file", token_file,
            "--rf-db", rf_db,
            "--state-db", state_db,
            "--status-file", status_file,
            "--decode-state", decode_state,
            "--supervisor-log", sup_log,
            "--beacon-interval", "0.3",
            "--sync-interval", "0.4",
            "--peer-ttl", str(peer_ttl),
        ]
        if target_udp_port is not None:
            cmd.extend(["--beacon-targets", f"127.0.0.1:{target_udp_port}"])
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(proc)
        return proc

    def test_solo_node_reports_standby_zero_mock(self):
        token_file = os.path.join(self.tmpdir, "swarm_token")
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("solo-lab-token-12345\n")
        status_file = os.path.join(self.tmpdir, "solo_status.json")
        state_db = os.path.join(self.tmpdir, "solo_lab.db")
        missing_rf_db = os.path.join(self.tmpdir, "does_not_exist_rf.db")

        udp_p = _free_port(socket.SOCK_DGRAM)
        http_p = _free_port(socket.SOCK_STREAM)
        unused_target = _free_port(socket.SOCK_DGRAM)

        self._spawn_node(
            node_id="node-solo",
            udp_port=udp_p,
            http_port=http_p,
            target_udp_port=unused_target,
            token_file=token_file,
            rf_db=missing_rf_db,
            state_db=state_db,
            status_file=status_file,
            decode_state=os.path.join(self.tmpdir, "no_decode.json"),
            sup_log=os.path.join(self.tmpdir, "no_sup.log"),
        )

        st = _wait_for_json_condition(status_file, lambda d: d.get("node_id") == "node-solo", timeout=6.0)
        self.assertIsNotNone(st)
        self.assertEqual(st["state"], "STANDBY")
        self.assertEqual(st["active_peer_count"], 0)
        self.assertEqual(st["active_peers"], [])
        self.assertEqual(st["rssi_deltas"], [])
        self.assertFalse(st["rf_db_available"])
        # Confirm read-only mode never created missing rf.db
        self.assertFalse(os.path.exists(missing_rf_db))

    def test_dual_process_discovery_delta_sync_and_self_healing(self):
        now = time.time()
        token_file = os.path.join(self.tmpdir, "swarm_token")
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("dual-lab-shared-secret-abcdef\n")

        rf_a = os.path.join(self.tmpdir, "rf_a.db")
        rf_b = os.path.join(self.tmpdir, "rf_b.db")
        state_a = os.path.join(self.tmpdir, "lab_a.db")
        state_b = os.path.join(self.tmpdir, "lab_b.db")
        status_a = os.path.join(self.tmpdir, "status_a.json")
        status_b = os.path.join(self.tmpdir, "status_b.json")
        dec_a = os.path.join(self.tmpdir, "dec_a.json")
        dec_b = os.path.join(self.tmpdir, "dec_b.json")
        sup_log = os.path.join(self.tmpdir, "deck.log")

        with open(dec_a, "w", encoding="utf-8") as fh:
            json.dump({"qc_offset": 0.2}, fh)
        with open(dec_b, "w", encoding="utf-8") as fh:
            json.dump({"qc_offset": 0.3}, fh)
        with open(sup_log, "w", encoding="utf-8") as fh:
            fh.write(f"[SUP] NTP step to {int(now - 60)}\n")

        # Shared Wi-Fi BSSID (aa:bb:cc:11:22:33): A=-52, B=-67 -> delta_A = +15.0, delta_B = -15.0
        # Unique Wi-Fi BSSIDs: should NOT appear in rssi_deltas
        # Shared LTE PCI 208 / EARFCN 2000: A phy=-84, B phy=-96 -> delta_A = +12.0, delta_B = -12.0
        _create_rf_db(
            rf_a,
            wifi_rows=[
                ("aa:bb:cc:11:22:33", "SHARED-AP", 1, 2412, -52, "WPA2", "Ubiquiti", now - 20, now - 2),
                ("11:22:33:44:55:aa", "ONLY-A", 11, 2462, -70, "WPA2", "Netgear", now - 20, now - 2),
            ],
            rssi_hist_rows=[("w:aa:bb:cc:11:22:33", now - 2, -52.0)],
            cell_rows=[
                (now - 2, "ABSENT", json.dumps([{"pci": 208, "earfcn": 2000, "src": "diag", "ch": "BCCH_BCH", "t": now - 2}]))
            ],
            phy_rows=[(now - 2, -84)],
            mib_rows=[(now - 2, json.dumps({"dl_bw": "n25", "phich_res": "oneSixth"}))],
        )
        _create_rf_db(
            rf_b,
            wifi_rows=[
                ("aa:bb:cc:11:22:33", "SHARED-AP", 1, 2412, -67, "WPA2", "Ubiquiti", now - 20, now - 1),
                ("99:88:77:66:55:bb", "ONLY-B", 6, 2437, -75, "WPA2", "TP-Link", now - 20, now - 1),
            ],
            rssi_hist_rows=[("w:aa:bb:cc:11:22:33", now - 1, -67.0)],
            cell_rows=[
                (now - 1, "ABSENT", json.dumps([{"pci": 208, "earfcn": 2000, "src": "diag", "ch": "BCCH_BCH", "t": now - 1}]))
            ],
            phy_rows=[(now - 1, -96)],
            mib_rows=[(now - 1, json.dumps({"dl_bw": "n25", "phich_res": "oneSixth"}))],
        )

        udp_a = _free_port(socket.SOCK_DGRAM)
        http_a = _free_port(socket.SOCK_STREAM)
        udp_b = _free_port(socket.SOCK_DGRAM)
        http_b = _free_port(socket.SOCK_STREAM)

        self._spawn_node("node-alpha", udp_a, http_a, udp_b, token_file, rf_a, state_a, status_a, dec_a, sup_log, peer_ttl=1.8)
        proc_b = self._spawn_node("node-beta", udp_b, http_b, udp_a, token_file, rf_b, state_b, status_b, dec_b, sup_log, peer_ttl=1.8)

        # 1. Both nodes discover each other and compute accurate Wi-Fi + LTE RSSI deltas
        st_a = _wait_for_json_condition(
            status_a,
            lambda d: d.get("state") == "SWARM_ACTIVE" and len(d.get("rssi_deltas") or []) == 2,
            timeout=10.0,
        )
        st_b = _wait_for_json_condition(
            status_b,
            lambda d: d.get("state") == "SWARM_ACTIVE" and len(d.get("rssi_deltas") or []) == 2,
            timeout=10.0,
        )
        self.assertIsNotNone(st_a)
        self.assertIsNotNone(st_b)
        self.assertEqual(st_a["state"], "SWARM_ACTIVE")
        self.assertEqual(st_b["state"], "SWARM_ACTIVE")

        deltas_a = {(d["kind"], d["target_key"]): d for d in st_a["rssi_deltas"]}
        self.assertIn(("wifi", "aa:bb:cc:11:22:33"), deltas_a)
        self.assertIn(("lte", "pci:208:earfcn:2000"), deltas_a)
        self.assertEqual(deltas_a[("wifi", "aa:bb:cc:11:22:33")]["rssi_delta"], 15.0)
        self.assertEqual(deltas_a[("lte", "pci:208:earfcn:2000")]["rssi_delta"], 12.0)
        self.assertFalse(deltas_a[("wifi", "aa:bb:cc:11:22:33")]["skew_flagged"])

        deltas_b = {(d["kind"], d["target_key"]): d for d in st_b["rssi_deltas"]}
        self.assertEqual(deltas_b[("wifi", "aa:bb:cc:11:22:33")]["rssi_delta"], -15.0)
        self.assertEqual(deltas_b[("lte", "pci:208:earfcn:2000")]["rssi_delta"], -12.0)

        # Record watermark before killing Node B
        wm_before = st_a["active_peers"][0]["sync_watermark"]["wifi_ts"]
        self.assertGreater(wm_before, 0.0)

        # 2. Kill Node B -> Node A expires Node B after peer_ttl and transitions to STANDBY
        proc_b.terminate()
        proc_b.wait(timeout=5)

        st_a_expired = _wait_for_json_condition(
            status_a,
            lambda d: d.get("state") == "STANDBY" and d.get("active_peer_count") == 0,
            timeout=8.0,
        )
        self.assertIsNotNone(st_a_expired)
        self.assertEqual(st_a_expired["state"], "STANDBY")
        self.assertEqual(st_a_expired["rssi_deltas"], [])
        self.assertEqual(st_a_expired["local_counts"]["wifi"], 2)

        # 3. Update Node B's rf.db with a newer RSSI (-60 instead of -67) and restart Node B
        later = time.time()
        conn_b = sqlite3.connect(rf_b)
        conn_b.execute(
            "UPDATE wifi SET rssi=?, last=? WHERE bssid=?",
            (-60, later, "aa:bb:cc:11:22:33"),
        )
        conn_b.commit()
        conn_b.close()

        self._spawn_node("node-beta", udp_b, http_b, udp_a, token_file, rf_b, state_b, status_b, dec_b, sup_log, peer_ttl=1.8)

        # Node A rediscovers Node B, pulls incremental delta from preserved watermark, updates delta to -52 - (-60) = +8.0
        st_a_reconnected = _wait_for_json_condition(
            status_a,
            lambda d: (
                d.get("state") == "SWARM_ACTIVE"
                and any(
                    r["target_key"] == "aa:bb:cc:11:22:33" and r["rssi_delta"] == 8.0
                    for r in (d.get("rssi_deltas") or [])
                )
            ),
            timeout=10.0,
        )
        self.assertIsNotNone(st_a_reconnected)
        self.assertEqual(st_a_reconnected["state"], "SWARM_ACTIVE")
        wm_after = st_a_reconnected["active_peers"][0]["sync_watermark"]["wifi_ts"]
        self.assertGreater(wm_after, wm_before)


if __name__ == "__main__":
    unittest.main()
