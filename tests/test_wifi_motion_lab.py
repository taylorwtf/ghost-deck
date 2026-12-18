"""Unit and integration tests for deck/lab/wifi_motion_lab.py."""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from deck.lab import wifi_motion_lab as wml


class FakeWpaServer:
    """In-process AF_UNIX SOCK_DGRAM responder emulating wpa_supplicant SIGNAL_POLL."""

    def __init__(self, sock_path: str, replies):
        self.sock_path = sock_path
        self._replies = list(replies)
        self._idx = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self._sock.bind(sock_path)
        self._sock.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self.received_cmds = []

    def start(self):
        self._thread.start()

    def set_replies(self, replies):
        with self._lock:
            self._replies = list(replies)
            self._idx = 0

    def _serve(self):
        while not self._stop.is_set():
            try:
                data, addr = self._sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            cmd = data.decode("utf-8", "replace").strip()
            self.received_cmds.append(cmd)
            with self._lock:
                if not self._replies:
                    reply = "FAIL\n"
                else:
                    reply = self._replies[min(self._idx, len(self._replies) - 1)]
                    self._idx += 1
            if reply is not None:
                try:
                    self._sock.sendto(reply.encode("utf-8"), addr)
                except OSError:
                    pass

    def close(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)
        try:
            os.unlink(self.sock_path)
        except OSError:
            pass


class TestWifiMotionLabParsing(unittest.TestCase):
    def test_parse_signal_poll_valid(self):
        raw = "RSSI=-54\nLINKSPEED=72\nNOISE=-92\nFREQUENCY=2437\nAVG_RSSI=-55\n"
        reading, err = wml.parse_signal_poll(raw)
        self.assertIsNone(err)
        self.assertIsNotNone(reading)
        self.assertEqual(reading["rssi_dbm"], -54.0)
        self.assertEqual(reading["source"], "signal_poll")
        self.assertEqual(reading["link_speed_mbps"], 72.0)
        self.assertEqual(reading["noise_dbm"], -92.0)
        self.assertEqual(reading["frequency_mhz"], 2437)

    def test_parse_signal_poll_disconnected_and_fail(self):
        for raw, expected in [
            ("RSSI=-9999\nLINKSPEED=0\n", "WIFI_DISCONNECTED"),
            ("RSSI=0\n", "WIFI_DISCONNECTED"),
            ("FAIL\n", "WPA_SIGNAL_POLL_FAIL"),
            ("", "WPA_EMPTY_REPLY"),
            ("ERR timeout", "WPA_SOCKET_ERROR"),
        ]:
            reading, err = wml.parse_signal_poll(raw)
            self.assertIsNone(reading, msg=f"unexpected reading for {raw!r}")
            self.assertEqual(err, expected)

    def test_read_proc_wireless_connected_and_fallback(self):
        td = tempfile.mkdtemp(prefix="mlab_proc_")
        self.addCleanup(shutil.rmtree, td, True)
        proc_file = os.path.join(td, "wireless")
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(
                "Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE\n"
                " face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22\n"
                " wlan0: 0000   58.  -52.  -95.       0      0      0      0      0        0\n"
            )
        reading, err = wml.read_proc_wireless(proc_file, "wlan0")
        self.assertIsNone(err)
        self.assertEqual(reading["rssi_dbm"], -52.0)
        self.assertEqual(reading["link_quality"], 58.0)
        self.assertEqual(reading["noise_dbm"], -95.0)
        self.assertEqual(reading["source"], "proc_wireless")

    def test_read_proc_wireless_wext_unsigned_offset(self):
        td = tempfile.mkdtemp(prefix="mlab_proc_")
        self.addCleanup(shutil.rmtree, td, True)
        proc_file = os.path.join(td, "wireless")
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000   60.  204.  -256  0 0 0 0 0 0\n")
        reading, err = wml.read_proc_wireless(proc_file, "wlan0")
        self.assertIsNone(err)
        self.assertEqual(reading["rssi_dbm"], -52.0)

    def test_read_proc_wireless_disconnected(self):
        td = tempfile.mkdtemp(prefix="mlab_proc_")
        self.addCleanup(shutil.rmtree, td, True)
        proc_file = os.path.join(td, "wireless")
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(
                "Inter-| sta-|   Quality        |\n"
                " wlan0: 0000    0.    0.  -256  0 0 0 0 0 0\n"
            )
        reading, err = wml.read_proc_wireless(proc_file, "wlan0")
        self.assertIsNone(reading)
        self.assertEqual(err, "WIFI_DISCONNECTED")


class TestMotionDetectorLogic(unittest.TestCase):
    def test_stationary_then_walkthrough_triggers_motion_within_3s(self):
        cfg = wml.DetectorConfig(
            window_s=30.0,
            short_window_s=10.0,
            ewma_alpha=0.15,
            warmup_samples=6,
            variance_threshold=1.5,
            z_threshold=2.5,
        )
        det = wml.MotionDetector(cfg)

        # 10 s of stationary link at 2 Hz (-55 dBm +/- 0.5 dB)
        t = 100.0
        stationary = [-55, -55, -56, -55, -55, -55, -55, -56, -55, -55, -55, -55]
        for idx, rssi in enumerate(stationary):
            res = det.update(t + idx * 0.5, {"rssi_dbm": float(rssi), "source": "signal_poll"})
            if idx < 5:
                self.assertEqual(res["state"], "STANDBY")
                self.assertEqual(res["reason"], "WARMUP")
                self.assertEqual(res["link_status"], "LIVE")
                self.assertIsNone(res["variance"])
                self.assertIsNone(res["z_score"])
            else:
                self.assertEqual(res["state"], "STILL")
                self.assertTrue(res["warmup_complete"])

        # Walk-through multipath perturbation starts at t_walk
        t_walk = t + len(stationary) * 0.5
        walk_rssis = [-59, -63, -52, -61, -58, -62]
        motion_onset_s = None
        for idx, rssi in enumerate(walk_rssis):
            now = t_walk + idx * 0.5
            res = det.update(now, {"rssi_dbm": float(rssi), "source": "signal_poll"})
            if res["state"] == "MOTION" and motion_onset_s is None:
                motion_onset_s = now - t_walk
        self.assertIsNotNone(motion_onset_s, "Expected MOTION transition during walk-through")
        self.assertLessEqual(motion_onset_s, 3.0, "MOTION must trigger within 3 s of entry")

        # Return to stationary for > short_window_s -> returns to STILL
        t_calm = t_walk + len(walk_rssis) * 0.5
        for idx in range(24):
            res = det.update(t_calm + idx * 0.5, {"rssi_dbm": -55.0, "source": "signal_poll"})
        self.assertEqual(res["state"], "STILL")

    def test_disconnect_standby_and_reconnect_resets_warmup(self):
        cfg = wml.DetectorConfig(warmup_samples=4)
        det = wml.MotionDetector(cfg)

        # Warm up to STILL
        for i in range(6):
            res = det.update(10.0 + i * 0.5, {"rssi_dbm": -54.0, "source": "signal_poll"})
        self.assertEqual(res["state"], "STILL")
        self.assertEqual(res["link_status"], "LIVE")

        # Disconnect -> immediate STANDBY with clear reason and null metrics (ZERO-MOCK)
        res = det.update(13.5, None, error_reason="WIFI_DISCONNECTED")
        self.assertEqual(res["state"], "STANDBY")
        self.assertEqual(res["link_status"], "STANDBY")
        self.assertEqual(res["reason"], "WIFI_DISCONNECTED")
        self.assertIsNone(res["rssi_dbm"])
        self.assertIsNone(res["ewma_dbm"])
        self.assertIsNone(res["variance"])
        self.assertIsNone(res["z_score"])
        self.assertFalse(res["warmup_complete"])

        # Reconnect -> restores LIVE and resets EWMA warm-up window automatically
        res = det.update(14.0, {"rssi_dbm": -62.0, "source": "signal_poll"})
        self.assertEqual(res["link_status"], "LIVE")
        self.assertEqual(res["state"], "STANDBY")
        self.assertEqual(res["reason"], "WARMUP")
        self.assertEqual(res["ewma_dbm"], -62.0)  # reset cleanly to new link RSSI, not -54
        self.assertEqual(res["window_samples"], 1)
        self.assertEqual(res["reconnect_count"], 1)

        # Complete warm-up on reconnected link -> STILL
        for i in range(1, 5):
            res = det.update(14.0 + i * 0.5, {"rssi_dbm": -62.0, "source": "signal_poll"})
        self.assertEqual(res["state"], "STILL")
        self.assertTrue(res["warmup_complete"])


class TestSocketFallbackRotationAndCli(unittest.TestCase):
    def test_live_unix_socket_and_fallback_and_disconnect_within_2s(self):
        td = tempfile.mkdtemp(prefix="mlab_sock_")
        self.addCleanup(shutil.rmtree, td, True)
        sock_path = os.path.join(td, "wlan0")
        proc_file = os.path.join(td, "wireless")
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")

        mount_calls = []

        def fake_mount():
            mount_calls.append(1)
            return False

        # Start fake wpa_supplicant server
        server = FakeWpaServer(
            sock_path,
            [
                "RSSI=-53\nLINKSPEED=65\nNOISE=-90\nFREQUENCY=5180\n",
                "RSSI=-53\nLINKSPEED=65\nNOISE=-90\nFREQUENCY=5180\n",
                "RSSI=-54\nLINKSPEED=65\nNOISE=-90\nFREQUENCY=5180\n",
                "RSSI=-53\nLINKSPEED=65\nNOISE=-90\nFREQUENCY=5180\n",
            ],
        )
        server.start()
        self.addCleanup(server.close)

        client = wml.WpaSignalClient(
            sock_path=sock_path,
            timeout_s=0.2,
            mount_helper=fake_mount,
            client_dir=td,
        )
        sampler = wml.RssiSampler(wpa_client=client, proc_wireless_path=proc_file, iface="wlan0")
        detector = wml.MotionDetector(wml.DetectorConfig(warmup_samples=3))
        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=4096, backup_count=1)
        daemon = wml.WifiMotionLabDaemon(
            sampler=sampler,
            detector=detector,
            state_path=state_file,
            events_writer=writer,
            poll_hz=2.0,
        )
        self.addCleanup(sampler.close)

        # 4 live samples over SIGNAL_POLL -> STILL
        for _ in range(4):
            doc = daemon.step()
        self.assertEqual(doc["source"], "signal_poll")
        self.assertEqual(doc["state"], "STILL")
        self.assertEqual(doc["link_status"], "LIVE")
        self.assertIn("SIGNAL_POLL", server.received_cmds)

        # Simulate wpa socket disappearing while /proc/net/wireless still has link -> fallback
        server.close()
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000   55.  -54.  -94.  0 0 0 0 0 0\n")

        doc = daemon.step()
        self.assertEqual(doc["source"], "proc_wireless")
        self.assertEqual(doc["link_status"], "LIVE")
        self.assertGreaterEqual(len(mount_calls), 1, "Expected self-healing mount recovery attempt")

        # Simulate Wi-Fi disconnect -> STANDBY with clear reason within 2 s
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000    0.    0.  -256  0 0 0 0 0 0\n")
        t0 = time.monotonic()
        doc = daemon.step()
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0)
        self.assertEqual(doc["state"], "STANDBY")
        self.assertEqual(doc["link_status"], "STANDBY")
        self.assertEqual(doc["reason"], "WIFI_DISCONNECTED")

        # Verify atomic state file on disk matches
        persisted = wml.read_motion_state(state_file)
        self.assertEqual(persisted["state"], "STANDBY")
        self.assertEqual(persisted["reason"], "WIFI_DISCONNECTED")

    def test_jsonl_rotation_respects_disk_cap(self):
        td = tempfile.mkdtemp(prefix="mlab_rot_")
        self.addCleanup(shutil.rmtree, td, True)
        events_file = os.path.join(td, "wifi_motion_events.jsonl")

        cap_bytes = 2048
        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=cap_bytes, backup_count=1)
        for i in range(80):
            writer.append(
                {
                    "event": "sample",
                    "seq": i,
                    "state": "STILL",
                    "rssi_dbm": -55.0,
                    "ewma_dbm": -55.0,
                    "variance": 0.1,
                    "z_score": 0.0,
                }
            )
            self.assertLessEqual(writer.total_bytes(), cap_bytes)
            self.assertLessEqual(os.path.getsize(events_file), cap_bytes)

        self.assertTrue(os.path.exists(events_file + ".1"), "Expected rotated .1 archive")

    def test_cli_summary_mode_read_only_and_missing_state(self):
        td = tempfile.mkdtemp(prefix="mlab_cli_")
        self.addCleanup(shutil.rmtree, td, True)
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")
        script = os.path.join(REPO_ROOT, "deck", "lab", "wifi_motion_lab.py")

        # 1. Missing state file -> explicit STANDBY, never creates files
        cp = subprocess.run(
            [sys.executable, script, "--summary", "--json", "--state-file", state_file, "--events-file", events_file],
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(cp.stdout)
        self.assertEqual(data["state"], "STANDBY")
        self.assertEqual(data["reason"], "STATE_FILE_MISSING")
        self.assertFalse(os.path.exists(state_file))

        # 2. Live state file -> readable text and JSON summary
        wml.atomic_write_json(
            state_file,
            {
                "ts": "2026-12-17T16:00:00-0800",
                "ts_epoch": time.time(),
                "state": "MOTION",
                "link_status": "LIVE",
                "reason": "VARIANCE_EXCEEDED",
                "source": "signal_poll",
                "rssi_dbm": -61.0,
                "ewma_dbm": -55.2,
                "variance": 6.4,
                "std_dbm": 2.53,
                "z_score": -3.1,
                "window_samples": 40,
                "short_window_samples": 20,
                "warmup_complete": True,
                "samples_total": 40,
                "samples_live": 40,
                "samples_dropped": 0,
                "drop_rate_pct": 0.0,
                "reconnect_count": 0,
            },
        )
        cp_text = subprocess.run(
            [sys.executable, script, "--summary", "--state-file", state_file, "--events-file", events_file],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("Wi-Fi Motion Lab Summary", cp_text.stdout)
        self.assertIn("MOTION", cp_text.stdout)
        self.assertIn("VARIANCE_EXCEEDED", cp_text.stdout)
        self.assertFalse(os.path.exists(os.path.join(td, "rf.db")))

    def test_no_dumpsys_or_rf_db_references_in_runtime_code(self):
        import ast

        script = os.path.join(REPO_ROOT, "deck", "lab", "wifi_motion_lab.py")
        with open(script, "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=script)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertNotIn("subprocess", imported)
        self.assertNotIn("sqlite3", imported)


if __name__ == "__main__":
    unittest.main()
