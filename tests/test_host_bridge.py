#!/usr/bin/env python3
"""Unit and integration tests for the host Android bridge daemon and chroot daemons."""

import io
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
BOOT_DIR = os.path.join(REPO_ROOT, "boot")
HOST_BRIDGE_SH = os.path.join(BOOT_DIR, "host_bridge.sh")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import gnss_log  # noqa: E402
import host_bridge_client  # noqa: E402
import rf_collector  # noqa: E402
import talk_ptt  # noqa: E402


def _write_exec(path, content):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.chmod(path, 0o755)


def _wait_until(pred, timeout=6.0, step=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        val = pred()
        if val:
            return val
        time.sleep(step)
    return None


class TestStaticHostPathAudit(unittest.TestCase):
    def test_zero_direct_host_paths_in_chroot_daemons(self):
        targets = [
            os.path.join(DECK_DIR, "deck_server.py"),
            os.path.join(DECK_DIR, "rf_collector.py"),
            os.path.join(DECK_DIR, "gnss_log.py"),
            os.path.join(DECK_DIR, "talk_ptt.py"),
        ]
        forbidden = re.compile(r"(/system/bin/|/data/adb/modules/|/data/local/linux/)")
        for path in targets:
            with open(path, "r", encoding="utf-8") as fh:
                content = fh.read()
            matches = forbidden.findall(content)
            self.assertEqual(
                matches,
                [],
                f"Found forbidden host path reference(s) in {path}: {matches}",
            )


class TestHostBridgeIntegration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_bridge_test_")
        self.bridge_dir = os.path.join(self.tmpdir, "bridge")
        self.mock_bin = os.path.join(self.tmpdir, "bin")
        self.sent_dir = os.path.join(self.tmpdir, "edge-core")
        self.talk_dir = os.path.join(self.tmpdir, "talk")
        self.action_log = os.path.join(self.tmpdir, "host_actions.log")
        os.makedirs(self.mock_bin, exist_ok=True)
        os.makedirs(self.sent_dir, exist_ok=True)
        os.makedirs(self.talk_dir, exist_ok=True)

        self.guard_script = os.path.join(self.tmpdir, "guard.sh")
        _write_exec(
            self.guard_script,
            f"#!/bin/sh\necho 'guard.sh' >> '{self.action_log}'\nexit 0\n",
        )

        self.chroot_up_script = os.path.join(self.tmpdir, "chroot-up.sh")
        _write_exec(
            self.chroot_up_script,
            f"#!/bin/sh\necho 'chroot-up.sh' >> '{self.action_log}'\nexit 0\n",
        )

        self.service_sh = os.path.join(self.tmpdir, "service.sh")
        _write_exec(self.service_sh, "#!/system/bin/sh\necho stage2\n")

        self.mock_dumpsys = os.path.join(self.mock_bin, "dumpsys")
        _write_exec(
            self.mock_dumpsys,
            """#!/bin/sh
if [ "$1" = "wifi" ]; then
  cat <<'EOF'
mWifiInfo SSID: TestNet, BSSID: aa:bb:cc:dd:ee:01, rssi[-54], link speed: 72
    BSSID              Frequency   RSSI  Age(sec)  SSID                                 Flags
  aa:bb:cc:dd:ee:01       2412     -54     1.2     TestNet                              [WPA2-PSK]
  11:22:33:44:55:66       5180     -67     2.4     Office 5G                            [WPA2-PSK]
EOF
  exit 0
fi
if [ "$1" = "location" ]; then
  cat <<'EOF'
Location Manager State:
  Last Known Locations:
    gps: Location[gps 37.774900,-122.419400 hAcc=8 et=+1h0m0s alt=15.5 vel=1.2 provider=gps lat=37.7749 lon=-122.4194 alt=15.5 speed=1.2 accuracy=8.0 time=2026-12-17 12:00:00]
  Last Known Locations Coarse Intervals:
    gps: none
EOF
  exit 0
fi
exit 1
""",
        )

        self.mock_am = os.path.join(self.mock_bin, "am")
        _write_exec(
            self.mock_am,
            f"#!/bin/sh\necho \"am $*\" >> '{self.action_log}'\nexit 0\n",
        )

        self.mock_input = os.path.join(self.mock_bin, "input")
        _write_exec(
            self.mock_input,
            f"#!/bin/sh\necho \"input $*\" >> '{self.action_log}'\nexit 0\n",
        )

        self.mock_wm = os.path.join(self.mock_bin, "wm")
        _write_exec(
            self.mock_wm,
            f"#!/bin/sh\necho \"wm $*\" >> '{self.action_log}'\nexit 0\n",
        )

        self.mock_pkill = os.path.join(self.mock_bin, "pkill")
        _write_exec(
            self.mock_pkill,
            f"#!/bin/sh\necho \"pkill $*\" >> '{self.action_log}'\nexit 0\n",
        )

        self.mock_tinycap = os.path.join(self.mock_bin, "tinycap")
        _write_exec(
            self.mock_tinycap,
            f"""#!/bin/sh
OUT="$1"
echo "tinycap $*" >> '{self.action_log}'
printf 'RIFF____WAVEfmt MOCKWAVDATA' > "$OUT"
trap 'exit 0' INT TERM
while true; do sleep 1; done
""",
        )

        self._orig_env_bridge = os.environ.get("DECK_HOST_BRIDGE_DIR")
        os.environ["DECK_HOST_BRIDGE_DIR"] = self.bridge_dir

        self.bridge_proc = None

    def _start_bridge(self, extra_env=None):
        env = dict(os.environ)
        env.update(
            {
                "BRIDGE_DIR": self.bridge_dir,
                "BRIDGE_EXPECTED_UID": str(os.getuid()),
                "SENT_DIR": self.sent_dir,
                "TALK_HOST_DIR": self.talk_dir,
                "GUARD_SCRIPT": self.guard_script,
                "CHROOT_UP_SCRIPT": self.chroot_up_script,
                "STAGE2_SERVICE_SH": self.service_sh,
                "BIN_SH": "/bin/sh",
                "BIN_DUMPSYS": self.mock_dumpsys,
                "BIN_AM": self.mock_am,
                "BIN_INPUT": self.mock_input,
                "BIN_WM": self.mock_wm,
                "BIN_TINYCAP": self.mock_tinycap,
                "BIN_PKILL": self.mock_pkill,
                "WIFI_POLL_S": "1",
                "LOCATION_POLL_S": "1",
                "KIOSK_SLEEP_S": "0",
                "RESTART_DELAY_S": "1",
                "LOOP_SLEEP_S": "0.1",
            }
        )
        if extra_env:
            env.update(extra_env)
        self.bridge_proc = subprocess.Popen(
            ["/bin/sh", HOST_BRIDGE_SH],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        alive = _wait_until(lambda: host_bridge_client.is_bridge_alive(self.bridge_dir)[0], timeout=5.0)
        self.assertTrue(alive, "Host bridge did not publish LIVE bridge_status.json")

    def _stop_bridge(self):
        if self.bridge_proc is not None:
            if self.bridge_proc.poll() is None:
                self.bridge_proc.terminate()
                try:
                    self.bridge_proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.bridge_proc.kill()
                    self.bridge_proc.wait(timeout=3)
            if self.bridge_proc.stdout:
                self.bridge_proc.stdout.close()
            if self.bridge_proc.stderr:
                self.bridge_proc.stderr.close()
        self.bridge_proc = None

    def tearDown(self):
        self._stop_bridge()
        if self._orig_env_bridge is None:
            os.environ.pop("DECK_HOST_BRIDGE_DIR", None)
        else:
            os.environ["DECK_HOST_BRIDGE_DIR"] = self._orig_env_bridge
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _read_action_log(self):
        if not os.path.exists(self.action_log):
            return ""
        with open(self.action_log, "r", encoding="utf-8") as fh:
            return fh.read()

    def test_allowlist_and_security_rejections(self):
        self._start_bridge()
        req_dir = os.path.join(self.bridge_dir, "requests")
        resp_dir = os.path.join(self.bridge_dir, "responses")

        # 1. Unknown action rejected
        req_path = os.path.join(req_dir, "bad_act.json")
        with open(req_path, "w", encoding="utf-8") as fh:
            json.dump({"id": "bad_act", "action": "exec_root_shell"}, fh)
        os.chmod(req_path, 0o600)
        resp_file = os.path.join(resp_dir, "bad_act.json")
        self.assertTrue(_wait_until(lambda: os.path.isfile(resp_file)))
        with open(resp_file, "r", encoding="utf-8") as fh:
            resp = json.load(fh)
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"], "unknown_action")

        # 2. Arbitrary shell command key rejected
        pwn_marker = os.path.join(self.tmpdir, "pwned")
        req_path2 = os.path.join(req_dir, "bad_cmd.json")
        with open(req_path2, "w", encoding="utf-8") as fh:
            json.dump({"id": "bad_cmd", "action": "reload_kiosk", "cmd": f"touch {pwn_marker}"}, fh)
        os.chmod(req_path2, 0o600)
        resp_file2 = os.path.join(resp_dir, "bad_cmd.json")
        self.assertTrue(_wait_until(lambda: os.path.isfile(resp_file2)))
        with open(resp_file2, "r", encoding="utf-8") as fh:
            resp2 = json.load(fh)
        self.assertFalse(resp2["ok"])
        self.assertEqual(resp2["error"], "forbidden_key")
        self.assertFalse(os.path.exists(pwn_marker))

        # 3. Symlinked request file rejected without following
        target = os.path.join(self.tmpdir, "real_req.json")
        with open(target, "w", encoding="utf-8") as fh:
            json.dump({"id": "sym_req", "action": "reload_kiosk"}, fh)
        sym_req = os.path.join(req_dir, "sym_req.json")
        os.symlink(target, sym_req)
        self.assertTrue(_wait_until(lambda: not os.path.lexists(sym_req)))
        self.assertTrue(os.path.exists(target))
        self.assertNotIn("am force-stop", self._read_action_log())

        # 4. Path-traversal ptt_start filename rejected
        res_bad_ptt = host_bridge_client.enqueue_action(
            "ptt_start", {"filename": "../escape.wav"}, bridge_dir=self.bridge_dir, wait=True, timeout=4.0
        )
        self.assertFalse(res_bad_ptt["ok"])
        self.assertEqual(res_bad_ptt["error"], "invalid_filename")

        # 5. Invalid guard_toggle value rejected
        res_bad_guard = host_bridge_client.enqueue_action(
            "guard_toggle", {"value": "off; id"}, bridge_dir=self.bridge_dir, wait=True, timeout=4.0
        )
        self.assertFalse(res_bad_guard["ok"])
        self.assertEqual(res_bad_guard["error"], "invalid_guard_value")

    def test_timeout_prevents_stalling_queue(self):
        slow_dumpsys = os.path.join(self.mock_bin, "slow_dumpsys")
        _write_exec(slow_dumpsys, "#!/bin/sh\nsleep 10\n")
        self._start_bridge(
            extra_env={
                "BIN_DUMPSYS": slow_dumpsys,
                "DUMPSYS_TIMEOUT_S": "1",
                "WIFI_POLL_S": "60",
                "LOCATION_POLL_S": "60",
            }
        )
        # Wait for the initial timed-out snapshot to be written
        wifi_snap = os.path.join(self.bridge_dir, "snapshots", "wifi.json")
        self.assertTrue(_wait_until(lambda: os.path.isfile(wifi_snap), timeout=5.0))
        with open(wifi_snap, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"], "dumpsys_wifi_timeout")

        # Queue is still responsive after timeout
        res = host_bridge_client.enqueue_action(
            "reload_kiosk", bridge_dir=self.bridge_dir, wait=True, timeout=4.0
        )
        self.assertTrue(res["ok"])

    def test_non_blocking_restart_chroot_via_http_api(self):
        self._start_bridge()
        orig_token = deck_server.AUTH_TOKEN
        deck_server.AUTH_TOKEN = "bridge-test-token-1234567890"
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            payload = json.dumps({"action": "restart_chroot"}).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/action",
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {deck_server.AUTH_TOKEN}",
                    "Origin": f"http://127.0.0.1:{port}",
                },
                method="POST",
            )
            t0 = time.time()
            with urllib.request.urlopen(req, timeout=5) as resp:
                dt = time.time() - t0
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(body["ok"])
            self.assertTrue(body["queued"])
            self.assertEqual(body["action"], "restart_chroot")
            # Must return immediately before RESTART_DELAY_S (1s) elapses
            self.assertLess(dt, 0.8)
            self.assertNotIn("chroot-up.sh", self._read_action_log())

            # Host bridge then executes pkill + chroot-up.sh asynchronously
            self.assertTrue(
                _wait_until(lambda: "chroot-up.sh" in self._read_action_log(), timeout=5.0)
            )
            log_text = self._read_action_log()
            self.assertIn("pkill -f deck_server", log_text)
            self.assertIn("chroot-up.sh", log_text)
        finally:
            httpd.shutdown()
            httpd.server_close()
            deck_server.AUTH_TOKEN = orig_token

    def test_end_to_end_actions_and_snapshots(self):
        self._start_bridge()
        orig_token = deck_server.AUTH_TOKEN
        deck_server.AUTH_TOKEN = "bridge-test-token-1234567890"
        try:
            # Wait for wifi and location snapshots
            self.assertTrue(
                _wait_until(
                    lambda: host_bridge_client.read_snapshot("wifi", self.bridge_dir)[1] == "LIVE"
                    and host_bridge_client.read_snapshot("location", self.bridge_dir)[1] == "LIVE",
                    timeout=5.0,
                )
            )

            # 1. deck_server.wifi() fallback reads host bridge snapshot
            real_open = open

            def _open_no_wireless(path, *a, **kw):
                if path == "/proc/net/wireless":
                    raise OSError("missing")
                return real_open(path, *a, **kw)

            with mock.patch("builtins.open", side_effect=_open_no_wireless):
                w = deck_server.wifi()
            self.assertEqual(w["rssi"], -54)
            self.assertEqual(w["src"], "host_bridge")

            # 2. rf_collector.wifi_poll() fallback populates sqlite DB from host bridge snapshot
            rf_db_path = os.path.join(self.tmpdir, "rf.db")
            orig_db = rf_collector.DB
            rf_collector.DB = rf_db_path
            try:
                db = rf_collector.db_init()
                st = {}
                with mock.patch.object(rf_collector, "wpa", return_value="ERR no socket"):
                    rf_collector.wifi_poll(db, {}, st)
                self.assertEqual(st["wifi"], "LIVE")
                self.assertEqual(st["wifi_networks"], 2)
                self.assertEqual(st["wifi_src"], "host_bridge")
                rows = db.execute("SELECT bssid, mhz, rssi, ssid FROM wifi ORDER BY bssid").fetchall()
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0], ("11:22:33:44:55:66", 5180, -67, "Office 5G"))
                self.assertEqual(rows[1], ("aa:bb:cc:dd:ee:01", 2412, -54, "TestNet"))
                db.close()
            finally:
                rf_collector.DB = orig_db

            # 3. gnss_log.poll_once() reads location snapshot and writes fix to jsonl + rf.db
            orig_gnss_db = gnss_log.RFDB
            gnss_log.RFDB = rf_db_path
            try:
                buf = io.StringIO()
                gstate = {}
                res_gnss = gnss_log.poll_once(buf, gstate, now=time.time())
                self.assertEqual(res_gnss, "FIX")
                rec = json.loads(buf.getvalue().strip())
                self.assertEqual(rec["type"], "fix")
                self.assertEqual(rec["src"], "host_bridge")
                self.assertAlmostEqual(rec["lat"], 37.7749, places=4)
                self.assertAlmostEqual(rec["lon"], -122.4194, places=4)
            finally:
                gnss_log.RFDB = orig_gnss_db

            # 4. reload_kiosk & kiosk_recover
            r_kiosk = deck_server.do_action({"action": "reload_kiosk"}, auth_token=deck_server.AUTH_TOKEN)
            self.assertTrue(r_kiosk["ok"])
            self.assertTrue(r_kiosk["queued"])
            r_rec = host_bridge_client.enqueue_action("kiosk_recover", bridge_dir=self.bridge_dir, wait=True)
            self.assertTrue(r_rec["ok"])
            self.assertTrue(_wait_until(lambda: "wm dismiss-keyguard" in self._read_action_log()))
            log_text = self._read_action_log()
            self.assertIn("am force-stop com.local.deckkiosk", log_text)
            self.assertIn("input keyevent 224", log_text)
            self.assertIn("am start -n com.local.deckkiosk/.MainActivity", log_text)

            # 5. guard_toggle on and off
            r_gon = deck_server.do_action({"action": "guard_toggle", "value": "on"}, auth_token=deck_server.AUTH_TOKEN)
            self.assertTrue(r_gon["ok"])
            self.assertIn("guard.sh", self._read_action_log())
            r_goff = deck_server.do_action({"action": "guard_toggle", "value": "off"}, auth_token=deck_server.AUTH_TOKEN)
            self.assertTrue(r_goff["ok"])
            with open(os.path.join(self.sent_dir, "guard.state"), "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), "off 0 now")

            # 6. persist_decode idempotent update
            r_pd1 = deck_server.do_action({"action": "persist_decode"}, auth_token=deck_server.AUTH_TOKEN)
            self.assertTrue(r_pd1["ok"])
            self.assertTrue(r_pd1["updated"])
            r_pd2 = deck_server.do_action({"action": "persist_decode"}, auth_token=deck_server.AUTH_TOKEN)
            self.assertTrue(r_pd2["ok"])
            self.assertFalse(r_pd2["updated"])
            with open(self.service_sh, "r", encoding="utf-8") as fh:
                self.assertIn("lte_decode", fh.read())

            # 7. talk_ptt start_rec / stop_rec via host bridge
            orig_talk_dir = talk_ptt.TALK_DIR
            orig_talk_jsonl = talk_ptt.TALK_JSONL
            orig_alerts = talk_ptt.ALERTS
            talk_ptt.TALK_DIR = self.talk_dir
            talk_ptt.TALK_JSONL = os.path.join(self.tmpdir, "talk.jsonl")
            talk_ptt.ALERTS = os.path.join(self.tmpdir, "alerts.jsonl")
            talk_ptt.active = False
            try:
                now = 1700001234.0
                r_start = talk_ptt.start_rec(now)
                self.assertTrue(r_start["ok"])
                self.assertTrue(talk_ptt.active)
                wav_path = os.path.join(self.talk_dir, "talk_1700001234.wav")
                self.assertTrue(_wait_until(lambda: os.path.isfile(wav_path), timeout=3.0))
                r_stop = talk_ptt.stop_rec(now + 1.5, "ts-up")
                self.assertTrue(r_stop["ok"])
                self.assertFalse(talk_ptt.active)
                with open(talk_ptt.TALK_JSONL, "r", encoding="utf-8") as fh:
                    trec = json.loads(fh.readline())
                self.assertEqual(trec["type"], "talk")
                self.assertGreater(trec["wav_bytes"], 0)
            finally:
                talk_ptt.TALK_DIR = orig_talk_dir
                talk_ptt.TALK_JSONL = orig_talk_jsonl
                talk_ptt.ALERTS = orig_alerts
        finally:
            deck_server.AUTH_TOKEN = orig_token

    def test_standby_when_bridge_stopped_or_snapshots_stale(self):
        # Create stale snapshots (ts 1000 seconds in the past) with no running bridge
        snap_dir = os.path.join(self.bridge_dir, "snapshots")
        req_dir = os.path.join(self.bridge_dir, "requests")
        os.makedirs(snap_dir, exist_ok=True)
        os.makedirs(req_dir, exist_ok=True)
        stale_ts = time.time() - 1000
        with open(os.path.join(snap_dir, "bridge_status.json"), "w", encoding="utf-8") as fh:
            json.dump({"ts": stale_ts, "status": "LIVE"}, fh)
        with open(os.path.join(snap_dir, "wifi.json"), "w", encoding="utf-8") as fh:
            json.dump({"ts": stale_ts, "ok": True, "rssi": -50, "bss": []}, fh)
        with open(os.path.join(snap_dir, "location.json"), "w", encoding="utf-8") as fh:
            json.dump({"ts": stale_ts, "ok": True, "raw": ""}, fh)

        # 1. deck_server.wifi() -> STANDBY
        real_open = open

        def _open_no_wireless(path, *a, **kw):
            if path == "/proc/net/wireless":
                raise OSError("missing")
            return real_open(path, *a, **kw)

        with mock.patch("builtins.open", side_effect=_open_no_wireless):
            w = deck_server.wifi()
        self.assertEqual(w.get("status"), "STANDBY")
        self.assertEqual(w.get("reason"), "STANDBY_STALE")

        # 2. deck_server actions -> STANDBY
        orig_token = deck_server.AUTH_TOKEN
        deck_server.AUTH_TOKEN = "bridge-test-token-1234567890"
        try:
            for act in ("restart_chroot", "reload_kiosk", "guard_toggle", "persist_decode"):
                res = deck_server.do_action({"action": act}, auth_token=deck_server.AUTH_TOKEN)
                self.assertFalse(res.get("ok"), f"{act} must not return ok when bridge is stopped")
                self.assertEqual(res.get("status"), "STANDBY")
        finally:
            deck_server.AUTH_TOKEN = orig_token

        # 3. rf_collector.wifi_poll() -> STANDBY and no /data/local/linux created
        rf_db_path = os.path.join(self.tmpdir, "rf_stale.db")
        orig_db = rf_collector.DB
        rf_collector.DB = rf_db_path
        try:
            db = rf_collector.db_init()
            st = {}
            with mock.patch.object(rf_collector, "wpa", return_value="ERR no socket"):
                rf_collector.wifi_poll(db, {}, st)
            self.assertEqual(st["wifi"], "STANDBY")
            self.assertEqual(st["wifi_src"], "STANDBY_STALE")
            self.assertFalse(os.path.exists("/data/local/linux"))
            db.close()
        finally:
            rf_collector.DB = orig_db

        # 4. gnss_log.poll_once() -> STANDBY
        buf = io.StringIO()
        gstate = {}
        self.assertEqual(gnss_log.poll_once(buf, gstate), "STANDBY")
        rec = json.loads(buf.getvalue().strip())
        self.assertEqual(rec["status"], "STANDBY")
        self.assertEqual(rec["type"], "standby")

        # 5. talk_ptt.start_rec() -> STANDBY (no FileNotFoundError)
        orig_talk_dir = talk_ptt.TALK_DIR
        orig_talk_jsonl = talk_ptt.TALK_JSONL
        talk_ptt.TALK_DIR = self.talk_dir
        talk_ptt.TALK_JSONL = os.path.join(self.tmpdir, "talk_standby.jsonl")
        talk_ptt.active = False
        try:
            res = talk_ptt.start_rec(time.time())
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "STANDBY")
            self.assertFalse(talk_ptt.active)
            with open(talk_ptt.TALK_JSONL, "r", encoding="utf-8") as fh:
                rec = json.loads(fh.readline())
            self.assertEqual(rec["status"], "STANDBY")
        finally:
            talk_ptt.TALK_DIR = orig_talk_dir
            talk_ptt.TALK_JSONL = orig_talk_jsonl


if __name__ == "__main__":
    unittest.main()
