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
    """In-process AF_UNIX SOCK_DGRAM responder emulating wpa_supplicant commands."""

    def __init__(self, sock_path: str, replies):
        self.sock_path = sock_path
        self._handler = replies if callable(replies) else None
        self._replies = [] if callable(replies) else list(replies)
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
            if callable(replies):
                self._handler = replies
                self._replies = []
            else:
                self._handler = None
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
                if self._handler is not None:
                    reply = self._handler(cmd)
                elif not self._replies:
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

    def test_parse_wpa_status_bssid_and_state(self):
        raw = (
            "bssid=AA:BB:CC:DD:EE:01\n"
            "freq=5180\n"
            "ssid=LabNet\n"
            "wpa_state=completed\n"
        )
        parsed = wml.parse_wpa_status(raw)
        self.assertEqual(parsed["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(parsed["wpa_state"], "COMPLETED")

        self.assertEqual(wml.parse_wpa_status("bssid=00:00:00:00:00:00\nwpa_state=DISCONNECTED\n"), {"wpa_state": "DISCONNECTED"})
        self.assertEqual(wml.parse_wpa_status("FAIL\n"), {})
        self.assertEqual(wml.parse_wpa_status(""), {})

    def test_parse_scan_results_tab_separated(self):
        raw = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:dd:ee:01\t5180\t-52\t[WPA2-PSK-CCMP][ESS]\tOffice5G\n"
            "aa:bb:cc:dd:ee:02\t2437\t-64\t[WPA2-PSK-CCMP][ESS]\t\n"
            "aa:bb:cc:dd:ee:01\t5180\t-58\t[WPA2-PSK-CCMP][ESS]\tOffice5G\n"
            "badline_no_tabs\n"
            "aa:bb:cc:dd:ee:03\t2412\t0\t[ESS]\tInvalidRssi\n"
        )
        rows = wml.parse_scan_results(raw)
        self.assertEqual(len(rows), 2)
        by_bssid = {r["bssid"]: r for r in rows}
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:01"]["rssi_dbm"], -52.0)
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:01"]["ssid"], "Office5G")
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:02"]["rssi_dbm"], -64.0)
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:02"]["ssid"], "<hidden>")
        self.assertEqual(wml.parse_scan_results("FAIL\n"), [])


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

    def test_bssid_roam_resets_window_without_false_motion(self):
        cfg = wml.DetectorConfig(
            window_s=30.0,
            short_window_s=10.0,
            ewma_alpha=0.15,
            warmup_samples=4,
            variance_threshold=1.5,
            z_threshold=2.5,
        )
        det = wml.MotionDetector(cfg)

        # Steady -55 dBm on AP1 -> warms up to STILL
        t = 100.0
        for i in range(8):
            res = det.update(
                t + i * 0.5,
                {"rssi_dbm": -55.0, "source": "signal_poll", "bssid": "aa:bb:cc:dd:ee:01"},
            )
        self.assertEqual(res["state"], "STILL")
        self.assertEqual(res["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(res["roam_count"], 0)

        # Roam to AP2 at -72 dBm (17 dB step that previously caused false MOTION)
        t_roam = t + 8 * 0.5
        states_during_roam = []
        for i in range(6):
            res = det.update(
                t_roam + i * 0.5,
                {"rssi_dbm": -72.0, "source": "signal_poll", "bssid": "aa:bb:cc:dd:ee:02"},
            )
            states_during_roam.append((res["state"], res["reason"]))
            if i == 0:
                self.assertEqual(res["state"], "STANDBY")
                self.assertEqual(res["reason"], "AP_ROAM_WARMUP")
                self.assertEqual(res["roam_count"], 1)
                self.assertEqual(res["ewma_dbm"], -72.0)
                self.assertEqual(res["window_samples"], 1)
                self.assertIsNone(res["variance"])
                self.assertIsNone(res["z_score"])
                self.assertTrue(res["state_changed"])
            elif i < 3:
                self.assertEqual(res["state"], "STANDBY")
                self.assertEqual(res["reason"], "AP_ROAM_WARMUP")
            else:
                self.assertEqual(res["state"], "STILL")
                self.assertEqual(res["reason"], "OK")

        # Zero false MOTION transitions across the roam
        self.assertNotIn("MOTION", [s for s, _ in states_during_roam])
        self.assertEqual(det.current_bssid, "aa:bb:cc:dd:ee:02")
        self.assertEqual(det.roam_count, 1)

    def test_unassociated_scan_variance_stationary_motion_and_insufficient_bss(self):
        cfg = wml.DetectorConfig(
            window_s=30.0,
            short_window_s=10.0,
            ambient_short_window_s=20.0,
            ambient_warmup_samples=3,
            ambient_top_k=3,
            variance_threshold=1.5,
            z_threshold=2.5,
        )
        det = wml.MotionDetector(cfg)

        # Fewer than 2 ambient BSSIDs -> STANDBY (INSUFFICIENT_AMBIENT_BSS)
        res = det.update(
            10.0,
            {
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "scan_fresh": True,
                "ambient_bssids": [{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -55.0}],
            },
        )
        self.assertEqual(res["state"], "STANDBY")
        self.assertEqual(res["link_status"], "STANDBY")
        self.assertEqual(res["reason"], "INSUFFICIENT_AMBIENT_BSS")
        self.assertEqual(res["sensing_mode"], "unassociated_scan")
        self.assertEqual(res["ambient_bssid_count"], 1)
        self.assertIsNone(res["variance"])

        # Stationary across 3 ambient BSSIDs -> warms up to STILL
        for i in range(4):
            res = det.update(
                20.0 + i * 5.0,
                {
                    "source": "scan_results",
                    "sensing_mode": "unassociated_scan",
                    "scan_fresh": True,
                    "ambient_bssids": [
                        {"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -55.0},
                        {"bssid": "aa:bb:cc:dd:ee:02", "rssi_dbm": -62.0},
                        {"bssid": "aa:bb:cc:dd:ee:03", "rssi_dbm": -70.0},
                    ],
                },
            )
        self.assertEqual(res["state"], "STILL")
        self.assertEqual(res["link_status"], "LIVE")
        self.assertEqual(res["sensing_mode"], "unassociated_scan")
        self.assertEqual(res["ambient_bssid_count"], 3)
        self.assertTrue(res["warmup_complete"])

        # Walk-through multipath perturbation across ambient APs -> MOTION
        walk_scans = [
            [("aa:bb:cc:dd:ee:01", -61.0), ("aa:bb:cc:dd:ee:02", -56.0), ("aa:bb:cc:dd:ee:03", -77.0)],
            [("aa:bb:cc:dd:ee:01", -51.0), ("aa:bb:cc:dd:ee:02", -68.0), ("aa:bb:cc:dd:ee:03", -64.0)],
        ]
        saw_motion = False
        for idx, entries in enumerate(walk_scans):
            res = det.update(
                40.0 + idx * 5.0,
                {
                    "source": "scan_results",
                    "sensing_mode": "unassociated_scan",
                    "scan_fresh": True,
                    "ambient_bssids": [{"bssid": b, "rssi_dbm": r} for b, r in entries],
                },
            )
            if res["state"] == "MOTION":
                saw_motion = True
        self.assertTrue(saw_motion, "Expected MOTION during ambient walk-through")

    def test_unassociated_scan_single_bssid_3_5db_oscillation_triggers_motion_while_5_static_stay_still(self):
        # 5 static BSSIDs must remain STILL with zero false triggers across max and top_m modes
        for mode in ("max", "top_m"):
            cfg = wml.DetectorConfig(
                window_s=60.0,
                short_window_s=10.0,
                ambient_short_window_s=25.0,
                ambient_warmup_samples=3,
                ambient_top_k=5,
                ambient_score_mode=mode,
                ambient_top_m=2,
                variance_threshold=1.5,
                z_threshold=2.5,
            )
            det = wml.MotionDetector(cfg)
            static_bssids = [
                ("aa:bb:cc:dd:ee:01", -52.0),
                ("aa:bb:cc:dd:ee:02", -58.0),
                ("aa:bb:cc:dd:ee:03", -64.0),
                ("aa:bb:cc:dd:ee:04", -70.0),
                ("aa:bb:cc:dd:ee:05", -76.0),
            ]
            states = []
            for i in range(8):
                res = det.update(
                    100.0 + i * 5.0,
                    {
                        "source": "scan_results",
                        "sensing_mode": "unassociated_scan",
                        "scan_fresh": True,
                        "roam_guard_active": False,
                        "degraded_reason": None,
                        "ambient_bssids": [
                            {"bssid": b, "rssi_dbm": r} for b, r in static_bssids
                        ],
                    },
                )
                states.append(res["state"])
            self.assertNotIn("MOTION", states, msg=f"False MOTION in static 5-AP baseline (mode={mode})")
            self.assertEqual(res["state"], "STILL")
            self.assertEqual(res["ambient_bssid_count"], 5)
            self.assertIs(res["roam_guard_active"], False)
            self.assertIsNone(res["degraded_reason"])
            self.assertEqual(len(res["ambient_bssid_metrics"]), 5)

            # Now apply a localized 3.5 dB oscillation on 1 of 5 BSSIDs (AP3) while the other 4 stay static
            perturbed_rssis = [-67.5, -64.0, -67.5]
            saw_motion = False
            motion_res = None
            for j, ap3_rssi in enumerate(perturbed_rssis):
                entries = [
                    {"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -52.0},
                    {"bssid": "aa:bb:cc:dd:ee:02", "rssi_dbm": -58.0},
                    {"bssid": "aa:bb:cc:dd:ee:03", "rssi_dbm": ap3_rssi},
                    {"bssid": "aa:bb:cc:dd:ee:04", "rssi_dbm": -70.0},
                    {"bssid": "aa:bb:cc:dd:ee:05", "rssi_dbm": -76.0},
                ]
                res = det.update(
                    140.0 + j * 5.0,
                    {
                        "source": "scan_results",
                        "sensing_mode": "unassociated_scan",
                        "scan_fresh": True,
                        "roam_guard_active": False,
                        "degraded_reason": None,
                        "ambient_bssids": entries,
                    },
                )
                if res["state"] == "MOTION":
                    saw_motion = True
                    motion_res = res
            self.assertTrue(
                saw_motion,
                msg=f"Expected MOTION for 3.5 dB oscillation on 1 of 5 BSSIDs (mode={mode})",
            )
            assert motion_res is not None
            self.assertEqual(motion_res["top_perturbed_bssid"], "aa:bb:cc:dd:ee:03")
            self.assertGreaterEqual(motion_res["top_perturbed_variance"], 1.5)
            self.assertEqual(motion_res["ambient_score_mode"], mode)
            self.assertEqual(motion_res["ambient_bssid_metrics"][0]["bssid"], "aa:bb:cc:dd:ee:03")


class TestSocketFallbackRotationAndCli(unittest.TestCase):
    def test_live_unix_socket_and_fallback_and_disconnect_within_2s(self):
        td = tempfile.mkdtemp(prefix="mlab_sock_")
        self.addCleanup(shutil.rmtree, td, True)
        sock_path = os.path.join(td, "wlan0")
        proc_file = os.path.join(td, "wireless")
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")

        verifier_calls = []

        def tracked_verifier(path: str) -> bool:
            verifier_calls.append(path)
            return wml.verify_socks_available(path)

        # Start fake wpa_supplicant server responding to SIGNAL_POLL and STATUS
        state = {"connected": True}

        def handle_cmd(cmd: str):
            if cmd == "SIGNAL_POLL":
                if state["connected"]:
                    return "RSSI=-53\nLINKSPEED=65\nNOISE=-90\nFREQUENCY=5180\n"
                return "RSSI=-9999\nLINKSPEED=0\n"
            if cmd == "STATUS":
                if state["connected"]:
                    return "bssid=aa:bb:cc:dd:ee:01\nwpa_state=COMPLETED\n"
                return "wpa_state=DISCONNECTED\n"
            return "FAIL\n"

        server = FakeWpaServer(sock_path, handle_cmd)
        server.start()
        self.addCleanup(server.close)

        client = wml.WpaSignalClient(
            sock_path=sock_path,
            timeout_s=0.2,
            sock_verifier=tracked_verifier,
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

        # 4 live samples over SIGNAL_POLL + STATUS -> STILL
        for _ in range(4):
            doc = daemon.step()
        self.assertEqual(doc["source"], "signal_poll")
        self.assertEqual(doc["state"], "STILL")
        self.assertEqual(doc["link_status"], "LIVE")
        self.assertEqual(doc["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(doc["sensing_mode"], "associated")
        self.assertIn("SIGNAL_POLL", server.received_cmds)
        self.assertIn("STATUS", server.received_cmds)

        # Simulate Wi-Fi disconnect while socket is still present -> WIFI_DISCONNECTED within 2 s
        state["connected"] = False
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000    0.    0.  -256  0 0 0 0 0 0\n")
        t0 = time.monotonic()
        doc = daemon.step()
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0)
        self.assertEqual(doc["state"], "STANDBY")
        self.assertEqual(doc["link_status"], "STANDBY")
        self.assertEqual(doc["reason"], "WIFI_DISCONNECTED")

        # Simulate wpa socket disappearing while /proc/net/wireless has live link -> fallback
        server.close()
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000   55.  -54.  -94.  0 0 0 0 0 0\n")

        doc = daemon.step()
        self.assertEqual(doc["source"], "proc_wireless")
        self.assertEqual(doc["link_status"], "LIVE")
        self.assertGreaterEqual(len(verifier_calls), 1)

        # Missing socket + disconnected /proc/net/wireless -> STANDBY (WPA_SOCKET_MOUNT_MISSING)
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000    0.    0.  -256  0 0 0 0 0 0\n")
        doc = daemon.step()
        self.assertEqual(doc["state"], "STANDBY")
        self.assertEqual(doc["link_status"], "STANDBY")
        self.assertEqual(doc["reason"], "WPA_SOCKET_MOUNT_MISSING")

        # Verify atomic state file on disk matches
        persisted = wml.read_motion_state(state_file)
        self.assertEqual(persisted["state"], "STANDBY")
        self.assertEqual(persisted["reason"], "WPA_SOCKET_MOUNT_MISSING")

    def test_missing_socket_never_creates_nested_dirs_and_reports_mount_missing(self):
        td = tempfile.mkdtemp(prefix="mlab_nosock_")
        self.addCleanup(shutil.rmtree, td, True)
        missing_sock = os.path.join(td, "data", "misc", "wifi", "sockets", "wlan0")
        regular_file = os.path.join(td, "not_a_socket")
        with open(regular_file, "w", encoding="utf-8") as fh:
            fh.write("plain")
        proc_file = os.path.join(td, "wireless")
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000    0.    0.  -256  0 0 0 0 0 0\n")

        self.assertFalse(wml.verify_socks_available(missing_sock))
        self.assertFalse(wml.verify_socks_available(regular_file))
        self.assertFalse(os.path.exists(os.path.join(td, "data")))

        client = wml.WpaSignalClient(sock_path=missing_sock, timeout_s=0.1, client_dir=td)
        sampler = wml.RssiSampler(wpa_client=client, proc_wireless_path=proc_file, iface="wlan0")
        detector = wml.MotionDetector()
        reading, err = sampler.sample()
        self.assertIsNone(reading)
        self.assertEqual(err, "WPA_SOCKET_MOUNT_MISSING")
        res = detector.update(1.0, reading, error_reason=err)
        self.assertEqual(res["state"], "STANDBY")
        self.assertEqual(res["reason"], "WPA_SOCKET_MOUNT_MISSING")
        self.assertFalse(os.path.exists(os.path.join(td, "data")))
        self.assertFalse(os.path.exists("/data/local/linux/data/misc/wifi/sockets"))

    def test_end_to_end_roam_and_unassociated_scan_mode_bounded_cadence(self):
        td = tempfile.mkdtemp(prefix="mlab_e2e_")
        self.addCleanup(shutil.rmtree, td, True)
        sock_path = os.path.join(td, "wlan0")
        proc_file = os.path.join(td, "wireless")
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000    0.    0.  -256  0 0 0 0 0 0\n")

        scan_payloads = [
            (
                "bssid / frequency / signal level / flags / ssid\n"
                "aa:bb:cc:dd:ee:01\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tAP1\n"
                "aa:bb:cc:dd:ee:02\t2437\t-62\t[WPA2-PSK-CCMP][ESS]\tAP2\n"
            ),
            (
                "bssid / frequency / signal level / flags / ssid\n"
                "aa:bb:cc:dd:ee:01\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tAP1\n"
                "aa:bb:cc:dd:ee:02\t2437\t-63\t[WPA2-PSK-CCMP][ESS]\tAP2\n"
            ),
            (
                "bssid / frequency / signal level / flags / ssid\n"
                "aa:bb:cc:dd:ee:01\t5180\t-56\t[WPA2-PSK-CCMP][ESS]\tAP1\n"
                "aa:bb:cc:dd:ee:02\t2437\t-62\t[WPA2-PSK-CCMP][ESS]\tAP2\n"
            ),
            (
                "bssid / frequency / signal level / flags / ssid\n"
                "aa:bb:cc:dd:ee:01\t5180\t-64\t[WPA2-PSK-CCMP][ESS]\tAP1\n"
                "aa:bb:cc:dd:ee:02\t2437\t-54\t[WPA2-PSK-CCMP][ESS]\tAP2\n"
            ),
            (
                "bssid / frequency / signal level / flags / ssid\n"
                "aa:bb:cc:dd:ee:01\t5180\t-52\t[WPA2-PSK-CCMP][ESS]\tAP1\n"
                "aa:bb:cc:dd:ee:02\t2437\t-69\t[WPA2-PSK-CCMP][ESS]\tAP2\n"
            ),
        ]
        scan_idx = {"i": 0}

        def handle_cmd(cmd: str):
            if cmd == "SIGNAL_POLL":
                return "RSSI=-9999\nLINKSPEED=0\n"
            if cmd == "SCAN":
                return "OK\n"
            if cmd == "SCAN_RESULTS":
                idx = min(scan_idx["i"], len(scan_payloads) - 1)
                scan_idx["i"] += 1
                return scan_payloads[idx]
            return "FAIL\n"

        server = FakeWpaServer(sock_path, handle_cmd)
        server.start()
        self.addCleanup(server.close)

        clock = {"t": 100.0}
        client = wml.WpaSignalClient(sock_path=sock_path, timeout_s=0.2, client_dir=td)
        sampler = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=proc_file,
            iface="wlan0",
            unassociated_scan_mode=True,
            scan_interval_s=5.0,
            scan_settle_s=1.5,
            monotonic_fn=lambda: clock["t"],
        )
        detector = wml.MotionDetector(
            wml.DetectorConfig(ambient_warmup_samples=3, ambient_short_window_s=20.0)
        )
        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=16384, backup_count=1)
        daemon = wml.WifiMotionLabDaemon(
            sampler=sampler,
            detector=detector,
            state_path=state_file,
            events_writer=writer,
            poll_hz=2.0,
            monotonic_fn=lambda: clock["t"],
        )
        self.addCleanup(sampler.close)

        # Phase 1 at t=100.0 triggers SCAN; rapid polls at t=100.5, 101.0 must NOT trigger SCAN or read SCAN_RESULTS
        daemon.step()
        clock["t"] = 100.5
        daemon.step()
        clock["t"] = 101.0
        daemon.step()
        self.assertEqual(server.received_cmds.count("SCAN"), 1)
        self.assertEqual(server.received_cmds.count("SCAN_RESULTS"), 0)

        # Phase 2 at t=101.5 (>= 1.5 s settle) reads first SCAN_RESULTS
        clock["t"] = 101.5
        daemon.step()
        self.assertEqual(server.received_cmds.count("SCAN_RESULTS"), 1)

        # Advance by 5.0 s per scan (trigger at t, read at t+1.5) through stationary warm-up -> STILL
        clock["t"] = 105.0
        daemon.step()
        clock["t"] = 106.5
        daemon.step()
        clock["t"] = 110.0
        daemon.step()
        clock["t"] = 111.5
        doc_still = daemon.step()
        self.assertEqual(doc_still["state"], "STILL")
        self.assertEqual(doc_still["sensing_mode"], "unassociated_scan")
        self.assertEqual(doc_still["ambient_bssid_count"], 2)
        self.assertEqual(server.received_cmds.count("SCAN"), 3)
        self.assertEqual(server.received_cmds.count("SCAN_RESULTS"), 3)

        # Next two scans have strong multipath swing -> MOTION
        clock["t"] = 115.0
        daemon.step()
        clock["t"] = 116.5
        doc_m1 = daemon.step()
        clock["t"] = 120.0
        daemon.step()
        clock["t"] = 121.5
        doc_m2 = daemon.step()
        self.assertIn("MOTION", (doc_m1["state"], doc_m2["state"]))

        # Verify events JSONL contains new fields
        events = wml.read_motion_events(events_file, limit=50)
        self.assertGreater(len(events), 0)
        for ev in events:
            self.assertIn("bssid", ev)
            self.assertIn("roam_count", ev)
            self.assertIn("sensing_mode", ev)
            self.assertIn("ambient_bssid_count", ev)

    def test_wpa_scan_fail_duplicate_skip_and_state_json_metadata_in_unassociated_mode(self):
        td = tempfile.mkdtemp(prefix="mlab_fail_dedup_")
        self.addCleanup(shutil.rmtree, td, True)
        sock_path = os.path.join(td, "wlan0")
        proc_file = os.path.join(td, "wireless")
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000    0.    0.  -256  0 0 0 0 0 0\n")

        def _fmt_scan(rssis):
            lines = ["bssid / frequency / signal level / flags / ssid"]
            freqs = [5180, 5200, 2412, 2437, 2462]
            for idx, rssi in enumerate(rssis, start=1):
                lines.append(
                    f"aa:bb:cc:dd:ee:0{idx}\t{freqs[idx - 1]}\t{rssi}\t[WPA2-PSK-CCMP][ESS]\tAP{idx}"
                )
            return "\n".join(lines) + "\n"

        # 3 distinct stationary scans, then 1 unchanged duplicate, then 1 localized 3.5 dB perturbation on AP4
        payload_queue = [
            _fmt_scan([-52, -58, -64, -70, -76]),
            _fmt_scan([-52, -59, -64, -70, -76]),
            _fmt_scan([-53, -58, -64, -70, -76]),
            _fmt_scan([-53, -58, -64, -70, -76]),  # exact duplicate of previous scan
            _fmt_scan([-53, -58, -64, -73.5, -76]),  # 3.5 dB localized perturbation on AP4
        ]
        ctrl = {"scan_reply": "OK\n", "payload_idx": 0}

        def handle_cmd(cmd: str):
            if cmd == "SIGNAL_POLL":
                return "RSSI=-9999\nLINKSPEED=0\n"
            if cmd == "SCAN":
                return ctrl["scan_reply"]
            if cmd == "SCAN_RESULTS":
                idx = min(ctrl["payload_idx"], len(payload_queue) - 1)
                ctrl["payload_idx"] += 1
                return payload_queue[idx]
            return "FAIL\n"

        server = FakeWpaServer(sock_path, handle_cmd)
        server.start()
        self.addCleanup(server.close)

        clock = {"t": 200.0}
        client = wml.WpaSignalClient(sock_path=sock_path, timeout_s=0.2, client_dir=td)
        sampler = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=proc_file,
            iface="wlan0",
            unassociated_scan_mode=True,
            scan_interval_s=5.0,
            scan_settle_s=1.5,
            monotonic_fn=lambda: clock["t"],
        )
        detector = wml.MotionDetector(
            wml.DetectorConfig(
                ambient_top_k=5,
                ambient_warmup_samples=3,
                ambient_short_window_s=30.0,
                ambient_score_mode="max",
            )
        )
        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=16384, backup_count=1)
        daemon = wml.WifiMotionLabDaemon(
            sampler=sampler,
            detector=detector,
            state_path=state_file,
            events_writer=writer,
            poll_hz=2.0,
            monotonic_fn=lambda: clock["t"],
        )
        self.addCleanup(sampler.close)

        # Warm up across 3 phased scans -> STILL
        for cycle in range(3):
            clock["t"] = 200.0 + cycle * 5.0
            daemon.step()
            clock["t"] = 200.0 + cycle * 5.0 + 1.5
            doc = daemon.step()
        self.assertEqual(doc["state"], "STILL")
        self.assertEqual(doc["ambient_bssid_count"], 5)
        counts_before_fail = {b: len(w) for b, w in detector._ambient_windows.items()}
        self.assertEqual(counts_before_fail, {f"aa:bb:cc:dd:ee:0{i}": 3 for i in range(1, 6)})

        # Inject WPA_SCAN_FAIL -> must return scan_fresh=False, skip SCAN_RESULTS, hold STILL, and not push samples
        ctrl["scan_reply"] = "FAIL\n"
        scan_results_before_fail = server.received_cmds.count("SCAN_RESULTS")
        clock["t"] = 215.0
        raw_reading, raw_err = sampler.sample()
        self.assertIsNone(raw_err)
        self.assertIsNotNone(raw_reading)
        self.assertIs(raw_reading["scan_fresh"], False)
        self.assertEqual(raw_reading["degraded_reason"], "WPA_SCAN_FAIL")
        self.assertIs(raw_reading["roam_guard_active"], False)
        self.assertEqual(server.received_cmds.count("SCAN_RESULTS"), scan_results_before_fail)

        # Feed the failed scan through detector via daemon.step() on next due cycle
        clock["t"] = 220.0
        doc_fail = daemon.step()
        self.assertEqual(doc_fail["state"], "STILL")
        self.assertIs(doc_fail["roam_guard_active"], False)
        self.assertEqual(doc_fail["degraded_reason"], "WPA_SCAN_FAIL")
        self.assertEqual(
            {b: len(w) for b, w in detector._ambient_windows.items()},
            counts_before_fail,
            "WPA_SCAN_FAIL must not push stale samples into _ambient_windows",
        )
        persisted_fail = wml.read_motion_state(state_file)
        self.assertIs(persisted_fail["roam_guard_active"], False)
        self.assertEqual(persisted_fail["degraded_reason"], "WPA_SCAN_FAIL")

        # Restore SCAN=OK, but SCAN_RESULTS returns an unchanged duplicate snapshot -> skipped
        ctrl["scan_reply"] = "OK\n"
        clock["t"] = 225.0
        daemon.step()  # trigger SCAN
        clock["t"] = 226.5
        doc_dup = daemon.step()  # read duplicate SCAN_RESULTS
        self.assertEqual(doc_dup["state"], "STILL")
        self.assertEqual(doc_dup["degraded_reason"], "SCAN_RESULTS_UNCHANGED")
        self.assertEqual(
            {b: len(w) for b, w in detector._ambient_windows.items()},
            counts_before_fail,
            "Unchanged SCAN_RESULTS snapshot must not push duplicate samples into _ambient_windows",
        )

        # Next scan has localized 3.5 dB perturbation on AP4 -> MOTION + state JSON metadata
        clock["t"] = 230.0
        daemon.step()  # trigger SCAN
        clock["t"] = 231.5
        doc_motion = daemon.step()  # read perturbed SCAN_RESULTS
        self.assertEqual(doc_motion["state"], "MOTION")
        self.assertIs(doc_motion["roam_guard_active"], False)
        self.assertIsNone(doc_motion["degraded_reason"])
        self.assertEqual(doc_motion["top_perturbed_bssid"], "aa:bb:cc:dd:ee:04")
        self.assertGreaterEqual(doc_motion["top_perturbed_variance"], 1.5)
        self.assertEqual(len(doc_motion["ambient_bssid_metrics"]), 5)

        persisted_motion = wml.read_motion_state(state_file)
        self.assertIs(persisted_motion["roam_guard_active"], False)
        self.assertIsNone(persisted_motion["degraded_reason"])
        self.assertEqual(persisted_motion["top_perturbed_bssid"], "aa:bb:cc:dd:ee:04")
        self.assertEqual(persisted_motion["ambient_score_mode"], "max")
        self.assertEqual(len(persisted_motion["ambient_bssid_metrics"]), 5)

        summary = wml.build_summary(state_path=state_file, events_path=events_file)
        self.assertEqual(summary["top_perturbed_bssid"], "aa:bb:cc:dd:ee:04")
        self.assertEqual(len(summary["ambient_bssid_metrics"]), 5)

    def test_end_to_end_ap_roam_over_unix_socket_and_cli_flags(self):
        td = tempfile.mkdtemp(prefix="mlab_roam_e2e_")
        self.addCleanup(shutil.rmtree, td, True)
        sock_path = os.path.join(td, "wlan0")
        proc_file = os.path.join(td, "wireless")
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")

        link = {"bssid": "aa:bb:cc:dd:ee:01", "rssi": -55}

        def handle_cmd(cmd: str):
            if cmd == "SIGNAL_POLL":
                return f"RSSI={link['rssi']}\nLINKSPEED=72\nNOISE=-92\nFREQUENCY=5180\n"
            if cmd == "STATUS":
                return f"bssid={link['bssid']}\nwpa_state=COMPLETED\n"
            return "FAIL\n"

        server = FakeWpaServer(sock_path, handle_cmd)
        server.start()
        self.addCleanup(server.close)

        clock = {"t": 50.0}
        client = wml.WpaSignalClient(sock_path=sock_path, timeout_s=0.2, client_dir=td)
        sampler = wml.RssiSampler(wpa_client=client, proc_wireless_path=proc_file, iface="wlan0")
        detector = wml.MotionDetector(wml.DetectorConfig(warmup_samples=3))
        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=16384, backup_count=1)
        daemon = wml.WifiMotionLabDaemon(
            sampler=sampler,
            detector=detector,
            state_path=state_file,
            events_writer=writer,
            poll_hz=2.0,
            monotonic_fn=lambda: clock["t"],
        )
        self.addCleanup(sampler.close)

        # Warm up on AP1 at -55 dBm -> STILL
        for _ in range(5):
            doc = daemon.step()
            clock["t"] += 0.5
        self.assertEqual(doc["state"], "STILL")
        self.assertEqual(doc["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(doc["roam_count"], 0)

        # Roam to AP2 at -72 dBm
        link["bssid"] = "aa:bb:cc:dd:ee:02"
        link["rssi"] = -72
        doc_roam = daemon.step()
        clock["t"] += 0.5
        self.assertEqual(doc_roam["state"], "STANDBY")
        self.assertEqual(doc_roam["reason"], "AP_ROAM_WARMUP")
        self.assertEqual(doc_roam["roam_count"], 1)
        self.assertEqual(doc_roam["bssid"], "aa:bb:cc:dd:ee:02")

        # Complete warm-up on AP2 -> STILL, zero MOTION events in JSONL
        for _ in range(4):
            doc = daemon.step()
            clock["t"] += 0.5
        self.assertEqual(doc["state"], "STILL")
        events = wml.read_motion_events(events_file, limit=100)
        self.assertNotIn("MOTION", [ev["state"] for ev in events])
        self.assertTrue(any(ev.get("reason") == "AP_ROAM_WARMUP" for ev in events))

        # Verify CLI parser defaults and opt-in flags
        default_args = wml.build_arg_parser().parse_args([])
        self.assertFalse(default_args.unassociated_scan_mode)
        self.assertEqual(default_args.scan_interval_s, 5.0)
        self.assertEqual(default_args.scan_settle_s, 1.5)
        self.assertEqual(default_args.ambient_score_mode, "max")
        self.assertEqual(default_args.ambient_top_m, 2)
        optin_args = wml.build_arg_parser().parse_args(
            [
                "--unassociated-scan-mode",
                "--scan-interval-s",
                "7.5",
                "--scan-settle-s",
                "2.0",
                "--ambient-score-mode",
                "top_m",
                "--ambient-top-m",
                "3",
            ]
        )
        self.assertTrue(optin_args.unassociated_scan_mode)
        self.assertEqual(optin_args.scan_interval_s, 7.5)
        self.assertEqual(optin_args.scan_settle_s, 2.0)
        self.assertEqual(optin_args.ambient_score_mode, "top_m")
        self.assertEqual(optin_args.ambient_top_m, 3)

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
                "sensing_mode": "associated",
                "bssid": "aa:bb:cc:dd:ee:01",
                "roam_count": 2,
                "ambient_bssid_count": 0,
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
        self.assertIn("aa:bb:cc:dd:ee:01", cp_text.stdout)
        self.assertIn("Roams: 2", cp_text.stdout)
        self.assertIn("associated", cp_text.stdout)
        self.assertFalse(os.path.exists(os.path.join(td, "rf.db")))

        cp_json = subprocess.run(
            [sys.executable, script, "--summary", "--json", "--state-file", state_file, "--events-file", events_file],
            capture_output=True,
            text=True,
            check=True,
        )
        summary_data = json.loads(cp_json.stdout)
        self.assertEqual(summary_data["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(summary_data["roam_count"], 2)
        self.assertEqual(summary_data["sensing_mode"], "associated")
        self.assertEqual(summary_data["ambient_bssid_count"], 0)

    def test_no_dumpsys_or_rf_db_references_in_runtime_code(self):
        import ast

        script = os.path.join(REPO_ROOT, "deck", "lab", "wifi_motion_lab.py")
        with open(script, "r", encoding="utf-8") as fh:
            source = fh.read()
        tree = ast.parse(source, filename=script)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertNotIn("subprocess", imported)
        self.assertNotIn("sqlite3", imported)
        self.assertNotIn("ctypes", imported)
        self.assertNotIn("libc.mount", source)
        self.assertNotIn("/data/local/linux/data/misc/wifi/sockets", source)

    def test_vendor_first_socket_resolution_and_legacy_fallback(self):
        td = tempfile.mkdtemp(prefix="mlab_vendor_")
        self.addCleanup(shutil.rmtree, td, True)
        vendor_sock = os.path.join(td, "vendor_wlan0")
        legacy_sock = os.path.join(td, "legacy_wlan0")
        proc_file = os.path.join(td, "wireless")
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000    0.    0.  -256  0 0 0 0 0 0\n")

        def vendor_handler(cmd: str):
            if cmd == "SIGNAL_POLL":
                return "RSSI=-48\nLINKSPEED=144\nFREQUENCY=5180\n"
            if cmd == "STATUS":
                return "bssid=aa:bb:cc:dd:ee:10\nwpa_state=COMPLETED\n"
            return "FAIL\n"

        def legacy_handler(cmd: str):
            if cmd == "SIGNAL_POLL":
                return "RSSI=-66\nLINKSPEED=72\nFREQUENCY=2437\n"
            if cmd == "STATUS":
                return "bssid=aa:bb:cc:dd:ee:20\nwpa_state=COMPLETED\n"
            return "FAIL\n"

        vendor_srv = FakeWpaServer(vendor_sock, vendor_handler)
        legacy_srv = FakeWpaServer(legacy_sock, legacy_handler)
        vendor_srv.start()
        legacy_srv.start()
        self.addCleanup(vendor_srv.close)
        self.addCleanup(legacy_srv.close)

        client = wml.WpaSignalClient(
            sock_path=None,
            timeout_s=0.2,
            client_dir=td,
            sock_candidates=(vendor_sock, legacy_sock),
        )
        sampler = wml.RssiSampler(wpa_client=client, proc_wireless_path=proc_file, iface="wlan0")
        self.addCleanup(sampler.close)

        reading, err = sampler.sample()
        self.assertIsNone(err)
        self.assertEqual(client.resolved_sock_path, vendor_sock)
        self.assertEqual(reading["bssid"], "aa:bb:cc:dd:ee:10")
        self.assertTrue(reading["roam_guard_active"])
        self.assertIsNone(reading["degraded_reason"])

        # Remove vendor socket -> falls back to legacy socket
        vendor_srv.close()
        reading2, err2 = sampler.sample()
        self.assertIsNone(err2)
        self.assertEqual(client.resolved_sock_path, legacy_sock)
        self.assertEqual(reading2["bssid"], "aa:bb:cc:dd:ee:20")
        self.assertTrue(reading2["roam_guard_active"])

    def test_unresponsive_socket_vs_missing_mount_and_roam_guard_degraded_flag(self):
        td = tempfile.mkdtemp(prefix="mlab_unresp_")
        self.addCleanup(shutil.rmtree, td, True)
        silent_sock = os.path.join(td, "silent_wlan0")
        proc_file = os.path.join(td, "wireless")
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")

        # Server binds socket but never replies (None -> silent, emulates stock Android wpa_ctrl policy)
        silent_srv = FakeWpaServer(silent_sock, lambda _cmd: None)
        silent_srv.start()
        self.addCleanup(silent_srv.close)

        client = wml.WpaSignalClient(
            sock_path=None,
            timeout_s=0.1,
            client_dir=td,
            sock_candidates=(silent_sock, os.path.join(td, "missing_legacy")),
        )
        sampler = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=proc_file,
            iface="wlan0",
            unassociated_scan_mode=True,
        )
        detector = wml.MotionDetector(wml.DetectorConfig(warmup_samples=1))
        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=4096, backup_count=1)
        daemon = wml.WifiMotionLabDaemon(
            sampler=sampler,
            detector=detector,
            state_path=state_file,
            events_writer=writer,
            poll_hz=2.0,
        )
        self.addCleanup(sampler.close)

        # 1. Socket exists & silent + /proc/net/wireless live -> fallback with roam_guard_active=False
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000   55.  -56.  -94.  0 0 0 0 0 0\n")
        doc = daemon.step()
        self.assertEqual(doc["source"], "proc_wireless")
        self.assertEqual(doc["link_status"], "LIVE")
        self.assertIs(doc["roam_guard_active"], False)
        self.assertEqual(doc["degraded_reason"], "WPA_CTRL_UNRESPONSIVE")

        persisted = wml.read_motion_state(state_file)
        self.assertIs(persisted["roam_guard_active"], False)
        self.assertEqual(persisted["degraded_reason"], "WPA_CTRL_UNRESPONSIVE")

        # 2. Socket exists & silent + disconnected -> STANDBY with WPA_CTRL_UNRESPONSIVE (not mount missing)
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000    0.    0.  -256  0 0 0 0 0 0\n")
        doc_unresp = daemon.step()
        self.assertEqual(doc_unresp["state"], "STANDBY")
        self.assertEqual(doc_unresp["reason"], "WPA_CTRL_UNRESPONSIVE")
        self.assertIsNone(doc_unresp["rssi_dbm"])
        self.assertIs(doc_unresp["roam_guard_active"], False)

        # 3. Socket removed -> STANDBY with WPA_SOCKET_MOUNT_MISSING
        silent_srv.close()
        doc_missing = daemon.step()
        self.assertEqual(doc_missing["state"], "STANDBY")
        self.assertEqual(doc_missing["reason"], "WPA_SOCKET_MOUNT_MISSING")
        self.assertIsNone(doc_missing["rssi_dbm"])


if __name__ == "__main__":
    unittest.main()
