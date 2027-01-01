"""Unit and integration tests for deck/lab/wifi_motion_lab.py."""

import errno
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
from unittest import mock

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
            ("RSSI=nan\nLINKSPEED=72\n", "WIFI_DISCONNECTED"),
            ("RSSI=inf\nLINKSPEED=72\n", "WIFI_DISCONNECTED"),
            ("RSSI=-inf\nLINKSPEED=72\n", "WIFI_DISCONNECTED"),
            ("FAIL\n", "WPA_SIGNAL_POLL_FAIL"),
            ("", "WPA_EMPTY_REPLY"),
            ("ERR timeout", "WPA_SOCKET_ERROR"),
        ]:
            reading, err = wml.parse_signal_poll(raw)
            self.assertIsNone(reading, msg=f"unexpected reading for {raw!r}")
            self.assertEqual(err, expected)

    def test_parse_signal_poll_omits_sentinels_and_non_finite_optional_fields(self):
        cases = [
            "RSSI=-54\nLINKSPEED=-1\nNOISE=-9999\nFREQUENCY=inf\nAVG_RSSI=nan\n",
            "RSSI=-54\nLINKSPEED=nan\nNOISE=-inf\nFREQUENCY=-inf\nAVG_RSSI=inf\n",
            "RSSI=-54\nLINKSPEED=inf\nNOISE=nan\nFREQUENCY=nan\n",
            "RSSI=-54\nLINKSPEED=-inf\nNOISE=inf\nFREQUENCY=0\n",
            "RSSI=-54\nNOISE=-150.1\nFREQUENCY=-2412\n",
            "RSSI=-54\nNOISE=0\nFREQUENCY=0.4\n",
        ]
        for raw in cases:
            reading, err = wml.parse_signal_poll(raw)
            self.assertIsNone(err, msg=f"unexpected error for {raw!r}")
            self.assertIsNotNone(reading)
            self.assertEqual(reading["rssi_dbm"], -54.0)
            self.assertEqual(reading["source"], "signal_poll")
            self.assertNotIn("link_speed_mbps", reading, msg=f"bad LINKSPEED accepted for {raw!r}")
            self.assertNotIn("noise_dbm", reading, msg=f"bad NOISE accepted for {raw!r}")
            self.assertNotIn("frequency_mhz", reading, msg=f"bad FREQUENCY accepted for {raw!r}")
            self.assertNotIn("avg_rssi_dbm", reading, msg=f"bad AVG_RSSI accepted for {raw!r}")
            # Must serialize strictly as RFC-8259 JSON (no NaN/Infinity tokens)
            json.dumps(reading, allow_nan=False)

    def test_parse_signal_poll_accepts_boundary_optional_fields(self):
        raw = "RSSI=-60\nLINKSPEED=0\nNOISE=-150.0\nFREQUENCY=2412\n"
        reading, err = wml.parse_signal_poll(raw)
        self.assertIsNone(err)
        self.assertIsNotNone(reading)
        self.assertEqual(reading["rssi_dbm"], -60.0)
        self.assertEqual(reading["link_speed_mbps"], 0.0)
        self.assertEqual(reading["noise_dbm"], -150.0)
        self.assertEqual(reading["frequency_mhz"], 2412)

    def test_coerce_freq_mhz_rejects_non_finite_and_invalid(self):
        for bad in (
            None,
            True,
            False,
            0,
            -2412,
            0.4,
            "0",
            "-5180",
            "not-a-number",
            float("nan"),
            float("inf"),
            float("-inf"),
            "nan",
            "inf",
            "-inf",
            10**400,
        ):
            self.assertIsNone(wml._coerce_freq_mhz(bad), msg=f"expected None for {bad!r}")

        self.assertEqual(wml._coerce_freq_mhz(2437), 2437)
        self.assertEqual(wml._coerce_freq_mhz("5180"), 5180)
        self.assertEqual(wml._coerce_freq_mhz(2437.4), 2437)
        self.assertEqual(wml._coerce_freq_mhz(2437.6), 2438)

    def test_daemon_step_persists_strict_json_on_malformed_signal_poll_fields(self):
        td = tempfile.mkdtemp(prefix="mlab_sentinel_")
        self.addCleanup(shutil.rmtree, td, True)
        sock_path = os.path.join(td, "wlan0")
        state_path = os.path.join(td, "wifi_motion_state.json")
        events_path = os.path.join(td, "wifi_motion_events.jsonl")

        def responder(cmd):
            if cmd == "SIGNAL_POLL":
                return "RSSI=-54\nLINKSPEED=-1\nNOISE=-9999\nFREQUENCY=inf\nAVG_RSSI=nan\n"
            if cmd == "STATUS":
                return "bssid=aa:bb:cc:dd:ee:01\nwpa_state=COMPLETED\n"
            return "FAIL\n"

        srv = FakeWpaServer(sock_path, responder)
        srv.start()
        self.addCleanup(srv.close)

        client = wml.WpaSignalClient(sock_path=sock_path, timeout_s=0.2, client_dir=td)
        sampler = wml.RssiSampler(wpa_client=client, proc_wireless_path=os.path.join(td, "no_proc"))
        self.addCleanup(sampler.close)
        writer = wml.RotatingJsonlWriter(events_path, max_total_bytes=4096, backup_count=1)
        daemon = wml.WifiMotionLabDaemon(
            sampler=sampler,
            detector=wml.MotionDetector(),
            state_path=state_path,
            events_writer=writer,
        )
        state_doc = daemon.step()
        self.assertEqual(state_doc["rssi_dbm"], -54.0)
        self.assertNotIn("link_speed_mbps", state_doc)
        self.assertNotIn("noise_dbm", state_doc)
        self.assertNotIn("frequency_mhz", state_doc)

        with open(state_path, "r", encoding="utf-8") as fh:
            raw_json = fh.read()
        loaded = json.loads(
            raw_json,
            parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f"non-RFC8259 constant: {c}")),
        )
        self.assertEqual(loaded["rssi_dbm"], -54.0)
        self.assertNotIn("link_speed_mbps", loaded)
        self.assertNotIn("noise_dbm", loaded)
        self.assertNotIn("frequency_mhz", loaded)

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

    def test_read_proc_wireless_prefers_exact_wlan0_over_preceding_wlan1(self):
        td = tempfile.mkdtemp(prefix="mlab_proc_")
        self.addCleanup(shutil.rmtree, td, True)
        proc_file = os.path.join(td, "wireless")

        # Disconnected wlan1 above live wlan0
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(
                "Inter-| sta-|   Quality        |\n"
                " wlan1: 0000    0.    0.  -256  0 0 0 0 0 0\n"
                " wlan0: 0000   58.  -52.  -95.  0 0 0 0 0 0\n"
            )
        reading, err = wml.read_proc_wireless(proc_file, "wlan0")
        self.assertIsNone(err)
        self.assertEqual(reading["interface"], "wlan0")
        self.assertEqual(reading["rssi_dbm"], -52.0)

        # Live wlan1 above live wlan0
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(
                "Inter-| sta-|   Quality        |\n"
                " wlan1: 0000   32.  -78.  -95.  0 0 0 0 0 0\n"
                " wlan0: 0000   58.  -52.  -95.  0 0 0 0 0 0\n"
            )
        reading, err = wml.read_proc_wireless(proc_file, "wlan0")
        self.assertIsNone(err)
        self.assertEqual(reading["interface"], "wlan0")
        self.assertEqual(reading["rssi_dbm"], -52.0)

        # Malformed wlan1 above live wlan0
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(
                "Inter-| sta-|   Quality        |\n"
                " wlan1: 0000\n"
                " wlan0: 0000   58.  -52.  -95.  0 0 0 0 0 0\n"
            )
        reading, err = wml.read_proc_wireless(proc_file, "wlan0")
        self.assertIsNone(err)
        self.assertEqual(reading["interface"], "wlan0")
        self.assertEqual(reading["rssi_dbm"], -52.0)

    def test_read_proc_wireless_exact_disconnected_does_not_switch_radio(self):
        td = tempfile.mkdtemp(prefix="mlab_proc_")
        self.addCleanup(shutil.rmtree, td, True)
        proc_file = os.path.join(td, "wireless")
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(
                "Inter-| sta-|   Quality        |\n"
                " wlan0: 0000    0.    0.  -256  0 0 0 0 0 0\n"
                " wlan1: 0000   55.  -58.  -95.  0 0 0 0 0 0\n"
            )
        reading, err = wml.read_proc_wireless(proc_file, "wlan0")
        self.assertIsNone(reading)
        self.assertEqual(err, "WIFI_DISCONNECTED")

    def test_read_proc_wireless_fallback_when_wlan0_absent(self):
        td = tempfile.mkdtemp(prefix="mlab_proc_")
        self.addCleanup(shutil.rmtree, td, True)
        proc_file = os.path.join(td, "wireless")

        # Fallback to live wlan1 when wlan0 is absent
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(
                "Inter-| sta-|   Quality        |\n"
                " wlan1: 0000   44.  -63.  -95.  0 0 0 0 0 0\n"
            )
        reading, err = wml.read_proc_wireless(proc_file, "wlan0")
        self.assertIsNone(err)
        self.assertEqual(reading["interface"], "wlan1")
        self.assertEqual(reading["rssi_dbm"], -63.0)

        # Fallback skips broken/disconnected wlan1 and returns live wlan2
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(
                "Inter-| sta-|   Quality        |\n"
                " wlan1: 0000    0.    0.  -256  0 0 0 0 0 0\n"
                " wlan2: 0000   40.  -66.  -95.  0 0 0 0 0 0\n"
            )
        reading, err = wml.read_proc_wireless(proc_file, "wlan0")
        self.assertIsNone(err)
        self.assertEqual(reading["interface"], "wlan2")
        self.assertEqual(reading["rssi_dbm"], -66.0)

        # All fallback rows failing returns first error reason
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(
                "Inter-| sta-|   Quality        |\n"
                " wlan1: 0000\n"
                " wlan2: 0000    0.    0.  -256  0 0 0 0 0 0\n"
            )
        reading, err = wml.read_proc_wireless(proc_file, "wlan0")
        self.assertIsNone(reading)
        self.assertEqual(err, "PROC_WIRELESS_MALFORMED")

    def test_read_proc_wireless_explicit_non_wlan0_iface(self):
        td = tempfile.mkdtemp(prefix="mlab_proc_")
        self.addCleanup(shutil.rmtree, td, True)
        proc_file = os.path.join(td, "wireless")

        # Matches explicit wlan1 even when wlan0 is listed first
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(
                "Inter-| sta-|   Quality        |\n"
                " wlan0: 0000   58.  -52.  -95.  0 0 0 0 0 0\n"
                " wlan1: 0000   41.  -67.  -95.  0 0 0 0 0 0\n"
            )
        reading, err = wml.read_proc_wireless(proc_file, "wlan1")
        self.assertIsNone(err)
        self.assertEqual(reading["interface"], "wlan1")
        self.assertEqual(reading["rssi_dbm"], -67.0)

        # Does not fall back to wlan0 when explicit wlan1 is absent
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(
                "Inter-| sta-|   Quality        |\n"
                " wlan0: 0000   58.  -52.  -95.  0 0 0 0 0 0\n"
            )
        reading, err = wml.read_proc_wireless(proc_file, "wlan1")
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

    def test_proc_wireless_fallback_during_roam_resets_window_to_warmup(self):
        cfg = wml.DetectorConfig(
            window_s=30.0,
            short_window_s=10.0,
            ewma_alpha=0.15,
            warmup_samples=4,
            variance_threshold=1.5,
            z_threshold=2.5,
        )
        det = wml.MotionDetector(cfg)

        # Warm up on AP1 with BSSID roam guard active -> STILL
        t = 100.0
        for i in range(6):
            res = det.update(
                t + i * 0.5,
                {"rssi_dbm": -55.0, "source": "signal_poll", "bssid": "aa:bb:cc:dd:ee:01"},
            )
        self.assertEqual(res["state"], "STILL")
        self.assertIs(res["roam_guard_active"], True)
        self.assertEqual(det.current_bssid, "aa:bb:cc:dd:ee:01")

        # Fallback to /proc/net/wireless (bssid=None, roam_guard_active=False) during an AP roam (-72 dBm)
        t_fb = t + 6 * 0.5
        fb_states = []
        for i in range(5):
            res = det.update(
                t_fb + i * 0.5,
                {"rssi_dbm": -72.0, "source": "proc_wireless", "bssid": None, "roam_guard_active": False},
            )
            fb_states.append((res["state"], res["reason"]))
            if i == 0:
                self.assertEqual(res["state"], "STANDBY")
                self.assertEqual(res["reason"], "WARMUP")
                self.assertEqual(res["link_status"], "LIVE")
                self.assertEqual(res["ewma_dbm"], -72.0)
                self.assertEqual(res["window_samples"], 1)
                self.assertIs(res["roam_guard_active"], False)
                self.assertIsNone(det.current_bssid)
                self.assertTrue(res["state_changed"])
            elif i < 3:
                self.assertEqual(res["state"], "STANDBY")
                self.assertEqual(res["reason"], "WARMUP")
            else:
                self.assertEqual(res["state"], "STILL")
                self.assertEqual(res["reason"], "OK")
        self.assertNotIn("MOTION", [s for s, _ in fb_states])

        # Transition back from unguarded proc_wireless to BSSID-guarded signal_poll -> resets to WARMUP
        t_back = t_fb + 5 * 0.5
        back_states = []
        for i in range(5):
            res = det.update(
                t_back + i * 0.5,
                {"rssi_dbm": -58.0, "source": "signal_poll", "bssid": "aa:bb:cc:dd:ee:02"},
            )
            back_states.append((res["state"], res["reason"]))
            if i == 0:
                self.assertEqual(res["state"], "STANDBY")
                self.assertEqual(res["reason"], "WARMUP")
                self.assertEqual(res["window_samples"], 1)
                self.assertIs(res["roam_guard_active"], True)
                self.assertEqual(det.current_bssid, "aa:bb:cc:dd:ee:02")
        self.assertNotIn("MOTION", [s for s, _ in back_states])
        self.assertEqual(back_states[-1], ("STILL", "OK"))

    def test_continuous_proc_wireless_warms_up_once_and_classifies_normally(self):
        cfg = wml.DetectorConfig(
            window_s=30.0,
            short_window_s=10.0,
            warmup_samples=4,
            variance_threshold=1.5,
            z_threshold=2.5,
        )
        det = wml.MotionDetector(cfg)

        t = 200.0
        for i in range(8):
            res = det.update(
                t + i * 0.5,
                {"rssi_dbm": -60.0, "source": "proc_wireless", "bssid": None, "roam_guard_active": False},
            )
            if i < 3:
                self.assertEqual(res["state"], "STANDBY")
                self.assertEqual(res["reason"], "WARMUP")
            else:
                self.assertEqual(res["state"], "STILL")
                self.assertEqual(res["window_samples"], i + 1)

        # Perturbation triggers MOTION normally without spurious resets
        res = det.update(
            t + 8 * 0.5,
            {"rssi_dbm": -70.0, "source": "proc_wireless", "bssid": None, "roam_guard_active": False},
        )
        self.assertEqual(res["state"], "MOTION")

    def test_hysteresis_hold_reason_in_associated_and_unassociated_modes(self):
        # 1. Associated mode: variance decays into hysteresis band with near-zero z-score
        cfg = wml.DetectorConfig(
            window_s=30.0,
            short_window_s=10.0,
            ewma_alpha=0.15,
            warmup_samples=4,
            variance_threshold=2.0,
            z_threshold=2.5,
            hysteresis_ratio=0.7,
        )
        det = wml.MotionDetector(cfg)

        t = 300.0
        for i in range(6):
            res = det.update(
                t + i * 0.5,
                {"rssi_dbm": -55.0, "source": "signal_poll", "bssid": "aa:bb:cc:dd:ee:01"},
            )
        self.assertEqual(res["state"], "STILL")

        # Induce variance-driven MOTION
        t_m = t + 6 * 0.5
        for idx, rssi in enumerate([-59.0, -51.0, -59.0, -51.0]):
            res = det.update(
                t_m + idx * 0.5,
                {"rssi_dbm": rssi, "source": "signal_poll", "bssid": "aa:bb:cc:dd:ee:01"},
            )
        self.assertEqual(res["state"], "MOTION")
        self.assertEqual(res["reason"], "VARIANCE_EXCEEDED")

        # Return to steady -55.0 so short_var decays through [1.4, 2.0) while |z_score| < 2.5
        t_decay = t_m + 4 * 0.5
        saw_hysteresis_hold = False
        for idx in range(30):
            res = det.update(
                t_decay + idx * 0.5,
                {"rssi_dbm": -55.0, "source": "signal_poll", "bssid": "aa:bb:cc:dd:ee:01"},
            )
            if (
                res["state"] == "MOTION"
                and res["variance"] < cfg.variance_threshold
                and abs(res["z_score"]) < cfg.z_threshold
            ):
                self.assertEqual(res["reason"], "HYSTERESIS_HOLD")
                saw_hysteresis_hold = True
        self.assertTrue(saw_hysteresis_hold, "Expected HYSTERESIS_HOLD during associated variance decay")
        self.assertEqual(res["state"], "STILL")
        self.assertEqual(res["reason"], "OK")

        # 2. Unassociated scan mode: aggregate variance decays into hysteresis band
        ucfg = wml.DetectorConfig(
            window_s=60.0,
            short_window_s=10.0,
            ambient_short_window_s=36.0,
            ambient_warmup_samples=3,
            ambient_top_k=2,
            variance_threshold=2.0,
            z_threshold=2.5,
            hysteresis_ratio=0.7,
        )
        udet = wml.MotionDetector(ucfg)

        def make_scan(r1: float, r2: float):
            return {
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "scan_fresh": True,
                "ambient_bssids": [
                    {"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": r1},
                    {"bssid": "aa:bb:cc:dd:ee:02", "rssi_dbm": r2},
                ],
            }

        ut = 10.0
        for i in range(4):
            res = udet.update(ut + i * 2.0, make_scan(-55.0, -65.0))
        self.assertEqual(res["state"], "STILL")

        # Induce variance-driven MOTION across ambient APs
        ut += 8.0
        for i, (r1, r2) in enumerate([(-59.0, -61.0), (-51.0, -69.0)]):
            res = udet.update(ut + i * 2.0, make_scan(r1, r2))
        self.assertEqual(res["state"], "MOTION")
        self.assertEqual(res["reason"], "VARIANCE_EXCEEDED")

        # Steady scans decay agg_var through [1.4, 2.0) while agg_z < 2.5
        ut += 4.0
        saw_ambient_hold = False
        for i in range(30):
            res = udet.update(ut + i * 2.0, make_scan(-55.0, -65.0))
            if (
                res["state"] == "MOTION"
                and res["variance"] < ucfg.variance_threshold
                and abs(res["z_score"]) < ucfg.z_threshold
            ):
                self.assertEqual(res["reason"], "HYSTERESIS_HOLD")
                saw_ambient_hold = True
        self.assertTrue(saw_ambient_hold, "Expected HYSTERESIS_HOLD during unassociated variance decay")
        self.assertEqual(res["state"], "STILL")
        self.assertEqual(res["reason"], "OK")

    def test_associated_zscore_exceeded_at_n6_from_prior_baseline(self):
        cfg = wml.DetectorConfig(
            window_s=30.0,
            short_window_s=10.0,
            ewma_alpha=0.15,
            warmup_samples=6,
            variance_threshold=1.5,
            z_threshold=2.5,
            min_std_dbm=0.5,
        )
        det = wml.MotionDetector(cfg)

        # 5 stationary samples during warmup at -55.0 dBm
        t = 100.0
        for idx in range(5):
            res = det.update(t + idx * 0.5, {"rssi_dbm": -55.0, "source": "signal_poll"})
            self.assertEqual(res["state"], "STANDBY")
            self.assertEqual(res["reason"], "WARMUP")

        # 6th sample (N=6): 2.0 dB step stays below variance_threshold (0.6667 < 1.5)
        # but must exceed z_threshold (|z| = 4.0 > 2.5) using prior-only baseline_std
        res = det.update(t + 5 * 0.5, {"rssi_dbm": -57.0, "source": "signal_poll"})
        self.assertEqual(res["window_samples"], 6)
        self.assertEqual(res["short_window_samples"], 6)
        self.assertTrue(res["warmup_complete"])
        self.assertLess(res["variance"], cfg.variance_threshold)
        self.assertGreater(abs(res["z_score"]), cfg.z_threshold)
        self.assertAlmostEqual(res["z_score"], -4.0, places=4)
        self.assertEqual(res["state"], "MOTION")
        self.assertEqual(res["reason"], "ZSCORE_EXCEEDED")

    def test_unassociated_scan_zscore_exceeded_for_n3_through_n6(self):
        for n_samples in (3, 4, 5, 6):
            with self.subTest(n_samples=n_samples):
                cfg = wml.DetectorConfig(
                    window_s=30.0,
                    short_window_s=10.0,
                    ambient_short_window_s=20.0,
                    ambient_warmup_samples=3,
                    ambient_top_k=3,
                    variance_threshold=1.5,
                    z_threshold=2.5,
                    min_std_dbm=0.5,
                )
                det = wml.MotionDetector(cfg)

                # N-1 stationary scans at 5 s cadence across 3 ambient BSSIDs
                base_entries = [
                    ("aa:bb:cc:dd:ee:01", -55.0),
                    ("aa:bb:cc:dd:ee:02", -62.0),
                    ("aa:bb:cc:dd:ee:03", -70.0),
                ]
                for idx in range(n_samples - 1):
                    det.update(
                        10.0 + idx * 5.0,
                        {
                            "source": "scan_results",
                            "sensing_mode": "unassociated_scan",
                            "scan_fresh": True,
                            "ambient_bssids": [
                                {"bssid": b, "rssi_dbm": r} for b, r in base_entries
                            ],
                        },
                    )

                # Nth scan: 2.0 dB step across all 3 BSSIDs stays below variance_threshold
                # (1.3333 at N=3 down to 0.6667 at N=6) but triggers ZSCORE_EXCEEDED
                res = det.update(
                    10.0 + (n_samples - 1) * 5.0,
                    {
                        "source": "scan_results",
                        "sensing_mode": "unassociated_scan",
                        "scan_fresh": True,
                        "ambient_bssids": [
                            {"bssid": b, "rssi_dbm": r - 2.0} for b, r in base_entries
                        ],
                    },
                )
                self.assertTrue(res["warmup_complete"])
                self.assertLess(res["variance"], cfg.variance_threshold)
                self.assertGreater(res["z_score"], cfg.z_threshold)
                self.assertAlmostEqual(res["z_score"], 4.0, places=4)
                self.assertEqual(res["state"], "MOTION")
                self.assertEqual(res["reason"], "ZSCORE_EXCEEDED")

    def test_prior_baseline_std_fallback_after_window_eviction(self):
        # Associated mode with 0 prior samples remaining after window eviction
        cfg_zero = wml.DetectorConfig(
            window_s=30.0,
            short_window_s=10.0,
            warmup_samples=1,
            variance_threshold=1.5,
            z_threshold=2.5,
            min_std_dbm=0.5,
        )
        det_zero = wml.MotionDetector(cfg_zero)
        res0 = det_zero.update(10.0, {"rssi_dbm": -55.0, "source": "signal_poll"})
        self.assertEqual(res0["state"], "STILL")

        # Gap > window_s evicts prior sample so 0 prior samples remain; falls back to min_std_dbm
        res1 = det_zero.update(50.0, {"rssi_dbm": -57.0, "source": "signal_poll"})
        self.assertEqual(res1["window_samples"], 1)
        self.assertAlmostEqual(res1["z_score"], -4.0, places=4)
        self.assertEqual(res1["state"], "MOTION")
        self.assertEqual(res1["reason"], "ZSCORE_EXCEEDED")

        # Associated mode with 1 prior sample remaining after window eviction
        cfg_one = wml.DetectorConfig(
            window_s=30.0,
            short_window_s=10.0,
            warmup_samples=2,
            variance_threshold=1.5,
            z_threshold=2.5,
            min_std_dbm=0.5,
        )
        det_one = wml.MotionDetector(cfg_one)
        det_one.update(0.0, {"rssi_dbm": -55.0, "source": "signal_poll"})
        det_one.update(28.0, {"rssi_dbm": -55.0, "source": "signal_poll"})
        # At t=35.0, cutoff=5.0 evicts t=0.0, leaving 1 prior sample (t=28.0)
        res_one = det_one.update(35.0, {"rssi_dbm": -56.5, "source": "signal_poll"})
        self.assertEqual(res_one["window_samples"], 2)
        self.assertLess(res_one["variance"], cfg_one.variance_threshold)
        self.assertAlmostEqual(res_one["z_score"], -3.0, places=4)
        self.assertEqual(res_one["state"], "MOTION")
        self.assertEqual(res_one["reason"], "ZSCORE_EXCEEDED")

        # Unassociated scan mode with 1 prior sample remaining after window eviction
        cfg_amb = wml.DetectorConfig(
            window_s=30.0,
            short_window_s=10.0,
            ambient_short_window_s=20.0,
            ambient_warmup_samples=2,
            ambient_top_k=3,
            variance_threshold=1.5,
            z_threshold=2.5,
            min_std_dbm=0.5,
        )
        det_amb = wml.MotionDetector(cfg_amb)
        base_entries = [
            ("aa:bb:cc:dd:ee:01", -55.0),
            ("aa:bb:cc:dd:ee:02", -62.0),
            ("aa:bb:cc:dd:ee:03", -70.0),
        ]
        for ts in (0.0, 25.0):
            det_amb.update(
                ts,
                {
                    "source": "scan_results",
                    "sensing_mode": "unassociated_scan",
                    "scan_fresh": True,
                    "ambient_bssids": [{"bssid": b, "rssi_dbm": r} for b, r in base_entries],
                },
            )
        # At t=35.0, cutoff=5.0 evicts t=0.0, leaving 1 prior sample (t=25.0) per BSSID
        res_amb = det_amb.update(
            35.0,
            {
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "scan_fresh": True,
                "ambient_bssids": [
                    {"bssid": b, "rssi_dbm": r - 1.5} for b, r in base_entries
                ],
            },
        )
        self.assertTrue(res_amb["warmup_complete"])
        self.assertLess(res_amb["variance"], cfg_amb.variance_threshold)
        self.assertAlmostEqual(res_amb["z_score"], 3.0, places=4)
        self.assertEqual(res_amb["state"], "MOTION")
        self.assertEqual(res_amb["reason"], "ZSCORE_EXCEEDED")

    def test_associated_1hz_5s_window_jittered_spacing_exits_warmup_and_stays_still(self):
        cfg = wml.DetectorConfig(
            window_s=30.0,
            short_window_s=5.0,
            warmup_samples=6,
            variance_threshold=1.5,
            z_threshold=2.5,
        )
        det = wml.MotionDetector(cfg)

        t = 100.0
        for idx in range(30):
            res = det.update(
                t + idx * 1.001,
                {"rssi_dbm": -55.0, "source": "signal_poll", "bssid": "aa:bb:cc:dd:ee:01"},
            )
            if idx < 5:
                self.assertEqual(res["state"], "STANDBY")
                self.assertEqual(res["reason"], "WARMUP")
                self.assertFalse(res["warmup_complete"])
                self.assertIsNone(res["variance"])
                self.assertIsNone(res["std_dbm"])
                self.assertIsNone(res["z_score"])
            else:
                self.assertEqual(res["state"], "STILL", msg=f"unexpected state on tick {idx + 1}")
                self.assertEqual(res["reason"], "OK")
                self.assertTrue(res["warmup_complete"])
                self.assertIsNotNone(res["variance"])
                self.assertIsNotNone(res["std_dbm"])
                self.assertIsNotNone(res["z_score"])

    def test_associated_8_1s_and_severe_stalls_preserve_warmup_latch(self):
        cfg = wml.DetectorConfig(
            window_s=30.0,
            short_window_s=10.0,
            warmup_samples=6,
            variance_threshold=1.5,
            z_threshold=2.5,
        )
        det = wml.MotionDetector(cfg)

        # Warm up at default 2 Hz (0.5 s spacing)
        t = 100.0
        for _ in range(12):
            res = det.update(t, {"rssi_dbm": -55.0, "source": "signal_poll", "bssid": "aa:bb:cc:dd:ee:01"})
            t += 0.5
        self.assertEqual(res["state"], "STILL")
        self.assertTrue(res["warmup_complete"])

        # 8.1 s stall: short_vals drops below warmup_samples (6) but stays >= 2
        t_stall_8_1 = (t - 0.5) + 8.1
        res_8_1 = det.update(
            t_stall_8_1,
            {"rssi_dbm": -55.0, "source": "signal_poll", "bssid": "aa:bb:cc:dd:ee:01"},
        )
        self.assertTrue(res_8_1["warmup_complete"])
        self.assertIsNotNone(res_8_1["variance"])
        self.assertEqual(res_8_1["state"], "STILL")
        self.assertNotEqual(res_8_1["reason"], "WARMUP")

        # 12.0 s stall: short_vals drops to 1 sample, falls back to _window within window_s
        t_stall_12 = t_stall_8_1 + 12.0
        res_12 = det.update(
            t_stall_12,
            {"rssi_dbm": -55.0, "source": "signal_poll", "bssid": "aa:bb:cc:dd:ee:01"},
        )
        self.assertEqual(res_12["short_window_samples"], 1)
        self.assertGreaterEqual(res_12["window_samples"], 2)
        self.assertTrue(res_12["warmup_complete"])
        self.assertIsNotNone(res_12["variance"])
        self.assertEqual(res_12["state"], "STILL")
        self.assertNotEqual(res_12["reason"], "WARMUP")

        # 35.0 s stall (> window_s=30.0): _window has only 1 sample, holds prior live state without WARMUP
        t_stall_35 = t_stall_12 + 35.0
        res_35 = det.update(
            t_stall_35,
            {"rssi_dbm": -55.0, "source": "signal_poll", "bssid": "aa:bb:cc:dd:ee:01"},
        )
        self.assertEqual(res_35["window_samples"], 1)
        self.assertEqual(res_35["short_window_samples"], 1)
        self.assertTrue(res_35["warmup_complete"])
        self.assertEqual(res_35["state"], "STILL")
        self.assertFalse(res_35["state_changed"])
        self.assertNotEqual(res_35["reason"], "WARMUP")

    def test_unassociated_10s_spacing_and_15_1s_and_severe_stalls(self):
        def make_scan(r1: float = -55.0, r2: float = -62.0):
            return {
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "scan_fresh": True,
                "ambient_bssids": [
                    {"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": r1},
                    {"bssid": "aa:bb:cc:dd:ee:02", "rssi_dbm": r2},
                ],
            }

        # 1. 10.001 s scan spacing with default ambient_short_window_s=20.0, ambient_warmup_samples=3
        cfg_10s = wml.DetectorConfig(
            window_s=30.0,
            short_window_s=10.0,
            ambient_short_window_s=20.0,
            ambient_warmup_samples=3,
        )
        det_10s = wml.MotionDetector(cfg_10s)
        for idx in range(8):
            res = det_10s.update(100.0 + idx * 10.001, make_scan())
            if idx < 2:
                self.assertEqual(res["state"], "STANDBY")
                self.assertEqual(res["reason"], "WARMUP")
                self.assertFalse(res["warmup_complete"])
                self.assertIsNone(res["variance"])
            else:
                self.assertEqual(res["state"], "STILL", msg=f"unexpected state on tick {idx + 1}")
                self.assertTrue(res["warmup_complete"])
                self.assertIsNotNone(res["variance"])

        # 2. Default 5 s spacing with 15.1 s, 22.0 s, and 35.0 s stalls
        det_stall = wml.MotionDetector(cfg_10s)
        t = 10.0
        for _ in range(4):
            res = det_stall.update(t, make_scan())
            t += 5.0
        self.assertEqual(res["state"], "STILL")
        self.assertTrue(res["warmup_complete"])

        # 15.1 s stall: 2 samples remain in ambient_short_window_s
        t_15_1 = (t - 5.0) + 15.1
        res_15_1 = det_stall.update(t_15_1, make_scan())
        self.assertTrue(res_15_1["warmup_complete"])
        self.assertIsNotNone(res_15_1["variance"])
        self.assertEqual(res_15_1["state"], "STILL")
        self.assertNotEqual(res_15_1["reason"], "WARMUP")

        # 22.0 s stall: 1 sample in short_vals, >= 2 in _ambient_windows within window_s
        t_22 = t_15_1 + 22.0
        res_22 = det_stall.update(t_22, make_scan())
        self.assertTrue(res_22["warmup_complete"])
        self.assertIsNotNone(res_22["variance"])
        self.assertEqual(res_22["state"], "STILL")
        self.assertNotEqual(res_22["reason"], "WARMUP")

        # 35.0 s stall (> window_s=30.0): holds prior live state without reverting to WARMUP
        t_35 = t_22 + 35.0
        res_35 = det_stall.update(t_35, make_scan())
        self.assertTrue(res_35["warmup_complete"])
        self.assertEqual(res_35["state"], "STILL")
        self.assertFalse(res_35["state_changed"])
        self.assertNotEqual(res_35["reason"], "WARMUP")

        # Explicit INSUFFICIENT_AMBIENT_BSS clears the ambient warmup latch
        res_insuff = det_stall.update(
            t_35 + 5.0,
            {
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "scan_fresh": True,
                "ambient_bssids": [{"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -55.0}],
            },
        )
        self.assertEqual(res_insuff["state"], "STANDBY")
        self.assertEqual(res_insuff["reason"], "INSUFFICIENT_AMBIENT_BSS")
        self.assertFalse(res_insuff["warmup_complete"])

        res_rewarm = det_stall.update(t_35 + 10.0, make_scan())
        self.assertEqual(res_rewarm["state"], "STANDBY")
        self.assertEqual(res_rewarm["reason"], "WARMUP")
        self.assertFalse(res_rewarm["warmup_complete"])

    def test_unassociated_scan_rejects_stale_scan_without_baseline(self):
        det = wml.MotionDetector(
            wml.DetectorConfig(ambient_warmup_samples=2, ambient_short_window_s=20.0)
        )
        stale_reading = {
            "source": "scan_results",
            "sensing_mode": "unassociated_scan",
            "scan_fresh": False,
            "ambient_bssids": [
                {"bssid": "aa:bb:cc:dd:ee:01", "freq_mhz": 5180, "rssi_dbm": -55.0},
                {"bssid": "aa:bb:cc:dd:ee:02", "freq_mhz": 2437, "rssi_dbm": -62.0},
            ],
        }
        fresh_reading = dict(stale_reading, scan_fresh=True)

        # 1. Direct scan_fresh=False before any live baseline stays STANDBY with null metrics
        res0 = det.update(1.0, stale_reading)
        self.assertEqual(res0["state"], "STANDBY")
        self.assertEqual(res0["link_status"], "STANDBY")
        self.assertEqual(res0["reason"], "STALE_SCAN_WITHOUT_BASELINE")
        self.assertFalse(res0["state_changed"])
        self.assertIsNone(res0["rssi_dbm"])
        self.assertIsNone(res0["ewma_dbm"])
        self.assertIsNone(res0["variance"])
        self.assertIsNone(res0["std_dbm"])
        self.assertIsNone(res0["z_score"])
        self.assertEqual(res0["bssid_vectors"], [])
        self.assertEqual(res0["window_samples"], 0)
        self.assertEqual(res0["reconnect_count"], 0)
        self.assertEqual(det._ambient_windows, {})

        # 2. Warm up with fresh scans to LIVE/STILL, then verify scan_fresh=False holds STILL
        det.update(5.0, fresh_reading)
        res_still = det.update(10.0, fresh_reading)
        self.assertEqual(res_still["state"], "STILL")
        self.assertEqual(res_still["link_status"], "LIVE")
        res_held = det.update(10.5, stale_reading)
        self.assertEqual(res_held["state"], "STILL")
        self.assertEqual(res_held["link_status"], "LIVE")
        self.assertFalse(res_held["state_changed"])

        # 3. Direct scan_fresh=False after reset_ambient_windows() drops to STANDBY without ingesting
        det.reset_ambient_windows()
        res_after_reset = det.update(11.0, stale_reading)
        self.assertEqual(res_after_reset["state"], "STANDBY")
        self.assertEqual(res_after_reset["link_status"], "STANDBY")
        self.assertEqual(res_after_reset["reason"], "STALE_SCAN_WITHOUT_BASELINE")
        self.assertIsNone(res_after_reset["rssi_dbm"])
        self.assertIsNone(res_after_reset["ewma_dbm"])
        self.assertIsNone(res_after_reset["variance"])
        self.assertIsNone(res_after_reset["std_dbm"])
        self.assertIsNone(res_after_reset["z_score"])
        self.assertEqual(res_after_reset["bssid_vectors"], [])
        self.assertEqual(res_after_reset["window_samples"], 0)
        self.assertEqual(res_after_reset["reconnect_count"], 0)
        self.assertEqual(det._ambient_windows, {})

        # 4. Error-induced STANDBY followed by scan_fresh=False stays STANDBY without flapping
        res_err = det.update(12.0, None, error_reason="WPA_CTRL_UNRESPONSIVE")
        self.assertEqual(res_err["state"], "STANDBY")
        self.assertEqual(res_err["link_status"], "STANDBY")
        res_stale = det.update(12.5, stale_reading)
        self.assertEqual(res_stale["state"], "STANDBY")
        self.assertEqual(res_stale["link_status"], "STANDBY")
        self.assertFalse(res_stale["state_changed"])
        self.assertIsNone(res_stale["rssi_dbm"])
        self.assertEqual(res_stale["reconnect_count"], 0)
        self.assertEqual(det._ambient_windows, {})

    def test_unassociated_scan_deduplicates_single_bssid_and_prevents_frame1_warmup(self):
        cfg = wml.DetectorConfig(
            window_s=30.0,
            short_window_s=10.0,
            ambient_short_window_s=20.0,
            ambient_warmup_samples=3,
            ambient_top_k=5,
            variance_threshold=1.5,
            z_threshold=2.5,
        )
        det = wml.MotionDetector(cfg)

        # Mixed-case and whitespace-padded duplicates for 1 physical AP plus whitespace-only BSSIDs
        res = det.update(
            10.0,
            {
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "scan_fresh": True,
                "ambient_bssids": [
                    {"bssid": "AA:BB:CC:DD:EE:01", "rssi_dbm": -50.0, "freq_mhz": 5180},
                    {"bssid": " aa:bb:cc:dd:ee:01 ", "rssi_dbm": -75.0, "freq_mhz": 5180},
                    {"bssid": "\tAa:Bb:Cc:Dd:Ee:01\n", "rssi_dbm": -62.0, "freq_mhz": 5180},
                    {"bssid": "   ", "rssi_dbm": -55.0, "freq_mhz": 2437},
                    {"bssid": "", "rssi_dbm": -58.0, "freq_mhz": 2412},
                ],
            },
        )
        self.assertEqual(res["state"], "STANDBY")
        self.assertEqual(res["link_status"], "STANDBY")
        self.assertEqual(res["reason"], "INSUFFICIENT_AMBIENT_BSS")
        self.assertEqual(res["ambient_bssid_count"], 1)
        self.assertFalse(res["warmup_complete"])
        self.assertEqual(res["bssid_vectors"], [])
        self.assertEqual(res["window_samples"], 0)
        self.assertEqual(det._ambient_windows, {})

        # Establish a live baseline with 2 distinct APs, then verify scan_fresh=False with only
        # duplicate rows for 1 AP still resets to STANDBY / INSUFFICIENT_AMBIENT_BSS
        fresh_two_aps = {
            "source": "scan_results",
            "sensing_mode": "unassociated_scan",
            "scan_fresh": True,
            "ambient_bssids": [
                {"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -55.0, "freq_mhz": 5180},
                {"bssid": "aa:bb:cc:dd:ee:02", "rssi_dbm": -62.0, "freq_mhz": 2437},
            ],
        }
        for i in range(3):
            res_live = det.update(20.0 + i * 5.0, fresh_two_aps)
        self.assertEqual(res_live["state"], "STILL")
        self.assertEqual(res_live["link_status"], "LIVE")
        self.assertTrue(res_live["warmup_complete"])

        res_stale_dup = det.update(
            32.0,
            {
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "scan_fresh": False,
                "ambient_bssids": [
                    {"bssid": "AA:BB:CC:DD:EE:01", "rssi_dbm": -55.0},
                    {"bssid": " aa:bb:cc:dd:ee:01 ", "rssi_dbm": -56.0},
                ],
            },
        )
        self.assertEqual(res_stale_dup["state"], "STANDBY")
        self.assertEqual(res_stale_dup["link_status"], "STANDBY")
        self.assertEqual(res_stale_dup["reason"], "INSUFFICIENT_AMBIENT_BSS")
        self.assertEqual(res_stale_dup["ambient_bssid_count"], 1)
        self.assertFalse(res_stale_dup["warmup_complete"])
        self.assertEqual(det._ambient_windows, {})

    def test_unassociated_scan_deduplicates_keeps_strongest_rssi_freq_and_top_k(self):
        cfg = wml.DetectorConfig(
            window_s=30.0,
            short_window_s=10.0,
            ambient_short_window_s=20.0,
            ambient_warmup_samples=3,
            ambient_top_k=4,
            variance_threshold=1.5,
            z_threshold=2.5,
        )
        det = wml.MotionDetector(cfg)

        # 5 duplicate rows for AP1 (including stronger RSSI and equal-RSSI freq recovery)
        # plus 3 distinct APs -> must not evict AP2/AP3/AP4 from top_k=4 or latch warmup on frame 1
        res = det.update(
            100.0,
            {
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "scan_fresh": True,
                "ambient_bssids": [
                    {"bssid": "AA:BB:CC:DD:EE:01", "rssi_dbm": -58.0, "freq_mhz": None},
                    {"bssid": " aa:bb:cc:dd:ee:01 ", "rssi_dbm": -52.0, "freq_mhz": None},
                    {"bssid": "Aa:Bb:Cc:Dd:Ee:01", "rssi_dbm": -52.0, "freq_mhz": 5180},
                    {"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -52.0, "freq_mhz": None},
                    {"bssid": "AA:bb:CC:dd:EE:01", "rssi_dbm": -70.0, "freq_mhz": 2412},
                    {"bssid": " aa:bb:cc:dd:ee:02 ", "rssi_dbm": -60.0, "freq": 2437},
                    {"bssid": "AA:BB:CC:DD:EE:02", "rssi_dbm": -60.0},
                    {"bssid": "aa:bb:cc:dd:ee:03", "rssi_dbm": -65.0, "frequency_mhz": 5200},
                    {"bssid": "aa:bb:cc:dd:ee:04", "rssi_dbm": -72.0, "freq_mhz": 2462},
                ],
            },
        )
        self.assertEqual(res["link_status"], "LIVE")
        self.assertEqual(res["state"], "STANDBY")
        self.assertEqual(res["reason"], "WARMUP")
        self.assertFalse(res["warmup_complete"])
        self.assertEqual(res["ambient_bssid_count"], 4)
        self.assertEqual(res["window_samples"], 4)

        vectors = res["bssid_vectors"]
        self.assertEqual(
            [v["bssid"] for v in vectors],
            [
                "aa:bb:cc:dd:ee:01",
                "aa:bb:cc:dd:ee:02",
                "aa:bb:cc:dd:ee:03",
                "aa:bb:cc:dd:ee:04",
            ],
        )
        by_bssid = {v["bssid"]: v for v in vectors}
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:01"]["rssi_dbm"], -52.0)
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:01"]["freq_mhz"], 5180)
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:02"]["rssi_dbm"], -60.0)
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:02"]["freq_mhz"], 2437)
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:03"]["freq_mhz"], 5200)
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:04"]["freq_mhz"], 2462)
        for bssid in by_bssid:
            self.assertEqual(len(det._ambient_windows[bssid]), 1)

        # Repeated frames with mixed-case duplicates of steady APs warm up cleanly to STILL (no false MOTION)
        for idx in (1, 2):
            res = det.update(
                100.0 + idx * 5.0,
                {
                    "source": "scan_results",
                    "sensing_mode": "unassociated_scan",
                    "scan_fresh": True,
                    "ambient_bssids": [
                        {"bssid": "AA:BB:CC:DD:EE:01", "rssi_dbm": -70.0, "freq_mhz": 5180},
                        {"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -52.0, "freq_mhz": 5180},
                        {"bssid": "aa:bb:cc:dd:ee:02", "rssi_dbm": -60.0, "freq_mhz": 2437},
                        {"bssid": "aa:bb:cc:dd:ee:03", "rssi_dbm": -65.0, "freq_mhz": 5200},
                        {"bssid": "aa:bb:cc:dd:ee:04", "rssi_dbm": -72.0, "freq_mhz": 2462},
                    ],
                },
            )
        self.assertEqual(res["state"], "STILL")
        self.assertEqual(res["reason"], "OK")
        self.assertTrue(res["warmup_complete"])
        for bssid in by_bssid:
            self.assertEqual(len(det._ambient_windows[bssid]), 3)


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
                "aa:bb:cc:dd:ee:02\t2437\t-62\t[WPA2-PSK-CCMP][ESS]\tAP2\n"
            ),
            (
                "bssid / frequency / signal level / flags / ssid\n"
                "aa:bb:cc:dd:ee:01\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tAP1\n"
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

        # First scan at t=100.0 triggers SCAN; rapid polls at t=100.5, 101.0 must NOT trigger SCAN
        daemon.step()
        clock["t"] = 100.5
        daemon.step()
        clock["t"] = 101.0
        daemon.step()
        self.assertEqual(server.received_cmds.count("SCAN"), 1)

        # Advance by 5.0 s per scan through stationary warm-up -> STILL
        clock["t"] = 105.0
        daemon.step()
        clock["t"] = 110.0
        doc_still = daemon.step()
        self.assertEqual(doc_still["state"], "STILL")
        self.assertEqual(doc_still["sensing_mode"], "unassociated_scan")
        self.assertEqual(doc_still["ambient_bssid_count"], 2)
        self.assertEqual(server.received_cmds.count("SCAN"), 3)

        # Next two scans have strong multipath swing -> MOTION
        clock["t"] = 115.0
        doc_m1 = daemon.step()
        clock["t"] = 120.0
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

    def test_unassociated_scan_fallback_on_signal_poll_fail_and_rssi_missing(self):
        td = tempfile.mkdtemp(prefix="mlab_spfail_")
        self.addCleanup(shutil.rmtree, td, True)
        sock_path = os.path.join(td, "wlan0")
        missing_proc = os.path.join(td, "no_such_proc_wireless")
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")

        scan_reply = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:dd:ee:01\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tAP1\n"
            "aa:bb:cc:dd:ee:02\t2437\t-62\t[WPA2-PSK-CCMP][ESS]\tAP2\n"
        )
        mode = {
            "signal_poll": "FAIL\n",
            "status": "wpa_state=DISCONNECTED\n",
        }

        def handle_cmd(cmd: str):
            if cmd == "SIGNAL_POLL":
                return mode["signal_poll"]
            if cmd == "STATUS":
                return mode["status"]
            if cmd == "SCAN":
                return "OK\n"
            if cmd == "SCAN_RESULTS":
                return scan_reply
            return "FAIL\n"

        server = FakeWpaServer(sock_path, handle_cmd)
        server.start()
        self.addCleanup(server.close)

        clock = {"t": 200.0}
        client = wml.WpaSignalClient(sock_path=sock_path, timeout_s=0.15, client_dir=td)
        sampler = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=missing_proc,
            iface="wlan0",
            unassociated_scan_mode=True,
            scan_interval_s=5.0,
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

        # 1. SIGNAL_POLL=FAIL + unreadable /proc/net/wireless + STATUS=DISCONNECTED -> scans & warms up to STILL
        for step_idx in range(3):
            doc = daemon.step()
            clock["t"] += 5.0
        self.assertEqual(doc["state"], "STILL")
        self.assertEqual(doc["link_status"], "LIVE")
        self.assertEqual(doc["sensing_mode"], "unassociated_scan")
        self.assertEqual(doc["ambient_bssid_count"], 2)
        self.assertGreaterEqual(server.received_cmds.count("STATUS"), 3)
        self.assertEqual(server.received_cmds.count("SCAN"), 3)

        # 2. SIGNAL_POLL missing RSSI line (WPA_RSSI_MISSING) + DISCONNECTED STATUS -> still scans
        mode["signal_poll"] = "LINKSPEED=0\nFREQUENCY=2412\n"
        mode["status"] = "wpa_state=DISCONNECTED\n"
        reading, err = sampler.sample()
        self.assertIsNone(err)
        self.assertIsNotNone(reading)
        self.assertEqual(reading["sensing_mode"], "unassociated_scan")
        self.assertEqual(len(reading["ambient_bssids"]), 2)

        # 2b. SIGNAL_POLL missing RSSI line + STATUS=FAIL (unverified) -> fail closed without scanning
        scans_before = server.received_cmds.count("SCAN")
        mode["status"] = "FAIL\n"
        clock["t"] += 5.0
        reading, err = sampler.sample()
        self.assertIsNone(reading)
        self.assertEqual(err, "WPA_STATUS_UNVERIFIED")
        self.assertEqual(server.received_cmds.count("SCAN"), scans_before)

        # 3. STATUS reports wpa_state=COMPLETED -> do NOT scan; fall through to combined error
        scans_before = server.received_cmds.count("SCAN")
        mode["signal_poll"] = "FAIL\n"
        mode["status"] = "bssid=aa:bb:cc:dd:ee:01\nwpa_state=COMPLETED\n"
        clock["t"] += 5.0
        reading, err = sampler.sample()
        self.assertIsNone(reading)
        self.assertEqual(err, "WPA_SIGNAL_POLL_FAIL_AND_PROC_WIRELESS_UNAVAILABLE")
        self.assertEqual(server.received_cmds.count("SCAN"), scans_before)

        # Also verify WPA_RSSI_MISSING with wpa_state=COMPLETED falls through
        mode["signal_poll"] = "LINKSPEED=72\n"
        reading, err = sampler.sample()
        self.assertIsNone(reading)
        self.assertEqual(err, "WPA_RSSI_MISSING_AND_PROC_WIRELESS_UNAVAILABLE")
        self.assertEqual(server.received_cmds.count("SCAN"), scans_before)

        # 4. unassociated_scan_mode=False -> queries STATUS and returns WIFI_DISCONNECTED without scanning
        mode["signal_poll"] = "FAIL\n"
        mode["status"] = "wpa_state=DISCONNECTED\n"
        status_before = server.received_cmds.count("STATUS")
        scans_before = server.received_cmds.count("SCAN")
        sampler_off = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=missing_proc,
            iface="wlan0",
            unassociated_scan_mode=False,
        )
        reading, err = sampler_off.sample()
        self.assertIsNone(reading)
        self.assertEqual(err, "WIFI_DISCONNECTED")
        self.assertEqual(server.received_cmds.count("STATUS"), status_before + 1)
        self.assertEqual(server.received_cmds.count("SCAN"), scans_before)

        # 5. STATUS timeout -> returns WPA_CTRL_UNRESPONSIVE without scanning
        scans_before = server.received_cmds.count("SCAN")
        mode["status"] = None  # FakeWpaServer drops reply -> triggers socket timeout
        clock["t"] += 5.0
        reading, err = sampler.sample()
        self.assertIsNone(reading)
        self.assertEqual(err, "WPA_CTRL_UNRESPONSIVE")
        self.assertEqual(server.received_cmds.count("SCAN"), scans_before)

        # 6. Socket vanishes between SIGNAL_POLL and STATUS -> returns WPA_SOCKET_MOUNT_MISSING without scanning
        def handle_vanish_on_status(cmd: str):
            if cmd == "SIGNAL_POLL":
                return "FAIL\n"
            if cmd == "STATUS":
                try:
                    os.unlink(sock_path)
                except OSError:
                    pass
                return None
            return "FAIL\n"

        server.set_replies(handle_vanish_on_status)
        scans_before = server.received_cmds.count("SCAN")
        clock["t"] += 5.0
        reading, err = sampler.sample()
        self.assertIsNone(reading)
        self.assertEqual(err, "WPA_SOCKET_MOUNT_MISSING")
        self.assertEqual(server.received_cmds.count("SCAN"), scans_before)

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
        optin_args = wml.build_arg_parser().parse_args(["--unassociated-scan-mode", "--scan-interval-s", "7.5"])
        self.assertTrue(optin_args.unassociated_scan_mode)
        self.assertEqual(optin_args.scan_interval_s, 7.5)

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

    def test_steady_state_throttles_atomic_writes_and_transitions_flush_immediately(self):
        from unittest import mock

        td = tempfile.mkdtemp(prefix="mlab_throttle_")
        self.addCleanup(shutil.rmtree, td, True)
        proc_file = os.path.join(td, "wireless")
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")

        def set_rssi(dbm: int):
            with open(proc_file, "w", encoding="utf-8") as fh:
                fh.write(f" wlan0: 0000   55.  {dbm}.  -94.  0 0 0 0 0 0\n")

        set_rssi(-55)
        clock = {"t": 100.0}
        client = wml.WpaSignalClient(sock_path=os.path.join(td, "no_sock"), timeout_s=0.1, client_dir=td)
        sampler = wml.RssiSampler(wpa_client=client, proc_wireless_path=proc_file, iface="wlan0")
        detector = wml.MotionDetector(wml.DetectorConfig(warmup_samples=3))
        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=16384, backup_count=1)
        daemon = wml.WifiMotionLabDaemon(
            sampler=sampler,
            detector=detector,
            state_path=state_file,
            events_writer=writer,
            poll_hz=2.0,
            log_samples=False,
            state_heartbeat_s=3.0,
            monotonic_fn=lambda: clock["t"],
            wall_time_fn=lambda: 1700000000.0 + (clock["t"] - 100.0),
        )
        self.addCleanup(sampler.close)

        real_atomic_write = wml.atomic_write_json
        writes = []

        def spy_write(path, payload):
            writes.append((clock["t"], payload["state"], payload["samples_total"]))
            return real_atomic_write(path, payload)

        with mock.patch.object(wml, "atomic_write_json", side_effect=spy_write):
            # t=100.0: sample 1 (first sample -> immediate flush)
            daemon.step()
            self.assertEqual(len(writes), 1)

            # t=100.5: sample 2 (still STANDBY warmup -> throttled)
            clock["t"] = 100.5
            daemon.step()
            self.assertEqual(len(writes), 1)

            # t=101.0: sample 3 (transitions STANDBY -> STILL -> immediate flush)
            clock["t"] = 101.0
            doc = daemon.step()
            self.assertEqual(doc["state"], "STILL")
            self.assertEqual(len(writes), 2)

            # t=101.5 .. 103.5: 5 steady STILL ticks (< 3.0s since t=101.0 -> all throttled)
            for t in (101.5, 102.0, 102.5, 103.0, 103.5):
                clock["t"] = t
                daemon.step()
            self.assertEqual(len(writes), 2)

            # t=104.0: elapsed 3.0s since t=101.0 -> heartbeat flush
            clock["t"] = 104.0
            daemon.step()
            self.assertEqual(len(writes), 3)
            self.assertEqual(writes[-1], (104.0, "STILL", 9))

            # t=104.5, 105.0: steady STILL ticks -> throttled
            for t in (104.5, 105.0):
                clock["t"] = t
                daemon.step()
            self.assertEqual(len(writes), 3)

            # t=105.5: strong RSSI jump -> MOTION transition flushes immediately (< 3.0s)
            set_rssi(-75)
            clock["t"] = 105.5
            doc_motion = daemon.step()
            self.assertEqual(doc_motion["state"], "MOTION")
            self.assertEqual(len(writes), 4)
            self.assertEqual(writes[-1][1], "MOTION")

        persisted = wml.read_motion_state(state_file)
        self.assertEqual(persisted["state"], "MOTION")
        self.assertEqual(persisted["samples_total"], 12)

        # Transitions-only mode should emit zero per-sample records
        events = wml.read_motion_events(events_file, limit=50)
        self.assertTrue(len(events) >= 2)
        self.assertTrue(all(ev["event"] == "state_transition" for ev in events))

    def test_run_flushes_final_dirty_state_on_max_samples_and_stop(self):
        from unittest import mock

        td = tempfile.mkdtemp(prefix="mlab_final_flush_")
        self.addCleanup(shutil.rmtree, td, True)
        proc_file = os.path.join(td, "wireless")
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000   55.  -55.  -94.  0 0 0 0 0 0\n")

        def make_daemon(clock, on_sleep=None):
            client = wml.WpaSignalClient(sock_path=os.path.join(td, "no_sock"), timeout_s=0.1, client_dir=td)
            sampler = wml.RssiSampler(wpa_client=client, proc_wireless_path=proc_file, iface="wlan0")
            detector = wml.MotionDetector(wml.DetectorConfig(warmup_samples=1))
            writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=16384, backup_count=1)

            def fake_sleep(dt):
                clock["t"] += dt
                if on_sleep is not None:
                    on_sleep()

            return wml.WifiMotionLabDaemon(
                sampler=sampler,
                detector=detector,
                state_path=state_file,
                events_writer=writer,
                poll_hz=2.0,
                log_samples=False,
                state_heartbeat_s=3.0,
                monotonic_fn=lambda: clock["t"],
                sleep_fn=fake_sleep,
            )

        real_atomic_write = wml.atomic_write_json

        # 1. --max-samples=5: sample 1 writes immediately, samples 2-5 throttled, finally flushes sample 5 once
        clock1 = {"t": 10.0}
        writes1 = []
        d1 = make_daemon(clock1)
        with mock.patch.object(
            wml,
            "atomic_write_json",
            side_effect=lambda p, d: (writes1.append(d["samples_total"]), real_atomic_write(p, d)),
        ):
            d1.run(max_samples=5)
        self.assertEqual(writes1, [1, 5])
        self.assertEqual(wml.read_motion_state(state_file)["samples_total"], 5)

        # 2. request_stop() (SIGTERM path) on dirty tick flushes latest state in finally
        clock2 = {"t": 20.0}
        writes2 = []
        holder = {}

        def stop_after_two():
            if holder["d"].samples_total >= 2:
                holder["d"].request_stop()

        d2 = make_daemon(clock2, on_sleep=stop_after_two)
        holder["d"] = d2
        with mock.patch.object(
            wml,
            "atomic_write_json",
            side_effect=lambda p, d: (writes2.append(d["samples_total"]), real_atomic_write(p, d)),
        ):
            d2.run()
        self.assertEqual(writes2, [1, 2])
        self.assertEqual(wml.read_motion_state(state_file)["samples_total"], 2)

        # 3. Exit on already-flushed tick (max_samples=1) does NOT double-write in finally
        clock3 = {"t": 30.0}
        writes3 = []
        d3 = make_daemon(clock3)
        with mock.patch.object(
            wml,
            "atomic_write_json",
            side_effect=lambda p, d: (writes3.append(d["samples_total"]), real_atomic_write(p, d)),
        ):
            d3.run(max_samples=1)
        self.assertEqual(writes3, [1])

    def test_state_heartbeat_and_log_samples_cli_flags(self):
        parser = wml.build_arg_parser()
        default_args = parser.parse_args([])
        self.assertEqual(default_args.state_heartbeat_s, 3.0)
        self.assertEqual(default_args.sample_log_interval_s, 0.0)
        self.assertFalse(default_args.transitions_only)

        hb_args = parser.parse_args(["--state-heartbeat-s", "1.5", "--transitions-only"])
        self.assertEqual(hb_args.state_heartbeat_s, 1.5)
        self.assertTrue(hb_args.transitions_only)

        interval_args = parser.parse_args(["--sample-log-interval-s", "5.0"])
        self.assertEqual(interval_args.sample_log_interval_s, 5.0)
        self.assertFalse(interval_args.transitions_only)

        override_args = parser.parse_args(["--transitions-only", "--log-samples"])
        self.assertFalse(override_args.transitions_only)

        with self.assertRaises(SystemExit):
            parser.parse_args(["--sample-log-interval-s", "-1.0"])

        with self.assertRaises(ValueError):
            wml.WifiMotionLabDaemon(
                sampler=wml.RssiSampler(wpa_client=wml.WpaSignalClient(sock_path="/nonexistent")),
                detector=wml.MotionDetector(),
                state_heartbeat_s=-1.0,
            )

        with self.assertRaises(ValueError):
            wml.WifiMotionLabDaemon(
                sampler=wml.RssiSampler(wpa_client=wml.WpaSignalClient(sock_path="/nonexistent")),
                detector=wml.MotionDetector(),
                sample_log_interval_s=-0.5,
            )

    def test_sample_log_interval_rate_limits_samples_and_preserves_transitions(self):
        td = tempfile.mkdtemp(prefix="mlab_sli_")
        self.addCleanup(shutil.rmtree, td, True)

        # 1. sample_log_interval_s=5.0 throttles non-transition samples to every 5.0s
        #    while logging state_transition events immediately and resetting the timer.
        state_file = os.path.join(td, "state.json")
        events_file = os.path.join(td, "events.jsonl")
        clock = {"mono": 100.0, "wall": 1_750_000_000.0}
        rssi_box = {"rssi": -55.0}

        class _StaticSampler:
            def sample(self):
                return {
                    "rssi_dbm": rssi_box["rssi"],
                    "bssid": "aa:bb:cc:dd:ee:01",
                    "frequency_mhz": 5180,
                    "source": "wpa_signal_poll",
                }, None

            def close(self):
                pass

        daemon = wml.WifiMotionLabDaemon(
            sampler=_StaticSampler(),
            detector=wml.MotionDetector(wml.DetectorConfig(warmup_samples=3)),
            state_path=state_file,
            events_writer=wml.RotatingJsonlWriter(events_file, max_total_bytes=65536),
            poll_hz=2.0,
            log_samples=True,
            sample_log_interval_s=5.0,
            state_heartbeat_s=3.0,
            monotonic_fn=lambda: clock["mono"],
            wall_time_fn=lambda: clock["wall"],
            sleep_fn=lambda _s: None,
        )

        # Drive 25s (51 steps at 2 Hz):
        # - step 0 (100.0): STANDBY transition
        # - step 2 (101.0): STILL transition -> resets interval timer
        # - steady STILL samples expected at 106.0, 111.0
        # - inject motion spike at step 26 (113.0) -> immediate MOTION transition
        #   (only 2.0s after 111.0) -> resets interval timer
        # - return to steady RSSI -> next sample at least 5.0s after last transition
        for step_i in range(51):
            clock["mono"] = 100.0 + step_i * 0.5
            clock["wall"] = 1_750_000_000.0 + step_i * 0.5
            if step_i == 26:
                rssi_box["rssi"] = -40.0
            else:
                rssi_box["rssi"] = -55.0
            daemon.step()

        events = wml.read_motion_events(events_file, limit=200)
        transitions = [ev for ev in events if ev.get("event") == "state_transition"]
        samples = [ev for ev in events if ev.get("event") == "sample"]

        # Immediate transitions: STANDBY, STILL, MOTION, STILL
        self.assertGreaterEqual(len(transitions), 3)
        motion_transitions = [ev for ev in transitions if ev.get("state") == "MOTION"]
        self.assertEqual(len(motion_transitions), 1)
        self.assertAlmostEqual(motion_transitions[0]["ts_epoch"], 1_750_000_013.0, places=3)

        # Samples are rate-limited to >= 5.0s after the preceding logged event
        self.assertGreaterEqual(len(samples), 2)
        self.assertLessEqual(len(samples), 6)
        for idx, ev in enumerate(events):
            if idx == 0:
                continue
            if ev.get("event") == "sample":
                delta = ev["ts_epoch"] - events[idx - 1]["ts_epoch"]
                self.assertGreaterEqual(delta, 5.0 - 1e-6)

        # 2. sample_log_interval_s=0.0 with log_samples=True logs every sample at full rate
        events_full = os.path.join(td, "events_full.jsonl")
        clock2 = {"mono": 200.0, "wall": 1_750_001_000.0}
        rssi_box["rssi"] = -55.0
        daemon_full = wml.WifiMotionLabDaemon(
            sampler=_StaticSampler(),
            detector=wml.MotionDetector(wml.DetectorConfig(warmup_samples=3)),
            state_path=os.path.join(td, "state_full.json"),
            events_writer=wml.RotatingJsonlWriter(events_full, max_total_bytes=65536),
            poll_hz=2.0,
            log_samples=True,
            sample_log_interval_s=0.0,
            monotonic_fn=lambda: clock2["mono"],
            wall_time_fn=lambda: clock2["wall"],
            sleep_fn=lambda _s: None,
        )
        for step_i in range(10):
            clock2["mono"] = 200.0 + step_i * 0.5
            clock2["wall"] = 1_750_001_000.0 + step_i * 0.5
            daemon_full.step()
        full_events = wml.read_motion_events(events_full, limit=50)
        self.assertEqual(len(full_events), 10)

        # 3. log_samples=False (--transitions-only) disables sample logging even with sample_log_interval_s=5.0
        events_trans = os.path.join(td, "events_trans.jsonl")
        clock3 = {"mono": 300.0, "wall": 1_750_002_000.0}
        daemon_trans = wml.WifiMotionLabDaemon(
            sampler=_StaticSampler(),
            detector=wml.MotionDetector(wml.DetectorConfig(warmup_samples=3)),
            state_path=os.path.join(td, "state_trans.json"),
            events_writer=wml.RotatingJsonlWriter(events_trans, max_total_bytes=65536),
            poll_hz=2.0,
            log_samples=False,
            sample_log_interval_s=5.0,
            monotonic_fn=lambda: clock3["mono"],
            wall_time_fn=lambda: clock3["wall"],
            sleep_fn=lambda _s: None,
        )
        for step_i in range(40):
            clock3["mono"] = 300.0 + step_i * 0.5
            clock3["wall"] = 1_750_002_000.0 + step_i * 0.5
            daemon_trans.step()
        trans_events = wml.read_motion_events(events_trans, limit=50)
        self.assertTrue(all(ev.get("event") == "state_transition" for ev in trans_events))

    def test_recent_observations_ring_buffer_bounded_rate_limited_and_zero_mock(self):
        from unittest import mock

        td = tempfile.mkdtemp(prefix="mlab_ring_")
        self.addCleanup(shutil.rmtree, td, True)
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")

        clock = {"mono": 100.0, "wall": 1_750_000_000.0}
        sample_box = {"mode": "associated", "fresh": True, "rssi": -52.0}

        class _ControlledSampler:
            def sample(self):
                if sample_box["mode"] == "disconnected":
                    return None, "WIFI_DISCONNECTED"
                if sample_box["mode"] == "unassociated":
                    return {
                        "source": "scan_results",
                        "sensing_mode": "unassociated_scan",
                        "scan_fresh": sample_box["fresh"],
                        "ambient_bssids": [
                            {"bssid": "aa:00:00:00:00:01", "freq": 5180, "rssi_dbm": sample_box["rssi"]},
                            {"bssid": "aa:00:00:00:00:02", "freq": 2437, "rssi_dbm": sample_box["rssi"] - 6.0},
                        ],
                    }, None
                return {
                    "source": "signal_poll",
                    "sensing_mode": "associated",
                    "bssid": "aa:00:00:00:00:01",
                    "frequency_mhz": 5180,
                    "rssi_dbm": sample_box["rssi"],
                }, None

            def close(self):
                pass

        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=65536, backup_count=1)
        daemon = wml.WifiMotionLabDaemon(
            sampler=_ControlledSampler(),  # type: ignore[arg-type]
            detector=wml.MotionDetector(wml.DetectorConfig(window_s=30.0, warmup_samples=3)),
            state_path=state_file,
            events_writer=writer,
            poll_hz=2.0,
            log_samples=False,
            state_heartbeat_s=3.0,
            monotonic_fn=lambda: clock["mono"],
            wall_time_fn=lambda: clock["wall"],
            sleep_fn=lambda _s: None,
        )

        real_atomic_write = wml.atomic_write_json
        write_times = []

        def spy_write(path, payload):
            write_times.append(clock["mono"])
            return real_atomic_write(path, payload)

        # 1. Associated mode at 2 Hz for 45s (91 steps):
        #    rate-limited to >= 1.0s, capped at 30 entries, pruned to 30.0s window,
        #    and steady-state writes stay <= 1 per 3.0s heartbeat.
        with mock.patch.object(wml, "atomic_write_json", side_effect=spy_write):
            for step_i in range(91):
                clock["mono"] = 100.0 + step_i * 0.5
                clock["wall"] = 1_750_000_000.0 + step_i * 0.5
                sample_box["rssi"] = -52.0 + (0.1 if step_i % 2 else -0.1)
                daemon.step()

        persisted = wml.read_motion_state(state_file)
        recent = persisted["recent_observations"]
        self.assertIsInstance(recent, list)
        self.assertLessEqual(len(recent), wml.DEFAULT_RECENT_OBSERVATIONS_MAX_LEN)
        self.assertEqual(len(recent), 30)
        ts_list = [item["ts_epoch"] for item in recent]
        self.assertEqual(len(ts_list), len(set(ts_list)), "Timestamps must be strictly distinct")
        self.assertLessEqual(ts_list[-1] - ts_list[0], 30.0 + 1e-6)
        for prev_ts, cur_ts in zip(ts_list, ts_list[1:]):
            self.assertGreaterEqual(cur_ts - prev_ts, 1.0 - 1e-6)
        for item in recent:
            self.assertEqual(set(item.keys()), {"ts_epoch", "state", "sensing_mode", "bssid_vectors"})
            self.assertEqual(len(item["bssid_vectors"]), 1)

        # Steady-state atomic writes after initial warmup transition (t=101.0):
        # 44s / 3.0s = 14 heartbeats + initial + transition = 16 writes total.
        steady_writes = [t for t in write_times if t > 101.0]
        for prev_t, cur_t in zip(steady_writes, steady_writes[1:]):
            self.assertGreaterEqual(cur_t - prev_t, 3.0 - 1e-6)

        # 2. Unassociated scan mode clears pre-switch observations, skips STANDBY warmup,
        #    and with scan_fresh=False must NOT append duplicate observations
        sample_box["mode"] = "unassociated"
        sample_box["fresh"] = True
        for offset in (0.0, 1.0):
            clock["mono"] = 200.0 + offset
            clock["wall"] = 1_750_000_100.0 + offset
            warmup_doc = daemon.step()
            self.assertEqual(warmup_doc["state"], "STANDBY")
            self.assertIs(warmup_doc["warmup_complete"], False)
            self.assertEqual(warmup_doc["recent_observations"], [])
        self.assertEqual(wml.read_motion_state(state_file)["recent_observations"], [])

        clock["mono"] = 202.0
        clock["wall"] = 1_750_000_102.0
        live_unassoc = daemon.step()
        self.assertEqual(live_unassoc["state"], "STILL")
        self.assertIs(live_unassoc["warmup_complete"], True)
        self.assertEqual(len(wml.read_motion_state(state_file)["recent_observations"]), 1)

        sample_box["fresh"] = False
        for offset in (3.0, 4.0, 5.0, 6.0):
            clock["mono"] = 200.0 + offset
            clock["wall"] = 1_750_000_100.0 + offset
            daemon.step()
        persisted_held = wml.read_motion_state(state_file)
        self.assertEqual(
            len(persisted_held["recent_observations"]),
            1,
            "Cached scan_fresh=False frames must not duplicate entries in recent_observations",
        )
        self.assertEqual(persisted_held["recent_observations"][0]["ts_epoch"], 1_750_000_102.0)

        # 3. Disconnect clears recent_observations immediately (ZERO-MOCK)
        sample_box["mode"] = "disconnected"
        clock["mono"] = 207.0
        clock["wall"] = 1_750_000_107.0
        doc_disc = daemon.step()
        self.assertEqual(doc_disc["link_status"], "STANDBY")
        self.assertEqual(doc_disc["recent_observations"], [])
        self.assertEqual(wml.read_motion_state(state_file)["recent_observations"], [])

    def test_recent_observations_flushes_on_roam_warmup_and_roam_guard_transitions(self):
        td = tempfile.mkdtemp(prefix="mlab_roam_ring_")
        self.addCleanup(shutil.rmtree, td, True)
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")

        clock = {"mono": 100.0, "wall": 1_750_000_000.0}
        sample_box = {
            "source": "signal_poll",
            "bssid": "aa:aa:aa:aa:aa:01",
            "freq": 5180,
            "rssi": -52.0,
            "roam_guard_active": True,
        }

        class _RoamControlledSampler:
            def sample(self):
                reading = {
                    "source": sample_box["source"],
                    "sensing_mode": "associated",
                    "rssi_dbm": sample_box["rssi"],
                    "roam_guard_active": sample_box["roam_guard_active"],
                }
                if sample_box["bssid"] is not None:
                    reading["bssid"] = sample_box["bssid"]
                    reading["frequency_mhz"] = sample_box["freq"]
                return reading, None

            def close(self):
                pass

        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=65536, backup_count=1)
        daemon = wml.WifiMotionLabDaemon(
            sampler=_RoamControlledSampler(),  # type: ignore[arg-type]
            detector=wml.MotionDetector(wml.DetectorConfig(window_s=30.0, warmup_samples=3)),
            state_path=state_file,
            events_writer=writer,
            poll_hz=1.0,
            log_samples=False,
            state_heartbeat_s=1.0,
            monotonic_fn=lambda: clock["mono"],
            wall_time_fn=lambda: clock["wall"],
            sleep_fn=lambda _s: None,
        )

        # 1. Startup WARMUP must not append STANDBY entries
        for step_i in range(2):
            clock["mono"] = 100.0 + step_i
            clock["wall"] = 1_750_000_000.0 + step_i
            doc = daemon.step()
            self.assertEqual(doc["state"], "STANDBY")
            self.assertEqual(doc["reason"], "WARMUP")
            self.assertEqual(doc["recent_observations"], [])

        # Complete AP1 warmup + live frames
        for step_i in range(2, 6):
            clock["mono"] = 100.0 + step_i
            clock["wall"] = 1_750_000_000.0 + step_i
            doc = daemon.step()
            self.assertEqual(doc["state"], "STILL")
        self.assertEqual(len(doc["recent_observations"]), 4)
        self.assertTrue(all(o["state"] != "STANDBY" for o in doc["recent_observations"]))
        self.assertEqual(
            {v["bssid"] for o in doc["recent_observations"] for v in o["bssid_vectors"]},
            {"aa:aa:aa:aa:aa:01"},
        )

        # 2. Roam to AP2: immediately flushes AP1 and skips AP_ROAM_WARMUP STANDBY frames
        sample_box["bssid"] = "bb:bb:bb:bb:bb:02"
        sample_box["freq"] = 5240
        sample_box["rssi"] = -64.0
        for step_i in range(6, 8):
            clock["mono"] = 100.0 + step_i
            clock["wall"] = 1_750_000_000.0 + step_i
            doc = daemon.step()
            self.assertEqual(doc["state"], "STANDBY")
            self.assertEqual(doc["reason"], "AP_ROAM_WARMUP")
            self.assertEqual(doc["recent_observations"], [])

        # Complete AP2 warmup + live frames
        for step_i in range(8, 11):
            clock["mono"] = 100.0 + step_i
            clock["wall"] = 1_750_000_000.0 + step_i
            doc = daemon.step()
            self.assertEqual(doc["state"], "STILL")
        self.assertEqual(len(doc["recent_observations"]), 3)
        self.assertTrue(all(o["state"] != "STANDBY" for o in doc["recent_observations"]))
        self.assertEqual(
            {v["bssid"] for o in doc["recent_observations"] for v in o["bssid_vectors"]},
            {"bb:bb:bb:bb:bb:02"},
        )

        # 3. Roam-guard transition (True -> False) clears recent_observations immediately
        sample_box["source"] = "proc_wireless"
        sample_box["bssid"] = None
        sample_box["roam_guard_active"] = False
        clock["mono"] = 111.0
        clock["wall"] = 1_750_000_011.0
        guard_drop_doc = daemon.step()
        self.assertEqual(guard_drop_doc["state"], "STANDBY")
        self.assertIs(guard_drop_doc["roam_guard_active"], False)
        self.assertEqual(guard_drop_doc["recent_observations"], [])

        # Roam-guard recovery (False -> True) stays empty through warmup then populates AP2
        sample_box["source"] = "signal_poll"
        sample_box["bssid"] = "bb:bb:bb:bb:bb:02"
        sample_box["roam_guard_active"] = True
        for step_i in range(12, 14):
            clock["mono"] = 100.0 + step_i
            clock["wall"] = 1_750_000_000.0 + step_i
            doc = daemon.step()
            self.assertEqual(doc["state"], "STANDBY")
            self.assertEqual(doc["recent_observations"], [])
        clock["mono"] = 114.0
        clock["wall"] = 1_750_000_014.0
        recovered_doc = daemon.step()
        self.assertEqual(recovered_doc["state"], "STILL")
        self.assertEqual(len(recovered_doc["recent_observations"]), 1)
        self.assertEqual(
            {v["bssid"] for o in recovered_doc["recent_observations"] for v in o["bssid_vectors"]},
            {"bb:bb:bb:bb:bb:02"},
        )

    def test_recent_observations_flushes_on_live_roam_with_warmup_samples_one(self):
        td = tempfile.mkdtemp(prefix="mlab_roam_w1_")
        self.addCleanup(shutil.rmtree, td, True)
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")

        clock = {"mono": 100.0, "wall": 1_750_000_000.0}
        sample_box = {"bssid": "aa:aa:aa:aa:aa:01", "freq": 5180, "rssi": -50.0}

        class _W1Sampler:
            def sample(self):
                return {
                    "source": "signal_poll",
                    "sensing_mode": "associated",
                    "bssid": sample_box["bssid"],
                    "frequency_mhz": sample_box["freq"],
                    "rssi_dbm": sample_box["rssi"],
                    "roam_guard_active": True,
                }, None

            def close(self):
                pass

        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=65536, backup_count=1)
        daemon = wml.WifiMotionLabDaemon(
            sampler=_W1Sampler(),  # type: ignore[arg-type]
            detector=wml.MotionDetector(wml.DetectorConfig(window_s=30.0, warmup_samples=1)),
            state_path=state_file,
            events_writer=writer,
            poll_hz=1.0,
            log_samples=False,
            state_heartbeat_s=1.0,
            monotonic_fn=lambda: clock["mono"],
            wall_time_fn=lambda: clock["wall"],
            sleep_fn=lambda _s: None,
        )

        for step_i in range(3):
            clock["mono"] = 100.0 + step_i
            clock["wall"] = 1_750_000_000.0 + step_i
            doc = daemon.step()
            self.assertEqual(doc["state"], "STILL")
        self.assertEqual(len(doc["recent_observations"]), 3)
        self.assertEqual(
            {v["bssid"] for o in doc["recent_observations"] for v in o["bssid_vectors"]},
            {"aa:aa:aa:aa:aa:01"},
        )

        # Roam directly to AP2 without emitting a STANDBY frame (warmup_samples=1)
        sample_box["bssid"] = "bb:bb:bb:bb:bb:02"
        sample_box["freq"] = 5240
        sample_box["rssi"] = -65.0
        clock["mono"] = 103.0
        clock["wall"] = 1_750_000_003.0
        roam_live_doc = daemon.step()
        self.assertEqual(roam_live_doc["state"], "STILL")
        self.assertEqual(roam_live_doc["roam_count"], 1)
        self.assertEqual(len(roam_live_doc["recent_observations"]), 1)
        self.assertEqual(
            {v["bssid"] for o in roam_live_doc["recent_observations"] for v in o["bssid_vectors"]},
            {"bb:bb:bb:bb:bb:02"},
        )

    def test_daemon_1hz_5s_window_with_wakeup_jitter_zero_spurious_warmup(self):
        td = tempfile.mkdtemp(prefix="mlab_jitter_1hz_")
        self.addCleanup(shutil.rmtree, td, True)
        proc_file = os.path.join(td, "wireless")
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000   55.  -55.  -94.  0 0 0 0 0 0\n")

        # Deterministic OS wake-up jitter between 0.5 ms and 5.0 ms
        jitter_pattern = [0.0005, 0.0018, 0.0042, 0.0050, 0.0009, 0.0031, 0.0024, 0.0047]
        clock = {"t": 100.0, "i": 0}

        def jittered_sleep(dt: float) -> None:
            jitter = jitter_pattern[clock["i"] % len(jitter_pattern)]
            clock["i"] += 1
            clock["t"] += dt + jitter

        client = wml.WpaSignalClient(sock_path=os.path.join(td, "no_sock"), timeout_s=0.1, client_dir=td)
        sampler = wml.RssiSampler(wpa_client=client, proc_wireless_path=proc_file, iface="wlan0")
        detector = wml.MotionDetector(wml.DetectorConfig(short_window_s=5.0, warmup_samples=6))
        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=65536, backup_count=1)
        daemon = wml.WifiMotionLabDaemon(
            sampler=sampler,
            detector=detector,
            state_path=state_file,
            events_writer=writer,
            poll_hz=1.0,
            log_samples=False,
            monotonic_fn=lambda: clock["t"],
            wall_time_fn=lambda: 1700000000.0 + (clock["t"] - 100.0),
            sleep_fn=jittered_sleep,
        )
        self.addCleanup(sampler.close)

        daemon.run(max_samples=30)

        transitions = wml.read_motion_events(events_file, limit=100, transitions_only=True)
        # Exactly 2 transitions: initial STANDBY(WARMUP) on first live tick, then STANDBY -> STILL on tick 6
        self.assertEqual(len(transitions), 2, msg=f"unexpected transitions: {transitions}")
        self.assertEqual(transitions[0]["state"], "STANDBY")
        self.assertEqual(transitions[0]["reason"], "WARMUP")
        self.assertEqual(transitions[1]["prev_state"], "STANDBY")
        self.assertEqual(transitions[1]["state"], "STILL")
        self.assertEqual(transitions[1]["reason"], "OK")

        # Zero post-warmup STANDBY (WARMUP) transitions
        post_warmup = transitions[2:]
        self.assertFalse(
            any(ev.get("state") == "STANDBY" and ev.get("reason") == "WARMUP" for ev in post_warmup)
        )

        persisted = wml.read_motion_state(state_file)
        self.assertEqual(persisted["state"], "STILL")
        self.assertTrue(persisted["warmup_complete"])
        self.assertIsNotNone(persisted["variance"])
        self.assertEqual(persisted["samples_total"], 30)

    def test_unassociated_scan_failure_clears_cache_blocks_replay_and_recovers(self):
        td = tempfile.mkdtemp(prefix="mlab_scan_err_")
        self.addCleanup(shutil.rmtree, td, True)
        missing_proc = os.path.join(td, "no_proc_wireless")
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")

        rows = [
            {"bssid": "aa:bb:cc:dd:ee:01", "freq_mhz": 5180, "rssi_dbm": -55.0},
            {"bssid": "aa:bb:cc:dd:ee:02", "freq_mhz": 2437, "rssi_dbm": -62.0},
        ]

        class StubWpaClient:
            def __init__(self):
                self.signal_poll = (None, "WIFI_DISCONNECTED")
                self.scan_resp = (True, None)
                self.results_resp = (rows, None)
                self.trigger_calls = 0

            def query_signal_poll(self):
                return self.signal_poll

            def trigger_scan(self):
                self.trigger_calls += 1
                return self.scan_resp

            def query_scan_results(self):
                return self.results_resp

            def query_status(self):
                return {"wpa_state": "DISCONNECTED"}, None

            def close(self):
                pass

        client = StubWpaClient()
        clock = {"t": 0.0}
        sampler = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=missing_proc,
            iface="wlan0",
            unassociated_scan_mode=True,
            scan_interval_s=5.0,
            monotonic_fn=lambda: clock["t"],
        )
        detector = wml.MotionDetector(
            wml.DetectorConfig(ambient_warmup_samples=2, ambient_short_window_s=20.0)
        )
        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=16384, backup_count=1)
        daemon = wml.WifiMotionLabDaemon(
            sampler=sampler,
            detector=detector,
            state_path=state_file,
            events_writer=writer,
            poll_hz=2.0,
            log_samples=False,
            monotonic_fn=lambda: clock["t"],
        )

        # t=0.0: Initial healthy scan establishes LIVE ambient warmup
        doc0 = daemon.step()
        self.assertEqual(doc0["link_status"], "LIVE")
        self.assertEqual(doc0["sensing_mode"], "unassociated_scan")
        self.assertEqual(client.trigger_calls, 1)

        # t=5.0: trigger_scan fails with WPA_CTRL_UNRESPONSIVE -> clears cache, does not advance _last_scan_mono
        clock["t"] = 5.0
        client.scan_resp = (False, "WPA_CTRL_UNRESPONSIVE")
        doc_err = daemon.step()
        self.assertEqual(doc_err["state"], "STANDBY")
        self.assertEqual(doc_err["link_status"], "STANDBY")
        self.assertEqual(doc_err["reason"], "WPA_CTRL_UNRESPONSIVE")
        self.assertIsNone(doc_err["rssi_dbm"])
        self.assertIsNone(sampler._last_ambient_rows)
        self.assertEqual(sampler._last_scan_mono, 0.0)
        transitions_after_err = len(wml.read_motion_events(events_file, limit=50, transitions_only=True))

        # t=5.5: Still unresponsive -> stays STANDBY, no flap to LIVE, no spurious state_transition
        clock["t"] = 5.5
        doc_sub = daemon.step()
        self.assertEqual(doc_sub["state"], "STANDBY")
        self.assertEqual(doc_sub["link_status"], "STANDBY")
        self.assertEqual(doc_sub["reason"], "WPA_CTRL_UNRESPONSIVE")
        self.assertIsNone(doc_sub["rssi_dbm"])
        self.assertEqual(
            len(wml.read_motion_events(events_file, limit=50, transitions_only=True)),
            transitions_after_err,
        )

        # t=6.0: wpa_supplicant recovers immediately -> _last_scan_mono was unadvanced so immediate scan runs
        clock["t"] = 6.0
        client.scan_resp = (True, None)
        doc_rec = daemon.step()
        self.assertEqual(doc_rec["link_status"], "LIVE")
        self.assertEqual(sampler._last_scan_mono, 6.0)

        # t=11.0: trigger_scan succeeds, query_scan_results fails -> keeps _last_scan_mono, clears cache
        clock["t"] = 11.0
        client.results_resp = (None, "WPA_CTRL_UNRESPONSIVE")
        calls_before = client.trigger_calls
        doc_res_err = daemon.step()
        self.assertEqual(client.trigger_calls, calls_before + 1)
        self.assertEqual(doc_res_err["state"], "STANDBY")
        self.assertEqual(doc_res_err["link_status"], "STANDBY")
        self.assertEqual(doc_res_err["reason"], "WPA_CTRL_UNRESPONSIVE")
        self.assertIsNone(sampler._last_ambient_rows)
        self.assertEqual(sampler._last_scan_mono, 11.0)
        transitions_after_res_err = len(wml.read_motion_events(events_file, limit=50, transitions_only=True))

        # t=11.5, 12.0: sub-interval ticks return SCAN_INTERVAL_WAIT without issuing early active SCANs
        client.results_resp = (rows, None)
        for t_wait in (11.5, 12.0):
            clock["t"] = t_wait
            doc_wait = daemon.step()
            self.assertEqual(doc_wait["state"], "STANDBY")
            self.assertEqual(doc_wait["link_status"], "STANDBY")
            self.assertEqual(doc_wait["reason"], "SCAN_INTERVAL_WAIT")
            self.assertIsNone(doc_wait["rssi_dbm"])
        self.assertEqual(client.trigger_calls, calls_before + 1)
        self.assertEqual(
            len(wml.read_motion_events(events_file, limit=50, transitions_only=True)),
            transitions_after_res_err,
        )

        # t=16.0: scan_interval_s elapsed -> fresh scan runs and recovers
        clock["t"] = 16.0
        doc_rec2 = daemon.step()
        self.assertEqual(client.trigger_calls, calls_before + 2)
        self.assertEqual(doc_rec2["link_status"], "LIVE")
        self.assertEqual(sampler._last_scan_mono, 16.0)

    def test_unassociated_to_associated_to_unassociated_invalidates_scan_cache(self):
        td = tempfile.mkdtemp(prefix="mlab_mode_switch_")
        self.addCleanup(shutil.rmtree, td, True)
        proc_file = os.path.join(td, "wireless")
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000    0.    0.  -256  0 0 0 0 0 0\n")

        rows = [
            {"bssid": "aa:bb:cc:dd:ee:01", "freq_mhz": 5180, "rssi_dbm": -55.0},
            {"bssid": "aa:bb:cc:dd:ee:02", "freq_mhz": 2437, "rssi_dbm": -62.0},
        ]

        class StubWpaClient:
            def __init__(self):
                self.signal_poll = (None, "WIFI_DISCONNECTED")
                self.status_resp = ({"wpa_state": "DISCONNECTED"}, None)
                self.trigger_calls = 0

            def query_signal_poll(self):
                return self.signal_poll

            def trigger_scan(self):
                self.trigger_calls += 1
                return True, None

            def query_scan_results(self):
                return rows, None

            def query_status(self):
                return self.status_resp

            def close(self):
                pass

        client = StubWpaClient()
        clock = {"t": 100.0}
        sampler = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=proc_file,
            iface="wlan0",
            unassociated_scan_mode=True,
            scan_interval_s=5.0,
            monotonic_fn=lambda: clock["t"],
        )
        detector = wml.MotionDetector(
            wml.DetectorConfig(warmup_samples=2, ambient_warmup_samples=2, ambient_short_window_s=20.0)
        )

        # 1. t=100.0: unassociated fresh scan populates cache
        reading, err = sampler.sample()
        self.assertIsNone(err)
        self.assertTrue(reading["scan_fresh"])
        self.assertIsNotNone(sampler._last_ambient_rows)
        self.assertEqual(sampler._last_scan_mono, 100.0)
        detector.update(clock["t"], reading, error_reason=err)

        # 2. t=101.0: associated reading via SIGNAL_POLL clears _last_ambient_rows but keeps _last_scan_mono
        clock["t"] = 101.0
        client.signal_poll = (
            {
                "source": "wpa_ctrl",
                "rssi_dbm": -50.0,
                "bssid": "11:22:33:44:55:66",
                "wpa_state": "COMPLETED",
            },
            None,
        )
        reading, err = sampler.sample()
        self.assertIsNone(err)
        self.assertEqual(reading["sensing_mode"], "associated")
        self.assertIsNone(sampler._last_ambient_rows)
        self.assertEqual(sampler._last_scan_mono, 100.0)
        detector.update(clock["t"], reading, error_reason=err)

        # 3. t=102.0: back to unassociated within scan_interval_s -> SCAN_INTERVAL_WAIT, no stale replay, no early SCAN
        clock["t"] = 102.0
        client.signal_poll = (None, "WIFI_DISCONNECTED")
        reading, err = sampler.sample()
        self.assertIsNone(reading)
        self.assertEqual(err, "SCAN_INTERVAL_WAIT")
        self.assertEqual(client.trigger_calls, 1)
        res = detector.update(clock["t"], reading, error_reason=err)
        self.assertEqual(res["state"], "STANDBY")
        self.assertEqual(res["link_status"], "STANDBY")
        self.assertEqual(res["reason"], "SCAN_INTERVAL_WAIT")
        self.assertIsNone(res["rssi_dbm"])

        # 4. t=105.0: scan_interval_s elapsed -> fresh scan runs cleanly
        clock["t"] = 105.0
        reading, err = sampler.sample()
        self.assertIsNone(err)
        self.assertTrue(reading["scan_fresh"])
        self.assertEqual(client.trigger_calls, 2)
        self.assertEqual(sampler._last_scan_mono, 105.0)

        # 5. t=106.0: associated reading via /proc/net/wireless fallback also clears _last_ambient_rows
        clock["t"] = 106.0
        client.signal_poll = (None, "WPA_SIGNAL_POLL_FAIL")
        client.status_resp = ({"wpa_state": "COMPLETED"}, None)
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000   55.  -55.  -94.  0 0 0 0 0 0\n")
        reading, err = sampler.sample()
        self.assertIsNone(err)
        self.assertEqual(reading["sensing_mode"], "associated")
        self.assertIsNone(sampler._last_ambient_rows)
        self.assertEqual(sampler._last_scan_mono, 105.0)

        # 6. t=107.0: error path in sample() clears _last_ambient_rows
        sampler._last_ambient_rows = list(rows)
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000    0.    0.  -256  0 0 0 0 0 0\n")
        clock["t"] = 107.0
        client.signal_poll = (None, "WPA_CTRL_UNRESPONSIVE")
        reading, err = sampler.sample()
        self.assertIsNone(reading)
        self.assertEqual(err, "WPA_CTRL_UNRESPONSIVE")
        self.assertIsNone(sampler._last_ambient_rows)

    def test_rejects_non_completed_wpa_state_with_residual_signal_poll_rssi(self):
        td = tempfile.mkdtemp(prefix="mlab_noncomp_")
        self.addCleanup(shutil.rmtree, td, True)
        sock_path = os.path.join(td, "wlan0")
        proc_file = os.path.join(td, "wireless")
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")

        # Stale /proc/net/wireless live RSSI must NOT mask a non-COMPLETED wpa_state disconnect
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(
                "Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE\n"
                " face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22\n"
                " wlan0: 0000   55.  -54.  -94.       0      0      0      0      0        0\n"
            )

        scan_reply = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:dd:ee:01\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tAP1\n"
            "aa:bb:cc:dd:ee:02\t2437\t-62\t[WPA2-PSK-CCMP][ESS]\tAP2\n"
        )
        mode = {"wpa_state": "DISCONNECTED"}

        def handle_cmd(cmd: str):
            if cmd == "SIGNAL_POLL":
                return "RSSI=-62\nLINKSPEED=0\nNOISE=-92\nFREQUENCY=2412\n"
            if cmd == "STATUS":
                return f"wpa_state={mode['wpa_state']}\n"
            if cmd == "SCAN":
                return "OK\n"
            if cmd == "SCAN_RESULTS":
                return scan_reply
            return "FAIL\n"

        server = FakeWpaServer(sock_path, handle_cmd)
        server.start()
        self.addCleanup(server.close)

        clock = {"t": 300.0}
        client = wml.WpaSignalClient(sock_path=sock_path, timeout_s=0.2, client_dir=td)
        self.addCleanup(client.close)

        # 1. Default mode (unassociated_scan_mode=False): DISCONNECTED, SCANNING, INACTIVE -> STANDBY
        sampler_default = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=proc_file,
            iface="wlan0",
            unassociated_scan_mode=False,
            monotonic_fn=lambda: clock["t"],
        )
        detector = wml.MotionDetector(wml.DetectorConfig(warmup_samples=3))
        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=8192, backup_count=1)
        daemon = wml.WifiMotionLabDaemon(
            sampler=sampler_default,
            detector=detector,
            state_path=state_file,
            events_writer=writer,
            poll_hz=2.0,
            monotonic_fn=lambda: clock["t"],
        )

        for state_name in ("DISCONNECTED", "SCANNING", "INACTIVE"):
            mode["wpa_state"] = state_name
            reading, err = client.query_signal_poll()
            self.assertIsNone(reading, msg=f"Expected rejection for {state_name}")
            self.assertEqual(err, "WIFI_DISCONNECTED")

            sampler_default._last_ambient_rows = [
                {"bssid": "aa:bb:cc:dd:ee:01", "freq_mhz": 5180, "rssi_dbm": -55.0}
            ]
            s_reading, s_err = sampler_default.sample()
            self.assertIsNone(s_reading, msg=f"Stale proc_wireless leaked for {state_name}")
            self.assertEqual(s_err, "WIFI_DISCONNECTED")
            self.assertIsNone(sampler_default._last_ambient_rows)

            doc = daemon.step()
            self.assertEqual(doc["state"], "STANDBY")
            self.assertEqual(doc["link_status"], "STANDBY")
            self.assertEqual(doc["reason"], "WIFI_DISCONNECTED")
            self.assertIsNone(doc["rssi_dbm"])
            clock["t"] += 0.5

        self.assertEqual(server.received_cmds.count("SCAN"), 0)

        # 2. unassociated_scan_mode=True: routes to bounded unassociated scan and preserves throttling
        sampler_scan = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=proc_file,
            iface="wlan0",
            unassociated_scan_mode=True,
            scan_interval_s=5.0,
            monotonic_fn=lambda: clock["t"],
        )

        for idx, state_name in enumerate(("DISCONNECTED", "SCANNING", "INACTIVE")):
            mode["wpa_state"] = state_name
            reading, err = sampler_scan.sample()
            self.assertIsNone(err)
            self.assertIsNotNone(reading)
            self.assertEqual(reading["sensing_mode"], "unassociated_scan")
            self.assertEqual(reading["source"], "scan_results")
            self.assertTrue(reading["scan_fresh"])
            self.assertEqual(len(reading["ambient_bssids"]), 2)
            self.assertEqual(server.received_cmds.count("SCAN"), idx + 1)

            # Rapid poll within scan_interval_s must NOT trigger an extra SCAN
            clock["t"] += 1.0
            cached_reading, cached_err = sampler_scan.sample()
            self.assertIsNone(cached_err)
            self.assertIsNotNone(cached_reading)
            self.assertEqual(cached_reading["sensing_mode"], "unassociated_scan")
            self.assertFalse(cached_reading["scan_fresh"])
            self.assertEqual(server.received_cmds.count("SCAN"), idx + 1)

            clock["t"] += 4.0

    def test_missing_status_preserves_degraded_associated_and_custom_stub_normalizes_wpa_state(self):
        td = tempfile.mkdtemp(prefix="mlab_status_edge_")
        self.addCleanup(shutil.rmtree, td, True)
        sock_path = os.path.join(td, "wlan0")
        proc_file = os.path.join(td, "wireless")

        # Stale /proc/net/wireless live RSSI
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000   55.  -54.  -94.  0 0 0 0 0 0\n")

        status_reply = {"raw": "FAIL\n"}

        def handle_cmd(cmd: str):
            if cmd == "SIGNAL_POLL":
                return "RSSI=-58\nLINKSPEED=65\nNOISE=-92\nFREQUENCY=5180\n"
            if cmd == "STATUS":
                return status_reply["raw"]
            return "FAIL\n"

        server = FakeWpaServer(sock_path, handle_cmd)
        server.start()
        self.addCleanup(server.close)

        client = wml.WpaSignalClient(sock_path=sock_path, timeout_s=0.15, client_dir=td)
        self.addCleanup(client.close)
        sampler = wml.RssiSampler(wpa_client=client, proc_wireless_path=proc_file, iface="wlan0")

        # 1. STATUS returns FAIL or omits wpa_state -> fail closed without /proc/net/wireless fallthrough
        for raw_status in ("FAIL\n", "ssid=GhostNet\n"):
            status_reply["raw"] = raw_status
            reading, err = sampler.sample()
            self.assertIsNone(reading)
            self.assertEqual(err, "WPA_STATUS_UNVERIFIED")

        # STATUS timeout -> fail closed with WPA_CTRL_UNRESPONSIVE without /proc/net/wireless fallthrough
        status_reply["raw"] = None
        reading, err = sampler.sample()
        self.assertIsNone(reading)
        self.assertEqual(err, "WPA_CTRL_UNRESPONSIVE")

        # STATUS verifies wpa_state=COMPLETED without bssid -> keep degraded associated path
        status_reply["raw"] = "wpa_state=COMPLETED\nssid=GhostNet\n"
        reading, err = sampler.sample()
        self.assertIsNone(err)
        self.assertIsNotNone(reading)
        self.assertEqual(reading["sensing_mode"], "associated")
        self.assertEqual(reading["rssi_dbm"], -58.0)
        self.assertFalse(reading["roam_guard_active"])
        self.assertEqual(reading["degraded_reason"], "WPA_STATUS_BSSID_MISSING")

        # 2. Custom wpa_client stub returning mixed-case wpa_state directly from query_signal_poll()
        rows = [
            {"bssid": "aa:bb:cc:dd:ee:01", "freq_mhz": 5180, "rssi_dbm": -55.0},
            {"bssid": "aa:bb:cc:dd:ee:02", "freq_mhz": 2437, "rssi_dbm": -62.0},
        ]

        class MixedCaseStubClient:
            def __init__(self):
                self.poll_reading = None
                self.trigger_calls = 0

            def query_signal_poll(self):
                return dict(self.poll_reading), None

            def trigger_scan(self):
                self.trigger_calls += 1
                return True, None

            def query_scan_results(self):
                return rows, None

            def query_status(self):
                return {}, None

            def close(self):
                pass

        stub = MixedCaseStubClient()
        clock = {"t": 400.0}
        stub_sampler_default = wml.RssiSampler(
            wpa_client=stub,
            proc_wireless_path=proc_file,
            iface="wlan0",
            unassociated_scan_mode=False,
            monotonic_fn=lambda: clock["t"],
        )
        stub_sampler_scan = wml.RssiSampler(
            wpa_client=stub,
            proc_wireless_path=proc_file,
            iface="wlan0",
            unassociated_scan_mode=True,
            scan_interval_s=5.0,
            monotonic_fn=lambda: clock["t"],
        )

        # Mixed-case non-COMPLETED states rejected despite valid RSSI and stale proc_wireless
        for bad_state in ("disconnected", "Scanning", " inactive "):
            stub.poll_reading = {"source": "signal_poll", "rssi_dbm": -62.0, "wpa_state": bad_state}
            reading, err = stub_sampler_default.sample()
            self.assertIsNone(reading)
            self.assertEqual(err, "WIFI_DISCONNECTED")

            scan_reading, scan_err = stub_sampler_scan.sample()
            self.assertIsNone(scan_err)
            self.assertIsNotNone(scan_reading)
            self.assertEqual(scan_reading["sensing_mode"], "unassociated_scan")
            clock["t"] += 5.0

        self.assertEqual(stub.trigger_calls, 3)

        # Mixed-case COMPLETED accepted and normalized to uppercase
        stub.poll_reading = {
            "source": "signal_poll",
            "rssi_dbm": -56.0,
            "bssid": "aa:bb:cc:dd:ee:01",
            "wpa_state": " completed ",
        }
        ok_reading, ok_err = stub_sampler_default.sample()
        self.assertIsNone(ok_err)
        self.assertIsNotNone(ok_reading)
        self.assertEqual(ok_reading["sensing_mode"], "associated")
        self.assertEqual(ok_reading["wpa_state"], "COMPLETED")
        self.assertTrue(ok_reading["roam_guard_active"])
        self.assertIsNone(ok_reading["degraded_reason"])

    def test_signal_poll_fail_and_rssi_missing_verify_status_before_proc_fallback(self):
        td = tempfile.mkdtemp(prefix="mlab_spfail_proc_")
        self.addCleanup(shutil.rmtree, td, True)
        sock_path = os.path.join(td, "wlan0")
        proc_file = os.path.join(td, "wireless")
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")

        # Stale /proc/net/wireless live RSSI must NOT leak when STATUS reports non-COMPLETED
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(
                "Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE\n"
                " face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22\n"
                " wlan0: 0000   55.  -54.  -94.       0      0      0      0      0        0\n"
            )

        scan_reply = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:dd:ee:01\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tAP1\n"
            "aa:bb:cc:dd:ee:02\t2437\t-62\t[WPA2-PSK-CCMP][ESS]\tAP2\n"
        )
        mode = {
            "signal_poll": "FAIL\n",
            "wpa_state": "DISCONNECTED",
        }

        def handle_cmd(cmd: str):
            if cmd == "SIGNAL_POLL":
                return mode["signal_poll"]
            if cmd == "STATUS":
                return f"wpa_state={mode['wpa_state']}\n"
            if cmd == "SCAN":
                return "OK\n"
            if cmd == "SCAN_RESULTS":
                return scan_reply
            return "FAIL\n"

        server = FakeWpaServer(sock_path, handle_cmd)
        server.start()
        self.addCleanup(server.close)

        clock = {"t": 500.0}
        client = wml.WpaSignalClient(sock_path=sock_path, timeout_s=0.2, client_dir=td)
        self.addCleanup(client.close)

        sampler_default = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=proc_file,
            iface="wlan0",
            unassociated_scan_mode=False,
            monotonic_fn=lambda: clock["t"],
        )
        detector = wml.MotionDetector(wml.DetectorConfig(warmup_samples=3))
        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=8192, backup_count=1)
        daemon = wml.WifiMotionLabDaemon(
            sampler=sampler_default,
            detector=detector,
            state_path=state_file,
            events_writer=writer,
            poll_hz=2.0,
            monotonic_fn=lambda: clock["t"],
        )

        # 1. Default mode: both WPA_SIGNAL_POLL_FAIL and WPA_RSSI_MISSING across DISCONNECTED, SCANNING, INACTIVE
        for poll_raw in ("FAIL\n", "LINKSPEED=0\nFREQUENCY=2412\n"):
            mode["signal_poll"] = poll_raw
            for state_name in ("DISCONNECTED", "SCANNING", "INACTIVE"):
                mode["wpa_state"] = state_name

                status_before = server.received_cmds.count("STATUS")
                reading, err = client.query_signal_poll()
                self.assertIsNone(reading, msg=f"Expected rejection for {poll_raw!r}/{state_name}")
                self.assertEqual(err, "WIFI_DISCONNECTED")
                self.assertEqual(server.received_cmds.count("STATUS"), status_before + 1)

                status_before = server.received_cmds.count("STATUS")
                sampler_default._last_ambient_rows = [
                    {"bssid": "aa:bb:cc:dd:ee:01", "freq_mhz": 5180, "rssi_dbm": -55.0}
                ]
                s_reading, s_err = sampler_default.sample()
                self.assertIsNone(s_reading, msg=f"Stale proc_wireless leaked for {poll_raw!r}/{state_name}")
                self.assertEqual(s_err, "WIFI_DISCONNECTED")
                self.assertIsNone(sampler_default._last_ambient_rows)
                self.assertEqual(server.received_cmds.count("STATUS"), status_before + 1)

                doc = daemon.step()
                self.assertEqual(doc["state"], "STANDBY")
                self.assertEqual(doc["link_status"], "STANDBY")
                self.assertEqual(doc["reason"], "WIFI_DISCONNECTED")
                self.assertIsNone(doc["rssi_dbm"])
                clock["t"] += 0.5

        self.assertEqual(server.received_cmds.count("SCAN"), 0)

        # 2. Scan mode: routes to bounded unassociated_scan despite stale /proc/net/wireless RSSI
        sampler_scan = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=proc_file,
            iface="wlan0",
            unassociated_scan_mode=True,
            scan_interval_s=5.0,
            monotonic_fn=lambda: clock["t"],
        )
        expected_scans = 0
        for poll_raw in ("FAIL\n", "LINKSPEED=0\nFREQUENCY=2412\n"):
            mode["signal_poll"] = poll_raw
            for state_name in ("DISCONNECTED", "SCANNING", "INACTIVE"):
                mode["wpa_state"] = state_name
                status_before = server.received_cmds.count("STATUS")
                reading, err = sampler_scan.sample()
                expected_scans += 1
                self.assertIsNone(err)
                self.assertIsNotNone(reading)
                self.assertEqual(reading["sensing_mode"], "unassociated_scan")
                self.assertEqual(reading["source"], "scan_results")
                self.assertTrue(reading["scan_fresh"])
                self.assertEqual(len(reading["ambient_bssids"]), 2)
                self.assertEqual(server.received_cmds.count("STATUS"), status_before + 1)
                self.assertEqual(server.received_cmds.count("SCAN"), expected_scans)

                # Rapid poll within scan_interval_s preserves throttling
                clock["t"] += 1.0
                cached_reading, cached_err = sampler_scan.sample()
                self.assertIsNone(cached_err)
                self.assertIsNotNone(cached_reading)
                self.assertEqual(cached_reading["sensing_mode"], "unassociated_scan")
                self.assertFalse(cached_reading["scan_fresh"])
                self.assertEqual(server.received_cmds.count("SCAN"), expected_scans)

                clock["t"] += 4.0

    def test_signal_poll_fail_status_edge_cases_and_custom_stub_guard(self):
        td = tempfile.mkdtemp(prefix="mlab_spfail_edge_")
        self.addCleanup(shutil.rmtree, td, True)
        sock_path = os.path.join(td, "wlan0")
        proc_file = os.path.join(td, "wireless")
        missing_proc = os.path.join(td, "no_such_proc_wireless")

        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000   55.  -54.  -94.  0 0 0 0 0 0\n")

        scan_reply = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:dd:ee:01\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tAP1\n"
            "aa:bb:cc:dd:ee:02\t2437\t-62\t[WPA2-PSK-CCMP][ESS]\tAP2\n"
        )
        mode = {
            "signal_poll": "FAIL\n",
            "status": "FAIL\n",
        }

        def handle_cmd(cmd: str):
            if cmd == "SIGNAL_POLL":
                return mode["signal_poll"]
            if cmd == "STATUS":
                return mode["status"]
            if cmd == "SCAN":
                return "OK\n"
            if cmd == "SCAN_RESULTS":
                return scan_reply
            return "FAIL\n"

        server = FakeWpaServer(sock_path, handle_cmd)
        server.start()
        self.addCleanup(server.close)

        clock = {"t": 600.0}
        client = wml.WpaSignalClient(sock_path=sock_path, timeout_s=0.15, client_dir=td)
        self.addCleanup(client.close)

        sampler_proc = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=proc_file,
            iface="wlan0",
            unassociated_scan_mode=True,
            scan_interval_s=5.0,
            monotonic_fn=lambda: clock["t"],
        )
        sampler_noproc = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=missing_proc,
            iface="wlan0",
            unassociated_scan_mode=True,
            scan_interval_s=5.0,
            monotonic_fn=lambda: clock["t"],
        )

        # 1. STATUS COMPLETED with readable /proc/net/wireless -> degraded proc fallback, 1 STATUS call
        for poll_raw, expected_reason in (
            ("FAIL\n", "WPA_SIGNAL_POLL_FAIL"),
            ("LINKSPEED=0\n", "WPA_RSSI_MISSING"),
        ):
            mode["signal_poll"] = poll_raw
            mode["status"] = "bssid=aa:bb:cc:dd:ee:01\nwpa_state=COMPLETED\n"
            status_before = server.received_cmds.count("STATUS")
            reading, err = sampler_proc.sample()
            self.assertIsNone(err)
            self.assertIsNotNone(reading)
            self.assertEqual(reading["source"], "proc_wireless")
            self.assertEqual(reading["sensing_mode"], "associated")
            self.assertEqual(reading["rssi_dbm"], -54.0)
            self.assertFalse(reading["roam_guard_active"])
            self.assertEqual(reading["degraded_reason"], expected_reason)
            self.assertEqual(server.received_cmds.count("STATUS"), status_before + 1)

            # STATUS FAIL or missing wpa_state fails closed without /proc/net/wireless fallthrough
            for raw_status in ("FAIL\n", "ssid=GhostNet\n"):
                mode["status"] = raw_status
                status_before = server.received_cmds.count("STATUS")
                reading, err = sampler_proc.sample()
                self.assertIsNone(reading)
                self.assertEqual(err, "WPA_STATUS_UNVERIFIED")
                self.assertEqual(server.received_cmds.count("STATUS"), status_before + 1)

        # 2. STATUS FAIL or missing wpa_state with unavailable /proc/net/wireless -> fail closed, no SCAN, 1 STATUS call
        mode["signal_poll"] = "FAIL\n"
        for raw_status in ("FAIL\n", "ssid=GhostNet\n"):
            mode["status"] = raw_status
            status_before = server.received_cmds.count("STATUS")
            scans_before = server.received_cmds.count("SCAN")
            reading, err = sampler_noproc.sample()
            self.assertIsNone(reading)
            self.assertEqual(err, "WPA_STATUS_UNVERIFIED")
            self.assertEqual(server.received_cmds.count("STATUS"), status_before + 1)
            self.assertEqual(server.received_cmds.count("SCAN"), scans_before)
            clock["t"] += 5.0

        # 3. STATUS COMPLETED with unavailable /proc/net/wireless -> no SCAN, combined error, 1 STATUS call
        mode["status"] = "wpa_state=COMPLETED\n"
        status_before = server.received_cmds.count("STATUS")
        scans_before = server.received_cmds.count("SCAN")
        reading, err = sampler_noproc.sample()
        self.assertIsNone(reading)
        self.assertEqual(err, "WPA_SIGNAL_POLL_FAIL_AND_PROC_WIRELESS_UNAVAILABLE")
        self.assertEqual(server.received_cmds.count("STATUS"), status_before + 1)
        self.assertEqual(server.received_cmds.count("SCAN"), scans_before)

        # 4. Custom wpa_client stub returning WPA_SIGNAL_POLL_FAIL / WPA_RSSI_MISSING
        rows = [
            {"bssid": "aa:bb:cc:dd:ee:01", "freq_mhz": 5180, "rssi_dbm": -55.0},
            {"bssid": "aa:bb:cc:dd:ee:02", "freq_mhz": 2437, "rssi_dbm": -62.0},
        ]

        class StubClient:
            def __init__(self):
                self.signal_poll = (None, "WPA_SIGNAL_POLL_FAIL")
                self.status_resp = ({"wpa_state": "DISCONNECTED"}, None)
                self.status_calls = 0
                self.trigger_calls = 0

            def query_signal_poll(self):
                return self.signal_poll

            def query_status(self):
                self.status_calls += 1
                return self.status_resp

            def trigger_scan(self):
                self.trigger_calls += 1
                return True, None

            def query_scan_results(self):
                return rows, None

            def close(self):
                pass

        stub = StubClient()
        stub_default = wml.RssiSampler(
            wpa_client=stub,
            proc_wireless_path=proc_file,
            iface="wlan0",
            unassociated_scan_mode=False,
            monotonic_fn=lambda: clock["t"],
        )
        stub_scan = wml.RssiSampler(
            wpa_client=stub,
            proc_wireless_path=proc_file,
            iface="wlan0",
            unassociated_scan_mode=True,
            scan_interval_s=5.0,
            monotonic_fn=lambda: clock["t"],
        )
        stub_noproc = wml.RssiSampler(
            wpa_client=stub,
            proc_wireless_path=missing_proc,
            iface="wlan0",
            unassociated_scan_mode=True,
            scan_interval_s=5.0,
            monotonic_fn=lambda: clock["t"],
        )

        # Mixed-case non-COMPLETED wpa_state short-circuits before stale /proc/net/wireless
        for poll_err in ("WPA_SIGNAL_POLL_FAIL", "WPA_RSSI_MISSING"):
            stub.signal_poll = (None, poll_err)
            for bad_state in ("disconnected", "Scanning", " inactive "):
                stub.status_resp = ({"wpa_state": bad_state}, None)
                calls_before = stub.status_calls
                r_def, e_def = stub_default.sample()
                self.assertIsNone(r_def)
                self.assertEqual(e_def, "WIFI_DISCONNECTED")
                self.assertEqual(stub.status_calls, calls_before + 1)

                calls_before = stub.status_calls
                r_scan, e_scan = stub_scan.sample()
                self.assertIsNone(e_scan)
                self.assertIsNotNone(r_scan)
                self.assertEqual(r_scan["sensing_mode"], "unassociated_scan")
                self.assertEqual(stub.status_calls, calls_before + 1)
                clock["t"] += 5.0

        # COMPLETED preserves /proc/net/wireless fallback; absent wpa_state fails closed
        stub.signal_poll = (None, "WPA_SIGNAL_POLL_FAIL")
        stub.status_resp = ({"wpa_state": " completed "}, None)
        calls_before = stub.status_calls
        r_ok, e_ok = stub_default.sample()
        self.assertIsNone(e_ok)
        self.assertIsNotNone(r_ok)
        self.assertEqual(r_ok["source"], "proc_wireless")
        self.assertEqual(r_ok["sensing_mode"], "associated")
        self.assertEqual(stub.status_calls, calls_before + 1)

        stub.status_resp = ({}, None)
        calls_before = stub.status_calls
        r_unv, e_unv = stub_default.sample()
        self.assertIsNone(r_unv)
        self.assertEqual(e_unv, "WPA_STATUS_UNVERIFIED")
        self.assertEqual(stub.status_calls, calls_before + 1)

        # Transport error from stub query_status propagates without triggering SCAN
        for transport_err in ("WPA_CTRL_UNRESPONSIVE", "WPA_SOCKET_MOUNT_MISSING", "WPA_CTRL_TRUNCATED"):
            stub.status_resp = (None, transport_err)
            scans_before = stub.trigger_calls
            r_err, e_err = stub_noproc.sample()
            self.assertIsNone(r_err)
            self.assertEqual(e_err, transport_err)
            self.assertEqual(stub.trigger_calls, scans_before)

    def test_msg_trunc_detection_on_oversized_status_and_scan_results(self):
        td = tempfile.mkdtemp(prefix="mlab_trunc_")
        self.addCleanup(shutil.rmtree, td, True)
        sock_path = os.path.join(td, "wlan0")
        proc_file = os.path.join(td, "wireless")
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")

        # Stale /proc/net/wireless live RSSI must NOT mask truncation
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000   55.  -54.  -94.  0 0 0 0 0 0\n")

        oversized_status = (
            "bssid=aa:bb:cc:dd:ee:01\n"
            + ("x_pad=" + ("A" * 100) + "\n") * 45
            + "wpa_state=DISCONNECTED\n"
        )
        self.assertGreater(len(oversized_status.encode("utf-8")), 4096)

        row_template = "aa:bb:cc:dd:{:02x}:{:02x}\t5180\t-58\t[WPA2-PSK-CCMP][ESS]\tAP_{:04d}_" + ("B" * 40) + "\n"
        scan_rows = ["bssid / frequency / signal level / flags / ssid\n"]
        for i in range(900):
            scan_rows.append(row_template.format((i >> 8) & 0xFF, i & 0xFF, i))
        oversized_scan = "".join(scan_rows)
        self.assertGreater(len(oversized_scan.encode("utf-8")), 65535)

        mode = {
            "signal_poll": "RSSI=-56\nLINKSPEED=72\nNOISE=-92\nFREQUENCY=5180\n",
            "status": oversized_status,
            "scan_results": oversized_scan,
        }

        def handle_cmd(cmd: str):
            if cmd == "SIGNAL_POLL":
                return mode["signal_poll"]
            if cmd == "STATUS":
                return mode["status"]
            if cmd == "SCAN":
                return "OK\n"
            if cmd == "SCAN_RESULTS":
                return mode["scan_results"]
            return "FAIL\n"

        server = FakeWpaServer(sock_path, handle_cmd)
        server.start()
        self.addCleanup(server.close)

        client = wml.WpaSignalClient(sock_path=sock_path, timeout_s=0.2, client_dir=td)
        self.addCleanup(client.close)

        # 1. Oversized STATUS (>4096 bytes) -> WPA_CTRL_TRUNCATED without retrying
        status_before = server.received_cmds.count("STATUS")
        status, status_err = client.query_status()
        self.assertIsNone(status)
        self.assertEqual(status_err, "WPA_CTRL_TRUNCATED")
        self.assertEqual(server.received_cmds.count("STATUS"), status_before + 1)

        # 2. Oversized STATUS during query_signal_poll / RssiSampler / Daemon -> STANDBY without proc fallback
        clock = {"t": 100.0}
        sampler = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=proc_file,
            iface="wlan0",
            unassociated_scan_mode=True,
            scan_interval_s=5.0,
            monotonic_fn=lambda: clock["t"],
        )
        detector = wml.MotionDetector(wml.DetectorConfig(warmup_samples=1))
        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=8192, backup_count=1)
        daemon = wml.WifiMotionLabDaemon(
            sampler=sampler,
            detector=detector,
            state_path=state_file,
            events_writer=writer,
            poll_hz=2.0,
            monotonic_fn=lambda: clock["t"],
        )

        status_before = server.received_cmds.count("STATUS")
        doc = daemon.step()
        self.assertEqual(doc["state"], "STANDBY")
        self.assertEqual(doc["link_status"], "STANDBY")
        self.assertEqual(doc["reason"], "WPA_CTRL_TRUNCATED")
        self.assertIsNone(doc["rssi_dbm"])
        self.assertEqual(server.received_cmds.count("STATUS"), status_before + 1)

        # 3. Socket remains usable for subsequent normal-sized STATUS without reconnect errors
        mode["status"] = "bssid=aa:bb:cc:dd:ee:01\nwpa_state=COMPLETED\n"
        doc_ok = daemon.step()
        self.assertEqual(doc_ok["link_status"], "LIVE")
        self.assertEqual(doc_ok["source"], "signal_poll")
        self.assertEqual(doc_ok["bssid"], "aa:bb:cc:dd:ee:01")

        # 4. Oversized SCAN_RESULTS (>65535 bytes) -> WPA_CTRL_TRUNCATED without retrying
        scan_res_before = server.received_cmds.count("SCAN_RESULTS")
        rows, scan_err = client.query_scan_results()
        self.assertIsNone(rows)
        self.assertEqual(scan_err, "WPA_CTRL_TRUNCATED")
        self.assertEqual(server.received_cmds.count("SCAN_RESULTS"), scan_res_before + 1)

        # 5. Unassociated scan mode with oversized SCAN_RESULTS fails closed to STANDBY
        mode["signal_poll"] = "FAIL\n"
        mode["status"] = "wpa_state=DISCONNECTED\n"
        clock["t"] += 5.0
        doc_scan = daemon.step()
        self.assertEqual(doc_scan["state"], "STANDBY")
        self.assertEqual(doc_scan["link_status"], "STANDBY")
        self.assertEqual(doc_scan["reason"], "WPA_CTRL_TRUNCATED")
        self.assertIsNone(sampler._last_ambient_rows)

    def test_signal_poll_fail_plus_truncated_or_timed_out_status_enters_standby(self):
        td = tempfile.mkdtemp(prefix="mlab_spfail_trunc_")
        self.addCleanup(shutil.rmtree, td, True)
        sock_path = os.path.join(td, "wlan0")
        proc_file = os.path.join(td, "wireless")
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")

        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000   55.  -54.  -94.  0 0 0 0 0 0\n")

        oversized_status = ("pad=" + ("Z" * 100) + "\n") * 50 + "wpa_state=COMPLETED\n"
        mode = {"signal_poll": "FAIL\n", "status": oversized_status}

        def handle_cmd(cmd: str):
            if cmd == "SIGNAL_POLL":
                return mode["signal_poll"]
            if cmd == "STATUS":
                return mode["status"]
            return "FAIL\n"

        server = FakeWpaServer(sock_path, handle_cmd)
        server.start()
        self.addCleanup(server.close)

        client = wml.WpaSignalClient(sock_path=sock_path, timeout_s=0.1, client_dir=td)
        self.addCleanup(client.close)
        sampler = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=proc_file,
            iface="wlan0",
            unassociated_scan_mode=True,
        )
        detector = wml.MotionDetector(wml.DetectorConfig(warmup_samples=1))
        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=8192, backup_count=1)
        daemon = wml.WifiMotionLabDaemon(
            sampler=sampler,
            detector=detector,
            state_path=state_file,
            events_writer=writer,
            poll_hz=2.0,
        )

        for poll_raw in ("FAIL\n", "LINKSPEED=0\n"):
            mode["signal_poll"] = poll_raw
            for status_raw, expected_reason in (
                (oversized_status, "WPA_CTRL_TRUNCATED"),
                (None, "WPA_CTRL_UNRESPONSIVE"),
                ("ssid=GhostNet\n", "WPA_STATUS_UNVERIFIED"),
            ):
                mode["status"] = status_raw
                scans_before = server.received_cmds.count("SCAN")
                doc = daemon.step()
                self.assertEqual(doc["state"], "STANDBY")
                self.assertEqual(doc["link_status"], "STANDBY")
                self.assertEqual(doc["reason"], expected_reason)
                self.assertIsNone(doc["rssi_dbm"])
                self.assertEqual(server.received_cmds.count("SCAN"), scans_before)

    def test_recv_dgram_falls_back_when_recvmsg_unavailable(self):
        class RecvOnlySock:
            def __init__(self, payload: bytes):
                self._payload = payload
                self.recv_sizes = []

            def recv(self, bufsize: int) -> bytes:
                self.recv_sizes.append(bufsize)
                return self._payload

        sock = RecvOnlySock(b"OK\n")
        data, truncated = wml._recv_dgram(sock, 1024)
        self.assertEqual(data, b"OK\n")
        self.assertFalse(truncated)
        self.assertEqual(sock.recv_sizes, [1024])

    def test_daemon_rejects_non_finite_non_positive_and_bool_poll_hz(self):
        td = tempfile.mkdtemp(prefix="mlab_poll_hz_")
        self.addCleanup(shutil.rmtree, td, True)
        state_file = os.path.join(td, "state.json")
        events_file = os.path.join(td, "events.jsonl")

        client = wml.WpaSignalClient(sock_path=os.path.join(td, "missing.sock"), timeout_s=0.1, client_dir=td)
        self.addCleanup(client.close)
        sampler = wml.RssiSampler(wpa_client=client, proc_wireless_path=os.path.join(td, "no_proc"))
        self.addCleanup(sampler.close)
        detector = wml.MotionDetector()
        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=4096, backup_count=1)

        for bad_rate in (float("inf"), float("-inf"), float("nan"), 0, 0.0, -1, -0.5, True, False):
            with self.subTest(poll_hz=bad_rate):
                with self.assertRaises(ValueError):
                    wml.WifiMotionLabDaemon(
                        sampler=sampler,
                        detector=detector,
                        state_path=state_file,
                        events_writer=writer,
                        poll_hz=bad_rate,
                    )

        daemon = wml.WifiMotionLabDaemon(
            sampler=sampler,
            detector=detector,
            state_path=state_file,
            events_writer=writer,
            poll_hz=2.0,
        )
        self.assertEqual(daemon.poll_hz, 2.0)
        self.assertEqual(daemon.interval_s, 0.5)

    def test_arg_parser_rejects_invalid_poll_hz_before_lock_acquisition(self):
        import contextlib
        import io

        parser = wml.build_arg_parser()
        for raw_val in ("inf", "-inf", "nan", "0", "0.0", "-1", "-0.5", "True", "False", "abc"):
            with self.subTest(raw_val=raw_val):
                buf = io.StringIO()
                with contextlib.redirect_stderr(buf):
                    with self.assertRaises(SystemExit) as cm:
                        parser.parse_args(["--poll-hz", raw_val])
                self.assertEqual(cm.exception.code, 2)

        parsed = parser.parse_args(["--poll-hz", "1.5"])
        self.assertEqual(parsed.poll_hz, 1.5)

        td = tempfile.mkdtemp(prefix="mlab_cli_lock_")
        self.addCleanup(shutil.rmtree, td, True)
        lock_path = os.path.join(td, "daemon.lock")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            with self.assertRaises(SystemExit) as cm:
                wml.main(["--poll-hz", "inf", "--lockfile", lock_path])
        self.assertEqual(cm.exception.code, 2)
        self.assertFalse(os.path.exists(lock_path))

    def test_read_motion_state_rejects_non_rfc8259_json_constants(self):
        td = tempfile.mkdtemp(prefix="mlab_bad_json_const_")
        self.addCleanup(shutil.rmtree, td, True)

        for token in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(token=token):
                state_path = os.path.join(td, f"state_{token}.json")
                with open(state_path, "w", encoding="utf-8") as fh:
                    fh.write(f'{{"state": "OCCUPIED", "link_status": "LIVE", "ts_epoch": {token}}}')
                doc = wml.read_motion_state(state_path)
                self.assertEqual(doc["state"], "STANDBY")
                self.assertEqual(doc["link_status"], "STANDBY")
                self.assertEqual(doc["reason"], "STATE_READ_ERROR:ValueError")

    def test_build_summary_guards_non_finite_bool_and_missing_ts_epoch(self):
        from unittest import mock

        td = tempfile.mkdtemp(prefix="mlab_summary_ts_")
        self.addCleanup(shutil.rmtree, td, True)
        events_path = os.path.join(td, "events.jsonl")

        # 1. Missing state file -> age_s=None, stale=False, no error
        missing_summary = wml.build_summary(
            state_path=os.path.join(td, "missing.json"),
            events_path=events_path,
        )
        self.assertEqual(missing_summary["state"], "STANDBY")
        self.assertEqual(missing_summary["reason"], "STATE_FILE_MISSING")
        self.assertIsNone(missing_summary["age_s"])
        self.assertFalse(missing_summary["stale"])

        # 2. JSON with null or omitted ts_epoch -> age_s=None, stale=False
        for label, payload in (
            ("null", {"state": "OCCUPIED", "link_status": "LIVE", "ts_epoch": None}),
            ("omitted", {"state": "OCCUPIED", "link_status": "LIVE"}),
        ):
            with self.subTest(case=label):
                p = os.path.join(td, f"state_{label}.json")
                with open(p, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh)
                summary = wml.build_summary(state_path=p, events_path=events_path)
                self.assertIsNone(summary["age_s"])
                self.assertFalse(summary["stale"])

        # 3. Valid RFC 8259 JSON with boolean ts_epoch -> age_s=None, stale=True
        for bval in (True, False):
            with self.subTest(json_bool=bval):
                p = os.path.join(td, f"state_bool_{bval}.json")
                with open(p, "w", encoding="utf-8") as fh:
                    json.dump({"state": "OCCUPIED", "link_status": "LIVE", "ts_epoch": bval}, fh)
                summary = wml.build_summary(state_path=p, events_path=events_path)
                self.assertIsNone(summary["age_s"])
                self.assertTrue(summary["stale"])

        # 4. Non-RFC8259 JSON constants on disk -> STANDBY fallback with STATE_READ_ERROR:ValueError
        for token in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(file_token=token):
                p = os.path.join(td, f"state_const_{token}.json")
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write(f'{{"state": "OCCUPIED", "link_status": "LIVE", "ts_epoch": {token}}}')
                summary = wml.build_summary(state_path=p, events_path=events_path)
                self.assertEqual(summary["state"], "STANDBY")
                self.assertEqual(summary["reason"], "STATE_READ_ERROR:ValueError")
                self.assertIsNone(summary["age_s"])

        # 5. Direct non-finite / bool / string ts_epoch returned by read_motion_state -> age_s=None, stale=True
        for bad_ts in (float("nan"), float("inf"), float("-inf"), True, False, "1700000000"):
            with self.subTest(mock_ts_epoch=bad_ts):
                with mock.patch.object(
                    wml,
                    "read_motion_state",
                    return_value={"state": "OCCUPIED", "link_status": "LIVE", "ts_epoch": bad_ts},
                ):
                    summary = wml.build_summary(state_path="ignored.json", events_path=events_path)
                self.assertIsNone(summary["age_s"])
                self.assertTrue(summary["stale"])

        # 6. Valid finite ts_epoch -> computes age_s and stale flag properly
        now = time.time()
        fresh_path = os.path.join(td, "state_fresh.json")
        with open(fresh_path, "w", encoding="utf-8") as fh:
            json.dump({"state": "OCCUPIED", "link_status": "LIVE", "ts_epoch": now - 1.0}, fh)
        fresh = wml.build_summary(state_path=fresh_path, events_path=events_path, stale_after_s=5.0)
        self.assertIsNotNone(fresh["age_s"])
        self.assertFalse(fresh["stale"])

        stale_path = os.path.join(td, "state_stale.json")
        with open(stale_path, "w", encoding="utf-8") as fh:
            json.dump({"state": "OCCUPIED", "link_status": "LIVE", "ts_epoch": now - 10.0}, fh)
        stale_summary = wml.build_summary(state_path=stale_path, events_path=events_path, stale_after_s=5.0)
        self.assertGreater(stale_summary["age_s"], 5.0)
        self.assertTrue(stale_summary["stale"])

    def test_daemon_step_and_run_survive_event_log_symlink_and_enospc_and_recover(self):
        td = tempfile.mkdtemp(prefix="mlab_event_log_")
        self.addCleanup(shutil.rmtree, td, True)
        sock_path = os.path.join(td, "wlan0")
        state_path = os.path.join(td, "wifi_motion_state.json")
        events_path = os.path.join(td, "wifi_motion_events.jsonl")
        victim_path = os.path.join(td, "victim.txt")
        with open(victim_path, "w", encoding="utf-8") as fh:
            fh.write("UNTOUCHED\n")
        os.symlink(victim_path, events_path)

        def responder(cmd: str):
            if cmd == "SIGNAL_POLL":
                return "RSSI=-54\nLINKSPEED=72\nNOISE=-92\nFREQUENCY=2437\n"
            if cmd == "STATUS":
                return "bssid=aa:bb:cc:dd:ee:01\nwpa_state=COMPLETED\n"
            return "FAIL\n"

        srv = FakeWpaServer(sock_path, responder)
        srv.start()
        self.addCleanup(srv.close)

        clock = {"mono": 100.0, "wall": 1_750_000_000.0}

        def mono_fn() -> float:
            clock["mono"] += 0.5
            return clock["mono"]

        def wall_fn() -> float:
            clock["wall"] += 0.5
            return clock["wall"]

        client = wml.WpaSignalClient(sock_path=sock_path, timeout_s=0.2, client_dir=td)
        sampler = wml.RssiSampler(wpa_client=client, proc_wireless_path=os.path.join(td, "no_proc"))
        self.addCleanup(sampler.close)
        detector = wml.MotionDetector(wml.DetectorConfig(warmup_samples=2))
        writer = wml.RotatingJsonlWriter(events_path, max_total_bytes=8192, backup_count=1)
        daemon = wml.WifiMotionLabDaemon(
            sampler=sampler,
            detector=detector,
            state_path=state_path,
            events_writer=writer,
            poll_hz=2.0,
            log_samples=True,
            state_heartbeat_s=60.0,
            monotonic_fn=mono_fn,
            wall_time_fn=wall_fn,
            sleep_fn=lambda _s: None,
        )

        real_atomic_write = wml.atomic_write_json
        with mock.patch.object(wml, "atomic_write_json", wraps=real_atomic_write) as mock_write:
            # 1. Symlink fault across sample + state_transition + sample records
            daemon.run(max_samples=3)
            self.assertEqual(daemon.samples_total, 3)
            with open(victim_path, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "UNTOUCHED\n")
            with open(state_path, "r", encoding="utf-8") as fh:
                persisted = json.load(fh)
            self.assertEqual(persisted["event_log"]["status"], wml.EVENT_LOG_DEGRADED)
            self.assertEqual(persisted["event_log"]["reason"], "EVENT_LOG_UNSAFE_SYMLINK")
            self.assertEqual(persisted["event_log"]["errno"], errno.ELOOP)
            self.assertEqual(persisted["event_log"]["dropped_count"], 3)
            self.assertEqual(persisted["event_log"]["path"], events_path)

            # 2. Remove symlink -> next step() recovers to OK and forces state write within heartbeat
            os.unlink(events_path)
            writes_before_recover = mock_write.call_count
            doc_rec = daemon.step()
            self.assertEqual(mock_write.call_count, writes_before_recover + 1)
            self.assertEqual(doc_rec["event_log"]["status"], wml.EVENT_LOG_OK)
            self.assertEqual(doc_rec["event_log"]["reason"], wml.EVENT_LOG_OK)
            self.assertIsNone(doc_rec["event_log"]["errno"])
            self.assertEqual(doc_rec["event_log"]["dropped_count"], 3)
            with open(state_path, "r", encoding="utf-8") as fh:
                persisted_rec = json.load(fh)
            self.assertEqual(persisted_rec["event_log"], doc_rec["event_log"])
            with open(events_path, "r", encoding="utf-8") as fh:
                self.assertEqual(len(fh.readlines()), 1)

            # 3. Simulated ENOSPC -> forces state write on OK->DEGRADED and survives run()
            writes_before_enospc = mock_write.call_count
            with mock.patch.object(
                daemon.events_writer,
                "append",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ):
                doc_enospc = daemon.step()
                self.assertEqual(mock_write.call_count, writes_before_enospc + 1)
                self.assertEqual(doc_enospc["event_log"]["status"], wml.EVENT_LOG_DEGRADED)
                self.assertEqual(
                    doc_enospc["event_log"]["reason"],
                    f"EVENT_LOG_IO_ERROR:{errno.ENOSPC}",
                )
                self.assertEqual(doc_enospc["event_log"]["errno"], errno.ENOSPC)
                self.assertEqual(doc_enospc["event_log"]["dropped_count"], 4)

                daemon.run(max_samples=7)
            with open(state_path, "r", encoding="utf-8") as fh:
                persisted_enospc = json.load(fh)
            self.assertEqual(persisted_enospc["event_log"]["status"], wml.EVENT_LOG_DEGRADED)
            self.assertEqual(
                persisted_enospc["event_log"]["reason"],
                f"EVENT_LOG_IO_ERROR:{errno.ENOSPC}",
            )
            self.assertEqual(persisted_enospc["event_log"]["errno"], errno.ENOSPC)
            self.assertEqual(persisted_enospc["event_log"]["dropped_count"], 6)

            # 4. Reason change while DEGRADED (ENOSPC -> ELOOP) forces state write within heartbeat
            os.unlink(events_path)
            os.symlink(victim_path, events_path)
            writes_before_reason_change = mock_write.call_count
            doc_eloop = daemon.step()
            self.assertEqual(mock_write.call_count, writes_before_reason_change + 1)
            self.assertEqual(doc_eloop["event_log"]["status"], wml.EVENT_LOG_DEGRADED)
            self.assertEqual(doc_eloop["event_log"]["reason"], "EVENT_LOG_UNSAFE_SYMLINK")
            self.assertEqual(doc_eloop["event_log"]["errno"], errno.ELOOP)
            self.assertEqual(doc_eloop["event_log"]["dropped_count"], 7)

            # 5. Fault clears -> recovers to OK while preserving cumulative dropped_count=7
            os.unlink(events_path)
            writes_before_final = mock_write.call_count
            doc_final = daemon.step()
            self.assertEqual(mock_write.call_count, writes_before_final + 1)
            self.assertEqual(doc_final["event_log"]["status"], wml.EVENT_LOG_OK)
            self.assertEqual(doc_final["event_log"]["reason"], wml.EVENT_LOG_OK)
            self.assertIsNone(doc_final["event_log"]["errno"])
            self.assertEqual(doc_final["event_log"]["dropped_count"], 7)
            with open(events_path, "r", encoding="utf-8") as fh:
                self.assertEqual(len(fh.readlines()), 1)
            with open(victim_path, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "UNTOUCHED\n")

    def test_summary_readers_refuse_fifo_without_blocking(self):
        td = tempfile.mkdtemp(prefix="mlab_fifo_guard_")
        self.addCleanup(shutil.rmtree, td, True)
        state_fifo = os.path.join(td, "state.fifo")
        events_fifo = os.path.join(td, "events.fifo")
        os.mkfifo(state_fifo)
        os.mkfifo(events_fifo)

        t0 = time.monotonic()
        state = wml.read_motion_state(state_fifo)
        events = wml.read_motion_events(events_fifo, limit=10)
        elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 0.5)
        self.assertEqual(state["state"], "STANDBY")
        self.assertEqual(state["link_status"], "STANDBY")
        self.assertTrue(state["reason"].startswith("STATE_READ_ERROR:"))
        self.assertEqual(events, [])

    def test_summary_readers_reject_leaf_symlinks(self):
        td = tempfile.mkdtemp(prefix="mlab_symlink_guard_")
        self.addCleanup(shutil.rmtree, td, True)
        secret_state = os.path.join(td, "secret_state.json")
        secret_events = os.path.join(td, "secret_events.jsonl")
        with open(secret_state, "w", encoding="utf-8") as fh:
            json.dump({"state": "OCCUPIED", "link_status": "LIVE", "bssid": "aa:bb:cc:dd:ee:ff"}, fh)
        with open(secret_events, "w", encoding="utf-8") as fh:
            fh.write('{"event": "state_transition", "to": "OCCUPIED"}\n')

        state_link = os.path.join(td, "state_link.json")
        events_link = os.path.join(td, "events_link.jsonl")
        broken_link = os.path.join(td, "broken_state_link.json")
        os.symlink(secret_state, state_link)
        os.symlink(secret_events, events_link)
        os.symlink(os.path.join(td, "does_not_exist.json"), broken_link)

        state = wml.read_motion_state(state_link)
        self.assertEqual(state["state"], "STANDBY")
        self.assertTrue(state["reason"].startswith("STATE_READ_ERROR:"))
        self.assertIsNone(state["bssid"])

        broken_state = wml.read_motion_state(broken_link)
        self.assertEqual(broken_state["state"], "STANDBY")
        self.assertTrue(broken_state["reason"].startswith("STATE_READ_ERROR:"))

        events = wml.read_motion_events(events_link, limit=10)
        self.assertEqual(events, [])

    def test_summary_readers_reject_oversized_state_and_events(self):
        td = tempfile.mkdtemp(prefix="mlab_oversized_guard_")
        self.addCleanup(shutil.rmtree, td, True)

        big_state = os.path.join(td, "big_state.json")
        pad = "a" * (wml.DEFAULT_MAX_JSON_READ_BYTES + 64)
        with open(big_state, "w", encoding="utf-8") as fh:
            json.dump({"state": "OCCUPIED", "link_status": "LIVE", "pad": pad}, fh)
        self.assertGreater(os.path.getsize(big_state), wml.DEFAULT_MAX_JSON_READ_BYTES)

        state = wml.read_motion_state(big_state)
        self.assertEqual(state["state"], "STANDBY")
        self.assertEqual(state["link_status"], "STANDBY")
        self.assertTrue(state["reason"].startswith("STATE_READ_ERROR:"))

        big_events = os.path.join(td, "big_events.jsonl")
        with open(big_events, "wb") as fh:
            fh.write(b'{"event": "state_transition", "to": "OCCUPIED"}\n')
            fh.truncate(wml.DEFAULT_MAX_JSONL_READ_BYTES + 1)
        self.assertGreater(os.path.getsize(big_events), wml.DEFAULT_MAX_JSONL_READ_BYTES)

        events = wml.read_motion_events(big_events, limit=10)
        self.assertEqual(events, [])

    def test_read_motion_events_and_summary_json_enforce_strict_rfc8259_json(self):
        import contextlib
        import io

        td = tempfile.mkdtemp(prefix="mlab_strict_json_")
        self.addCleanup(shutil.rmtree, td, True)
        state_path = os.path.join(td, "state.json")
        events_path = os.path.join(td, "events.jsonl")

        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "state": "OCCUPIED",
                    "link_status": "LIVE",
                    "reason": "RSSI_VARIANCE",
                    "source": "wpa_supplicant",
                    "ts_epoch": time.time(),
                },
                fh,
            )

        raw_lines = (
            b'{"event": "state_transition", "to": "OCCUPIED", "z_score": NaN}\r\n'
            b'{"event": "state_transition", "to": "STILL", "z_score": Infinity}\r'
            b'{"event": "state_transition", "to": "STANDBY", "z_score": -Infinity}\n'
            b'{"event": "state_transition", "to": "OCCUPIED", "z_score": 3.1, "note": "bad-\xff-utf8"}\r\n'
            b'{"event": "sample", "z_score": 1.2}\n'
        )
        with open(events_path, "wb") as fh:
            fh.write(raw_lines)

        events = wml.read_motion_events(events_path, limit=10, transitions_only=True)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["z_score"], 3.1)
        self.assertIn("\ufffd", events[0]["note"])

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = wml.main(
                [
                    "--summary",
                    "--json",
                    "--state-file",
                    state_path,
                    "--events-file",
                    events_path,
                ]
            )
        self.assertEqual(rc, 0)
        parsed = json.loads(out.getvalue(), parse_constant=wml._reject_json_constant)
        self.assertEqual(parsed["state"], "OCCUPIED")
        self.assertEqual(len(parsed["recent_transitions"]), 1)
        self.assertEqual(parsed["recent_transitions"][0]["z_score"], 3.1)

        with mock.patch.object(
            wml,
            "build_summary",
            return_value={"state": "OCCUPIED", "z_score": float("nan")},
        ):
            with self.assertRaises(ValueError):
                wml.main(
                    [
                        "--summary",
                        "--json",
                        "--state-file",
                        state_path,
                        "--events-file",
                        events_path,
                    ]
                )


class TestWifiMotionLabNumericValidation(unittest.TestCase):
    """Regression tests for DetectorConfig, RssiSampler, Daemon, and CLI numeric validation."""

    def test_detector_config_rejects_invalid_numeric_params_and_accepts_boundaries(self):
        import math

        bad_positive_floats = (
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
            0,
            0.0,
            -0.5,
            -1,
        )
        for field_name in (
            "window_s",
            "short_window_s",
            "variance_threshold",
            "z_threshold",
            "min_std_dbm",
            "ambient_short_window_s",
        ):
            for bad_val in bad_positive_floats:
                with self.subTest(field=field_name, value=bad_val):
                    with self.assertRaises(ValueError):
                        wml.DetectorConfig(**{field_name: bad_val})

        bad_unit_floats = bad_positive_floats + (1.0001, 2.0)
        for field_name in ("ewma_alpha", "hysteresis_ratio"):
            for bad_val in bad_unit_floats:
                with self.subTest(field=field_name, value=bad_val):
                    with self.assertRaises(ValueError):
                        wml.DetectorConfig(**{field_name: bad_val})

        bad_pos_ints = (0, -1, True, False, 1.5, float("nan"), float("inf"))
        for field_name in ("warmup_samples", "ambient_top_k", "ambient_warmup_samples"):
            for bad_val in bad_pos_ints:
                with self.subTest(field=field_name, value=bad_val):
                    with self.assertRaises(ValueError):
                        wml.DetectorConfig(**{field_name: bad_val})

        # Valid boundary values must be accepted and produce finite detector outputs.
        cfg = wml.DetectorConfig(
            window_s=0.5,
            short_window_s=0.5,
            ewma_alpha=1.0,
            warmup_samples=1,
            variance_threshold=0.01,
            z_threshold=0.01,
            min_std_dbm=0.01,
            hysteresis_ratio=1.0,
            ambient_top_k=1,
            ambient_warmup_samples=1,
            ambient_short_window_s=0.5,
        )
        self.assertEqual(cfg.ewma_alpha, 1.0)
        self.assertEqual(cfg.hysteresis_ratio, 1.0)
        self.assertEqual(cfg.warmup_samples, 1)
        self.assertEqual(cfg.ambient_top_k, 1)
        self.assertEqual(cfg.ambient_warmup_samples, 1)

        detector = wml.MotionDetector(cfg)
        res = detector.update(
            1.0,
            {
                "source": "signal_poll",
                "sensing_mode": "associated",
                "bssid": "aa:bb:cc:dd:ee:01",
                "rssi_dbm": -55.0,
            },
        )
        self.assertEqual(res["link_status"], "LIVE")
        self.assertTrue(math.isfinite(res["ewma_dbm"]))

    def test_rssi_sampler_rejects_invalid_scan_interval_s(self):
        td = tempfile.mkdtemp(prefix="mlab_sampler_val_")
        self.addCleanup(shutil.rmtree, td, True)
        client = wml.WpaSignalClient(sock_path=os.path.join(td, "missing.sock"), timeout_s=0.1, client_dir=td)
        self.addCleanup(client.close)

        for bad_val in (float("nan"), float("inf"), float("-inf"), True, False, 0, 0.0, -5.0):
            with self.subTest(scan_interval_s=bad_val):
                with self.assertRaises(ValueError):
                    wml.RssiSampler(
                        wpa_client=client,
                        proc_wireless_path=os.path.join(td, "no_proc"),
                        scan_interval_s=bad_val,
                    )

        sampler = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=os.path.join(td, "no_proc"),
            scan_interval_s=0.25,
        )
        self.assertEqual(sampler.scan_interval_s, 0.25)

    def test_daemon_init_and_run_validate_numeric_params_and_boundaries(self):
        td = tempfile.mkdtemp(prefix="mlab_daemon_val_")
        self.addCleanup(shutil.rmtree, td, True)
        state_file = os.path.join(td, "state.json")
        events_file = os.path.join(td, "events.jsonl")

        class _StubSampler:
            def __init__(self):
                self.closed = False
                self.calls = 0

            def sample(self):
                self.calls += 1
                return None, "WIFI_DISCONNECTED"

            def close(self):
                self.closed = True

        detector = wml.MotionDetector()
        writer = wml.RotatingJsonlWriter(events_file, max_total_bytes=4096, backup_count=0)

        for field_name in ("state_heartbeat_s", "recent_obs_min_interval_s"):
            for bad_val in (float("nan"), float("inf"), float("-inf"), True, False, -0.01, -1):
                with self.subTest(field=field_name, value=bad_val):
                    with self.assertRaises(ValueError):
                        wml.WifiMotionLabDaemon(
                            sampler=_StubSampler(),
                            detector=detector,
                            state_path=state_file,
                            events_writer=writer,
                            **{field_name: bad_val},
                        )

        for bad_len in (0, -1, True, False, 1.5, float("nan"), float("inf")):
            with self.subTest(recent_obs_max_len=bad_len):
                with self.assertRaises(ValueError):
                    wml.WifiMotionLabDaemon(
                        sampler=_StubSampler(),
                        detector=detector,
                        state_path=state_file,
                        events_writer=writer,
                        recent_obs_max_len=bad_len,
                    )

        # Boundary values: 0.0 for heartbeat/interval, 1 for recent_obs_max_len
        sampler = _StubSampler()
        daemon = wml.WifiMotionLabDaemon(
            sampler=sampler,
            detector=detector,
            state_path=state_file,
            events_writer=writer,
            state_heartbeat_s=0.0,
            recent_obs_min_interval_s=0.0,
            recent_obs_max_len=1,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(daemon.state_heartbeat_s, 0.0)
        self.assertEqual(daemon.recent_obs_min_interval_s, 0.0)
        self.assertEqual(daemon.recent_obs_max_len, 1)

        # Invalid duration_s and max_samples in run() fail fast before closing sampler
        for bad_dur in (float("nan"), float("inf"), float("-inf"), True, False, -0.1):
            with self.subTest(duration_s=bad_dur):
                with self.assertRaises(ValueError):
                    daemon.run(duration_s=bad_dur)
                self.assertFalse(sampler.closed)
                self.assertEqual(sampler.calls, 0)

        for bad_max in (-1, True, False, 1.5, float("nan"), float("inf")):
            with self.subTest(max_samples=bad_max):
                with self.assertRaises(ValueError):
                    daemon.run(max_samples=bad_max)
                self.assertFalse(sampler.closed)
                self.assertEqual(sampler.calls, 0)

        # Valid boundary inputs max_samples=0 and duration_s=0.0 exit cleanly with 0 samples
        daemon.run(max_samples=0)
        self.assertEqual(daemon.samples_total, 0)
        self.assertTrue(sampler.closed)

        sampler2 = _StubSampler()
        daemon2 = wml.WifiMotionLabDaemon(
            sampler=sampler2,
            detector=detector,
            state_path=state_file,
            events_writer=writer,
            sleep_fn=lambda _s: None,
        )
        daemon2.run(duration_s=0.0)
        self.assertEqual(daemon2.samples_total, 0)
        self.assertTrue(sampler2.closed)

    def test_arg_parser_validates_all_numeric_flags_and_preserves_boundaries(self):
        import contextlib
        import io

        parser = wml.build_arg_parser()

        def _assert_rejected(flag: str, raw_val: str) -> None:
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                with self.assertRaises(SystemExit) as cm:
                    parser.parse_args([flag, raw_val])
            self.assertEqual(cm.exception.code, 2, f"Expected exit 2 for {flag} {raw_val}")

        for flag in (
            "--poll-hz",
            "--window-s",
            "--short-window-s",
            "--variance-threshold",
            "--z-threshold",
            "--scan-interval-s",
        ):
            for bad in ("nan", "inf", "-inf", "0", "0.0", "-1", "-0.5", "True", "False", "abc"):
                with self.subTest(flag=flag, raw=bad):
                    _assert_rejected(flag, bad)

        for flag in ("--state-heartbeat-s", "--duration-s"):
            for bad in ("nan", "inf", "-inf", "-0.1", "-1", "True", "False", "abc"):
                with self.subTest(flag=flag, raw=bad):
                    _assert_rejected(flag, bad)

        for bad in ("nan", "inf", "-inf", "0", "0.0", "-0.1", "1.01", "2", "True", "False", "abc"):
            with self.subTest(flag="--ewma-alpha", raw=bad):
                _assert_rejected("--ewma-alpha", bad)

        for bad in ("0", "-1", "1.5", "nan", "inf", "True", "False", "abc"):
            with self.subTest(flag="--warmup-samples", raw=bad):
                _assert_rejected("--warmup-samples", bad)

        for bad in ("511", "0", "-1", "512.5", "nan", "inf", "True", "False"):
            with self.subTest(flag="--max-events-bytes", raw=bad):
                _assert_rejected("--max-events-bytes", bad)

        for flag in ("--backup-count", "--max-samples", "--recent"):
            for bad in ("-1", "1.5", "nan", "inf", "True", "False", "abc"):
                with self.subTest(flag=flag, raw=bad):
                    _assert_rejected(flag, bad)

        # Valid boundary values across all numeric flags
        args = parser.parse_args(
            [
                "--poll-hz", "0.5",
                "--state-heartbeat-s", "0.0",
                "--window-s", "1.0",
                "--short-window-s", "0.5",
                "--ewma-alpha", "1.0",
                "--warmup-samples", "1",
                "--variance-threshold", "0.1",
                "--z-threshold", "0.5",
                "--max-events-bytes", "512",
                "--backup-count", "0",
                "--scan-interval-s", "0.5",
                "--duration-s", "0.0",
                "--max-samples", "0",
                "--recent", "0",
            ]
        )
        self.assertEqual(args.poll_hz, 0.5)
        self.assertEqual(args.state_heartbeat_s, 0.0)
        self.assertEqual(args.window_s, 1.0)
        self.assertEqual(args.short_window_s, 0.5)
        self.assertEqual(args.ewma_alpha, 1.0)
        self.assertEqual(args.warmup_samples, 1)
        self.assertEqual(args.variance_threshold, 0.1)
        self.assertEqual(args.z_threshold, 0.5)
        self.assertEqual(args.max_events_bytes, 512)
        self.assertEqual(args.backup_count, 0)
        self.assertEqual(args.scan_interval_s, 0.5)
        self.assertEqual(args.duration_s, 0.0)
        self.assertEqual(args.max_samples, 0)
        self.assertEqual(args.recent, 0)

        # Invalid numeric CLI arg must fail before lock acquisition
        td = tempfile.mkdtemp(prefix="mlab_cli_val_lock_")
        self.addCleanup(shutil.rmtree, td, True)
        lock_path = os.path.join(td, "daemon.lock")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            with self.assertRaises(SystemExit) as cm:
                wml.main(["--ewma-alpha", "nan", "--lockfile", lock_path])
        self.assertEqual(cm.exception.code, 2)
        self.assertFalse(os.path.exists(lock_path))

    def test_direct_script_execution_chroot_import_fallback(self):
        import subprocess

        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        script_path = os.path.join(REPO_ROOT, "deck", "lab", "wifi_motion_lab.py")
        proc = subprocess.run(
            [sys.executable, script_path, "--help"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr:\n{proc.stderr}")
        self.assertIn("--ewma-alpha", proc.stdout)
        self.assertIn("--lte-state-file", proc.stdout)
        self.assertIn("--ble-state-file", proc.stdout)
        self.assertIn("--fuse-lte-state", proc.stdout)


class _ScriptedSampler:
    """Minimal deterministic sampler for daemon-level fusion tests."""

    def __init__(self, readings):
        self._readings = list(readings)
        self._idx = 0
        self.closed = False

    def sample(self):
        if not self._readings:
            return None, "NO_LIVE_RSSI"
        item = self._readings[min(self._idx, len(self._readings) - 1)]
        self._idx += 1
        return item

    def close(self):
        self.closed = True


class TestEmbeddedLteBleFusion(unittest.TestCase):
    def _make_daemon(
        self,
        td,
        readings,
        *,
        wall_now=1735700000.0,
        lte_state_file=None,
        ble_state_file=None,
        secondary_max_age_s=15.0,
        warmup_samples=3,
        variance_threshold=1.5,
        z_threshold=2.5,
    ):
        clock = {"mono": 100.0, "wall": float(wall_now)}

        def _mono():
            clock["mono"] += 0.5
            return clock["mono"]

        def _wall():
            clock["wall"] += 0.5
            return clock["wall"]

        cfg = wml.DetectorConfig(
            warmup_samples=warmup_samples,
            variance_threshold=variance_threshold,
            z_threshold=z_threshold,
        )
        detector = wml.MotionDetector(cfg)
        sampler = _ScriptedSampler(readings)
        state_path = os.path.join(td, "wifi_motion_state.json")
        events_path = os.path.join(td, "wifi_motion_events.jsonl")
        writer = wml.RotatingJsonlWriter(events_path)
        daemon = wml.WifiMotionLabDaemon(
            sampler=sampler,
            detector=detector,
            state_path=state_path,
            events_writer=writer,
            poll_hz=2.0,
            state_heartbeat_s=0.0,
            monotonic_fn=_mono,
            wall_time_fn=_wall,
            sleep_fn=lambda _s: None,
            lte_state_file=lte_state_file,
            ble_state_file=ble_state_file,
            secondary_max_age_s=secondary_max_age_s,
        )
        return daemon, state_path, events_path, clock

    def test_cli_flags_defaults_and_zero_impact_when_omitted(self):
        import contextlib
        import io

        parser = wml.build_arg_parser()
        default_args = parser.parse_args([])
        self.assertIsNone(default_args.lte_state_file)
        self.assertIsNone(default_args.ble_state_file)
        self.assertFalse(default_args.fuse_lte_state)
        self.assertEqual(default_args.secondary_max_age_s, wml.DEFAULT_SECONDARY_MAX_AGE_S)

        parsed = parser.parse_args(
            [
                "--fuse-lte-state",
                "--lte-state-file",
                "/tmp/custom_lte.json",
                "--ble-state-file",
                "/tmp/custom_ble.jsonl",
                "--secondary-max-age-s",
                "12.5",
            ]
        )
        self.assertTrue(parsed.fuse_lte_state)
        self.assertEqual(parsed.lte_state_file, "/tmp/custom_lte.json")
        self.assertEqual(parsed.ble_state_file, "/tmp/custom_ble.jsonl")
        self.assertEqual(parsed.secondary_max_age_s, 12.5)

        for bad in ("0", "-1", "nan", "inf"):
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                with self.assertRaises(SystemExit) as cm:
                    parser.parse_args(["--secondary-max-age-s", bad])
            self.assertEqual(cm.exception.code, 2)

        td = tempfile.mkdtemp(prefix="mlab_zero_impact_")
        self.addCleanup(shutil.rmtree, td, True)
        readings = [
            ({"rssi_dbm": -55.0, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None)
        ] * 5
        daemon, state_path, events_path, _ = self._make_daemon(td, readings)
        for _ in range(5):
            doc = daemon.step()
        for key in ("radio_sources", "fused_confidence", "fused_state", "lte_variance", "ble_variance"):
            self.assertNotIn(key, doc)
        on_disk = wml.read_motion_state(state_path)
        for key in ("radio_sources", "fused_confidence", "fused_state", "lte_variance", "ble_variance"):
            self.assertNotIn(key, on_disk)
        summary = wml.build_summary(state_path=state_path, events_path=events_path)
        self.assertNotIn("fused_state", summary)
        self.assertNotIn("Fusion", wml.format_summary(summary))

    def test_lte_inline_variance_corroboration_and_summary(self):
        td = tempfile.mkdtemp(prefix="mlab_lte_inline_")
        self.addCleanup(shutil.rmtree, td, True)
        wall_now = 1735700000.0
        lte_path = os.path.join(td, "lte_phy_tap_state.json")
        with open(lte_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "status": "LIVE",
                    "reason": "streaming",
                    "ts": wall_now + 2.0,
                    "frames_0xb112": 40,
                    "rssi_ant0_dbm": -82.0,
                    "rssi_var": 3.0,
                },
                f,
            )

        # Wi-Fi has modest variance (~1.2 dB^2, below 1.5 threshold -> STILL),
        # while fresh LTE 0xB112 variance=3.0 strongly corroborates motion.
        readings = [
            ({"rssi_dbm": -55.0, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None),
            ({"rssi_dbm": -56.9, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None),
            ({"rssi_dbm": -55.0, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None),
            ({"rssi_dbm": -56.9, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None),
        ]
        daemon, state_path, events_path, _ = self._make_daemon(
            td, readings, wall_now=wall_now, lte_state_file=lte_path
        )
        doc = None
        for _ in range(4):
            doc = daemon.step()

        assert doc is not None
        # Existing fields remain intact
        self.assertEqual(doc["state"], "STILL")
        self.assertEqual(doc["link_status"], "LIVE")
        self.assertIn("bssid_vectors", doc)
        # Fusion fields present and corroborate motion
        self.assertEqual(doc["lte_variance"], 3.0)
        self.assertIsNone(doc["ble_variance"])
        self.assertEqual(doc["fused_state"], "MOTION")
        self.assertIsNotNone(doc["fused_confidence"])
        self.assertGreaterEqual(doc["fused_confidence"], 0.5)
        self.assertEqual(doc["radio_sources"]["wifi"]["status"], "LIVE")
        self.assertEqual(doc["radio_sources"]["lte"]["status"], "LIVE")
        self.assertTrue(doc["radio_sources"]["lte"]["fresh"])
        self.assertEqual(doc["radio_sources"]["ble"]["status"], "DISABLED")
        self.assertAlmostEqual(
            doc["radio_sources"]["wifi"]["weight"] + doc["radio_sources"]["lte"]["weight"],
            1.0,
            places=3,
        )

        # Verify summary pass-through & formatting
        summary = wml.build_summary(state_path=state_path, events_path=events_path)
        self.assertEqual(summary["fused_state"], "MOTION")
        self.assertEqual(summary["lte_variance"], 3.0)
        formatted = wml.format_summary(summary)
        self.assertIn("Fusion", formatted)
        self.assertIn("MOTION", formatted)

    def test_lte_sibling_phy_tap_0xb112_jsonl_variance(self):
        td = tempfile.mkdtemp(prefix="mlab_lte_sibling_")
        self.addCleanup(shutil.rmtree, td, True)
        wall_now = 1735700000.0
        lte_path = os.path.join(td, "lte_phy_tap_state.json")
        phy_dir = os.path.join(td, "phy_tap")
        os.makedirs(phy_dir, exist_ok=True)
        with open(lte_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "status": "LIVE",
                    "reason": "streaming",
                    "ts": wall_now + 1.0,
                    "frames_0xb112": 6,
                },
                f,
            )
        phy_jsonl = os.path.join(phy_dir, "phy_001.jsonl")
        lte_rssis = [-80.0, -84.0, -79.0, -85.0, -80.0, -84.0]
        with open(phy_jsonl, "w", encoding="utf-8") as f:
            for idx, rssi in enumerate(lte_rssis):
                f.write(
                    json.dumps(
                        {
                            "type": "phy_0xb112",
                            "log_code": "0xB112",
                            "rx_ts": wall_now - 2.0 + idx * 0.5,
                            "rssi_ant0_dbm": rssi,
                        }
                    )
                    + "\n"
                )
            # Non-0xB112 record should be ignored
            f.write(
                json.dumps(
                    {
                        "type": "rrc_0xb0c0",
                        "log_code": "0xB0C0",
                        "rx_ts": wall_now + 1.0,
                    }
                )
                + "\n"
            )

        readings = [
            ({"rssi_dbm": -55.0, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None),
            ({"rssi_dbm": -55.1, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None),
            ({"rssi_dbm": -55.0, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None),
            ({"rssi_dbm": -55.1, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None),
        ]
        daemon, _, _, _ = self._make_daemon(
            td, readings, wall_now=wall_now, lte_state_file=lte_path
        )
        doc = None
        for _ in range(4):
            doc = daemon.step()
        assert doc is not None
        self.assertEqual(doc["radio_sources"]["lte"]["status"], "LIVE")
        self.assertEqual(doc["radio_sources"]["lte"]["sample_count"], 6)
        self.assertIsNotNone(doc["lte_variance"])
        self.assertGreater(doc["lte_variance"], 4.0)

    def test_ble_jsonl_per_device_variance_and_multi_radio_fusion(self):
        td = tempfile.mkdtemp(prefix="mlab_ble_fusion_")
        self.addCleanup(shutil.rmtree, td, True)
        wall_now = 1735700000.0
        lte_path = os.path.join(td, "lte_phy_tap_state.json")
        ble_path = os.path.join(td, "ble_presence.jsonl")

        with open(lte_path, "w", encoding="utf-8") as f:
            json.dump(
                {"status": "LIVE", "reason": "streaming", "ts": wall_now + 1.0, "rssi_var": 3.5},
                f,
            )

        # Two BLE devices with distinct baseline RSSIs (-50 vs -85), each perturbed around its own mean
        ble_lines = [
            {"ts": wall_now - 1.0, "mac": "11:22:33:44:55:01", "rssi": -50.0},
            {"ts": wall_now - 0.5, "mac": "11:22:33:44:55:01", "rssi": -55.0},
            {"ts": wall_now + 0.0, "mac": "11:22:33:44:55:01", "rssi": -49.0},
            {"ts": wall_now - 1.0, "mac": "11:22:33:44:55:02", "rssi": -85.0},
            {"ts": wall_now - 0.5, "mac": "11:22:33:44:55:02", "rssi": -89.0},
            {"ts": wall_now + 0.0, "mac": "11:22:33:44:55:02", "rssi": -84.0},
        ]
        with open(ble_path, "w", encoding="utf-8") as f:
            for rec in ble_lines:
                f.write(json.dumps(rec) + "\n")

        readings = [
            ({"rssi_dbm": -55.0, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None),
            ({"rssi_dbm": -58.0, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None),
            ({"rssi_dbm": -54.0, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None),
            ({"rssi_dbm": -59.0, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None),
        ]
        daemon, _, _, _ = self._make_daemon(
            td,
            readings,
            wall_now=wall_now,
            lte_state_file=lte_path,
            ble_state_file=ble_path,
        )
        doc = None
        for _ in range(4):
            doc = daemon.step()
        assert doc is not None
        self.assertEqual(doc["fused_state"], "MOTION")
        self.assertGreater(doc["fused_confidence"], 0.8)
        self.assertEqual(doc["radio_sources"]["wifi"]["weight"], 0.6)
        self.assertEqual(doc["radio_sources"]["lte"]["weight"], 0.25)
        self.assertEqual(doc["radio_sources"]["ble"]["weight"], 0.15)
        self.assertEqual(doc["radio_sources"]["ble"]["status"], "LIVE")
        self.assertEqual(doc["radio_sources"]["ble"]["device_count"], 2)
        self.assertIsNotNone(doc["ble_variance"])
        # Per-device variance should be ~8-10, NOT ~300 from cross-device offset
        self.assertLess(doc["ble_variance"], 25.0)

    def test_absent_stale_standby_symlink_and_malformed_secondary_fallback(self):
        td = tempfile.mkdtemp(prefix="mlab_fallback_")
        self.addCleanup(shutil.rmtree, td, True)
        wall_now = 1735700000.0

        readings = [
            ({"rssi_dbm": -55.0, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None),
            ({"rssi_dbm": -55.0, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None),
            ({"rssi_dbm": -55.0, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None),
            ({"rssi_dbm": -55.0, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None),
        ]

        # 1. Missing files
        missing_lte = os.path.join(td, "does_not_exist_lte.json")
        missing_ble = os.path.join(td, "does_not_exist_ble.jsonl")
        daemon, _, _, _ = self._make_daemon(
            td, readings, wall_now=wall_now, lte_state_file=missing_lte, ble_state_file=missing_ble
        )
        for _ in range(4):
            doc = daemon.step()
        self.assertEqual(doc["fused_state"], "STILL")
        self.assertIsNone(doc["lte_variance"])
        self.assertIsNone(doc["ble_variance"])
        self.assertEqual(doc["radio_sources"]["wifi"]["weight"], 1.0)
        self.assertEqual(doc["radio_sources"]["lte"]["status"], "STANDBY")
        self.assertEqual(doc["radio_sources"]["lte"]["reason"], "LTE_FILE_MISSING")
        self.assertEqual(doc["radio_sources"]["ble"]["status"], "STANDBY")
        self.assertEqual(doc["radio_sources"]["ble"]["reason"], "BLE_FILE_MISSING")

        # 2. Stale files (> secondary_max_age_s)
        stale_lte = os.path.join(td, "stale_lte.json")
        stale_ble = os.path.join(td, "stale_ble.jsonl")
        with open(stale_lte, "w", encoding="utf-8") as f:
            json.dump({"status": "LIVE", "ts": wall_now - 120.0, "rssi_var": 9.0}, f)
        with open(stale_ble, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": wall_now - 120.0, "mac": "aa:bb", "rssi": -60}) + "\n")
            f.write(json.dumps({"ts": wall_now - 119.0, "mac": "aa:bb", "rssi": -70}) + "\n")
        daemon2, _, _, _ = self._make_daemon(
            td, readings, wall_now=wall_now, lte_state_file=stale_lte, ble_state_file=stale_ble
        )
        for _ in range(4):
            doc2 = daemon2.step()
        self.assertEqual(doc2["fused_state"], "STILL")
        self.assertEqual(doc2["radio_sources"]["wifi"]["weight"], 1.0)
        self.assertEqual(doc2["radio_sources"]["lte"]["reason"], "LTE_STATE_STALE")
        self.assertEqual(doc2["radio_sources"]["ble"]["reason"], "BLE_STATE_STALE")

        # 3. Symlink refusal and malformed JSON
        real_target = os.path.join(td, "real_lte.json")
        with open(real_target, "w", encoding="utf-8") as f:
            json.dump({"status": "LIVE", "ts": wall_now + 1.0, "rssi_var": 5.0}, f)
        sym_lte = os.path.join(td, "sym_lte.json")
        os.symlink(real_target, sym_lte)
        bad_ble = os.path.join(td, "bad_ble.jsonl")
        with open(bad_ble, "w", encoding="utf-8") as f:
            f.write("{not valid json\nNaN\n")
        daemon3, _, _, _ = self._make_daemon(
            td, readings, wall_now=wall_now, lte_state_file=sym_lte, ble_state_file=bad_ble
        )
        for _ in range(4):
            doc3 = daemon3.step()
        self.assertEqual(doc3["radio_sources"]["lte"]["status"], "STANDBY")
        self.assertEqual(doc3["radio_sources"]["lte"]["reason"], "LTE_NON_REGULAR_FILE")
        self.assertEqual(doc3["radio_sources"]["ble"]["status"], "STANDBY")
        self.assertEqual(doc3["radio_sources"]["ble"]["reason"], "BLE_MALFORMED_JSON")

    def test_all_standby_zero_mock_fusion(self):
        td = tempfile.mkdtemp(prefix="mlab_all_standby_")
        self.addCleanup(shutil.rmtree, td, True)
        wall_now = 1735700000.0
        lte_path = os.path.join(td, "lte_standby.json")
        with open(lte_path, "w", encoding="utf-8") as f:
            json.dump({"status": "STANDBY", "reason": "tap_unavailable", "ts": wall_now}, f)

        readings = [(None, "NO_LIVE_RSSI")] * 2
        daemon, _, _, _ = self._make_daemon(
            td, readings, wall_now=wall_now, lte_state_file=lte_path
        )
        doc = daemon.step()
        self.assertEqual(doc["state"], "STANDBY")
        self.assertEqual(doc["fused_state"], "STANDBY")
        self.assertIsNone(doc["fused_confidence"])
        self.assertIsNone(doc["lte_variance"])
        self.assertEqual(doc["radio_sources"]["lte"]["status"], "STANDBY")
        self.assertEqual(doc["radio_sources"]["lte"]["reason"], "tap_unavailable")

    def test_memory_overhead_and_large_jsonl_tail_cap(self):
        import tracemalloc

        td = tempfile.mkdtemp(prefix="mlab_mem_budget_")
        self.addCleanup(shutil.rmtree, td, True)
        wall_now = 1735700000.0
        lte_path = os.path.join(td, "lte_phy_tap_state.json")
        ble_path = os.path.join(td, "ble_large.jsonl")

        with open(lte_path, "w", encoding="utf-8") as f:
            json.dump({"status": "LIVE", "ts": wall_now + 1.0, "rssi_var": 2.2}, f)

        # Write ~600 KiB JSONL file (larger than 256 KiB tail cap) with fresh records at the tail
        with open(ble_path, "w", encoding="utf-8") as f:
            old_line = json.dumps({"ts": wall_now - 3600.0, "mac": "aa:00:00:00:00:01", "rssi": -70}) + "\n"
            f.write(old_line * 9000)
            for idx, rssi in enumerate((-62.0, -68.0, -61.0, -69.0)):
                f.write(
                    json.dumps({"ts": wall_now - 1.0 + idx * 0.2, "mac": "aa:00:00:00:00:02", "rssi": rssi})
                    + "\n"
                )
        self.assertGreater(os.path.getsize(ble_path), wml.DEFAULT_MAX_SECONDARY_READ_BYTES)

        readings = [
            ({"rssi_dbm": -55.0, "bssid": "aa:bb:cc:dd:ee:01", "source": "wpa_supplicant"}, None)
        ] * 5

        tracemalloc.start()
        try:
            daemon, _, _, _ = self._make_daemon(
                td, readings, wall_now=wall_now, lte_state_file=lte_path, ble_state_file=ble_path
            )
            snap_before = tracemalloc.take_snapshot()
            for _ in range(5):
                doc = daemon.step()
            current_bytes, peak_bytes = tracemalloc.get_traced_memory()
            _ = snap_before
        finally:
            tracemalloc.stop()

        self.assertEqual(doc["radio_sources"]["lte"]["status"], "LIVE")
        self.assertEqual(doc["radio_sources"]["ble"]["status"], "LIVE")
        self.assertIsNotNone(doc["ble_variance"])
        # Peak traced allocation must stay well below 2 MB RAM overhead budget
        self.assertLess(peak_bytes, 2 * 1024 * 1024, msg=f"peak_bytes={peak_bytes}")
        self.assertLess(current_bytes, 2 * 1024 * 1024, msg=f"current_bytes={current_bytes}")


class TestPerBssidFreshnessAndPeakScoring(unittest.TestCase):
    def test_parse_bss_info_valid_zero_padded_tsf_hex_and_missing_fields(self):
        raw = (
            "id=0\n"
            "bssid=AA:BB:CC:DD:EE:01\n"
            "freq=5180\n"
            "level=-54\n"
            "tsf=0000000000123456\n"
            "age=2\n"
            "ssid=LabAP\n"
        )
        parsed = wml.parse_bss_info(raw)
        self.assertEqual(parsed["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(parsed["age"], 2.0)
        self.assertEqual(parsed["tsf"], 123456)

        # Zero boundary values (age=0, tsf=0) are valid and preserved
        parsed_zero = wml.parse_bss_info("bssid=aa:bb:cc:dd:ee:02\nage=0\ntsf=0000000000000000\n")
        self.assertEqual(parsed_zero["age"], 0.0)
        self.assertEqual(parsed_zero["tsf"], 0)

        # Hex TSF supported
        parsed_hex = wml.parse_bss_info("bssid=aa:bb:cc:dd:ee:03\ntsf=0x1000\nage=1.5\n")
        self.assertEqual(parsed_hex["tsf"], 4096)
        self.assertEqual(parsed_hex["age"], 1.5)

        # Fallback when prima omits age and tsf (never fabricates timestamps)
        parsed_prima = wml.parse_bss_info("bssid=aa:bb:cc:dd:ee:04\nfreq=2437\nlevel=-60\n")
        self.assertEqual(parsed_prima, {"bssid": "aa:bb:cc:dd:ee:04"})
        self.assertNotIn("age", parsed_prima)
        self.assertNotIn("tsf", parsed_prima)

        # Malformed/negative/non-finite fields omitted; error replies return empty dict
        parsed_bad = wml.parse_bss_info("bssid=aa:bb:cc:dd:ee:05\nage=-1\ntsf=-5\n")
        self.assertEqual(parsed_bad, {"bssid": "aa:bb:cc:dd:ee:05"})
        parsed_nan = wml.parse_bss_info("age=nan\ntsf=not_an_int\n")
        self.assertEqual(parsed_nan, {})
        for err_raw in ("", "FAIL\n", "UNKNOWN COMMAND\n", "ERR timeout\n"):
            self.assertEqual(wml.parse_bss_info(err_raw), {})

    def test_query_bss_over_unix_socket_and_invalid_bssid(self):
        td = tempfile.mkdtemp(prefix="mlab_bss_query_")
        self.addCleanup(shutil.rmtree, td, True)
        sock_path = os.path.join(td, "wlan0")

        def handle_cmd(cmd: str):
            if cmd == "BSS aa:bb:cc:dd:ee:01":
                return "bssid=aa:bb:cc:dd:ee:01\nage=1\ntsf=0000000000999000\n"
            return "FAIL\n"

        server = FakeWpaServer(sock_path, handle_cmd)
        server.start()
        self.addCleanup(server.close)

        client = wml.WpaSignalClient(sock_path=sock_path, timeout_s=0.2, client_dir=td)
        self.addCleanup(client.close)

        info, err = client.query_bss("AA:BB:CC:DD:EE:01")
        self.assertIsNone(err)
        self.assertEqual(info, {"bssid": "aa:bb:cc:dd:ee:01", "age": 1.0, "tsf": 999000})

        # Invalid or whitespace-injected BSSIDs rejected locally without sending to socket
        cmds_before = len(server.received_cmds)
        for bad in ("", "not-a-bssid", "aa:bb:cc:dd:ee:01\nSTATUS", "aa:bb:cc:dd:ee:01 EXTRA"):
            info_bad, err_bad = client.query_bss(bad)
            self.assertIsNone(info_bad)
            self.assertEqual(err_bad, "INVALID_BSSID")
        self.assertEqual(len(server.received_cmds), cmds_before)

    def test_rssi_sampler_limits_bss_queries_to_top_k_and_falls_back_on_missing_fields(self):
        td = tempfile.mkdtemp(prefix="mlab_bss_topk_")
        self.addCleanup(shutil.rmtree, td, True)
        sock_path = os.path.join(td, "wlan0")
        missing_proc = os.path.join(td, "no_proc_wireless")

        # 8 APs in SCAN_RESULTS (unsorted); default top_k=5 must query only top 5 strongest
        scan_lines = ["bssid / frequency / signal level / flags / ssid"]
        bssids_with_rssi = [
            ("aa:bb:cc:dd:ee:08", -82),
            ("aa:bb:cc:dd:ee:01", -48),
            ("aa:bb:cc:dd:ee:06", -74),
            ("aa:bb:cc:dd:ee:03", -58),
            ("aa:bb:cc:dd:ee:07", -79),
            ("aa:bb:cc:dd:ee:02", -52),
            ("aa:bb:cc:dd:ee:05", -66),
            ("aa:bb:cc:dd:ee:04", -62),
        ]
        for bssid, rssi in bssids_with_rssi:
            scan_lines.append(f"{bssid}\t5180\t{rssi}\t[WPA2-PSK-CCMP][ESS]\tAP")
        scan_payload = "\n".join(scan_lines) + "\n"

        def handle_cmd(cmd: str):
            if cmd == "SIGNAL_POLL":
                return "RSSI=-9999\nLINKSPEED=0\n"
            if cmd == "SCAN":
                return "OK\n"
            if cmd == "SCAN_RESULTS":
                return scan_payload
            if cmd.startswith("BSS "):
                bssid = cmd.split(" ", 1)[1]
                # Simulate prima omitting age/tsf on ee:05, FAIL on ee:04, full fields on ee:01..03
                if bssid == "aa:bb:cc:dd:ee:05":
                    return f"bssid={bssid}\nfreq=5180\nlevel=-66\n"
                if bssid == "aa:bb:cc:dd:ee:04":
                    return "FAIL\n"
                return f"bssid={bssid}\nage=1\ntsf=0000000000500000\n"
            return "FAIL\n"

        server = FakeWpaServer(sock_path, handle_cmd)
        server.start()
        self.addCleanup(server.close)

        clock = {"t": 10.0}
        client = wml.WpaSignalClient(sock_path=sock_path, timeout_s=0.2, client_dir=td)
        sampler = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=missing_proc,
            unassociated_scan_mode=True,
            scan_interval_s=5.0,
            monotonic_fn=lambda: clock["t"],
        )
        self.addCleanup(sampler.close)

        reading, err = sampler.sample()
        self.assertIsNone(err)
        self.assertIsNotNone(reading)
        self.assertTrue(reading["scan_fresh"])
        self.assertEqual(reading["scan_interval_s"], 5.0)
        self.assertEqual(len(reading["ambient_bssids"]), 8)

        bss_cmds = [c for c in server.received_cmds if c.startswith("BSS ")]
        self.assertEqual(len(bss_cmds), 5)
        self.assertEqual(
            bss_cmds,
            [
                "BSS aa:bb:cc:dd:ee:01",
                "BSS aa:bb:cc:dd:ee:02",
                "BSS aa:bb:cc:dd:ee:03",
                "BSS aa:bb:cc:dd:ee:04",
                "BSS aa:bb:cc:dd:ee:05",
            ],
        )

        by_bssid = {r["bssid"]: r for r in reading["ambient_bssids"]}
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:01"]["age"], 1.0)
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:01"]["tsf"], 500000)
        # Fallback rows must not have fabricated age/tsf
        self.assertNotIn("age", by_bssid["aa:bb:cc:dd:ee:04"])
        self.assertNotIn("tsf", by_bssid["aa:bb:cc:dd:ee:04"])
        self.assertNotIn("age", by_bssid["aa:bb:cc:dd:ee:05"])
        self.assertNotIn("tsf", by_bssid["aa:bb:cc:dd:ee:05"])
        # Non-top-K APs were never queried
        self.assertNotIn("age", by_bssid["aa:bb:cc:dd:ee:06"])
        self.assertNotIn("tsf", by_bssid["aa:bb:cc:dd:ee:06"])

        # Sub-interval poll must NOT issue additional BSS queries
        clock["t"] = 11.0
        reading2, err2 = sampler.sample()
        self.assertIsNone(err2)
        self.assertFalse(reading2["scan_fresh"])
        self.assertEqual(len([c for c in server.received_cmds if c.startswith("BSS ")]), 5)

    def test_detector_skips_high_age_and_unchanged_tsf_in_partial_scan(self):
        cfg = wml.DetectorConfig(
            window_s=60.0,
            short_window_s=10.0,
            ambient_short_window_s=20.0,
            ambient_warmup_samples=3,
            ambient_top_k=5,
            scan_interval_s=5.0,
            variance_threshold=1.5,
            z_threshold=2.5,
        )
        det = wml.MotionDetector(cfg)

        # 1. All-stale scan before any baseline -> STANDBY / STALE_SCAN_WITHOUT_BASELINE
        res_pre = det.update(
            5.0,
            {
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "scan_fresh": True,
                "scan_interval_s": 5.0,
                "ambient_bssids": [
                    {"bssid": "aa:00:00:00:00:01", "rssi_dbm": -55.0, "age": 12.0, "tsf": 1000},
                    {"bssid": "aa:00:00:00:00:02", "rssi_dbm": -60.0, "age": 9.0, "tsf": 2000},
                ],
            },
        )
        self.assertEqual(res_pre["state"], "STANDBY")
        self.assertEqual(res_pre["link_status"], "STANDBY")
        self.assertEqual(res_pre["reason"], "STALE_SCAN_WITHOUT_BASELINE")
        self.assertEqual(det._ambient_windows, {})

        # 2. Warm up 5 APs with fresh age <= 5.0 and advancing TSF -> STILL
        base_aps = [
            ("aa:00:00:00:00:01", -55.0),
            ("aa:00:00:00:00:02", -60.0),
            ("aa:00:00:00:00:03", -65.0),
            ("aa:00:00:00:00:04", -70.0),
            ("aa:00:00:00:00:05", -75.0),
        ]
        for idx in range(3):
            tsf_val = 100000 + idx * 5000000
            res = det.update(
                20.0 + idx * 5.0,
                {
                    "source": "scan_results",
                    "sensing_mode": "unassociated_scan",
                    "scan_fresh": True,
                    "scan_interval_s": 5.0,
                    "ambient_bssids": [
                        {"bssid": b, "rssi_dbm": r, "age": 1.0, "tsf": tsf_val}
                        for b, r in base_aps
                    ],
                },
            )
        self.assertEqual(res["state"], "STILL")
        self.assertTrue(res["warmup_complete"])
        last_tsf = 100000 + 2 * 5000000
        for b, _ in base_aps:
            self.assertEqual(len(det._ambient_windows[b]), 3)

        # 3. Partial scan: AP1 & AP2 are fresh and calm; AP3 (high age), AP4 (unchanged tsf),
        #    and AP5 (both) carry huge stale RSSI jumps that MUST be ignored.
        res_partial = det.update(
            35.0,
            {
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "scan_fresh": True,
                "scan_interval_s": 5.0,
                "ambient_bssids": [
                    {"bssid": "aa:00:00:00:00:01", "rssi_dbm": -55.0, "age": 1.0, "tsf": last_tsf + 5000000},
                    {"bssid": "aa:00:00:00:00:02", "rssi_dbm": -60.0, "age": 2.0, "tsf": last_tsf + 5000000},
                    {"bssid": "aa:00:00:00:00:03", "rssi_dbm": -40.0, "age": 8.0, "tsf": last_tsf + 5000000},
                    {"bssid": "aa:00:00:00:00:04", "rssi_dbm": -42.0, "age": 1.0, "tsf": last_tsf},
                    {"bssid": "aa:00:00:00:00:05", "rssi_dbm": -45.0, "age": 15.0, "tsf": last_tsf},
                ],
            },
        )
        self.assertEqual(res_partial["state"], "STILL")
        self.assertEqual(res_partial["variance"], 0.0)
        self.assertEqual(
            [v["bssid"] for v in res_partial["bssid_vectors"]],
            ["aa:00:00:00:00:01", "aa:00:00:00:00:02"],
        )
        # Fresh APs advanced to 4 samples; stale APs remained at 3 samples
        self.assertEqual(len(det._ambient_windows["aa:00:00:00:00:01"]), 4)
        self.assertEqual(len(det._ambient_windows["aa:00:00:00:00:02"]), 4)
        self.assertEqual(len(det._ambient_windows["aa:00:00:00:00:03"]), 3)
        self.assertEqual(len(det._ambient_windows["aa:00:00:00:00:04"]), 3)
        self.assertEqual(len(det._ambient_windows["aa:00:00:00:00:05"]), 3)

        # 4. All-stale scan after warmup holds prior STILL state without ingesting stale samples
        res_all_stale = det.update(
            40.0,
            {
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "scan_fresh": True,
                "scan_interval_s": 5.0,
                "ambient_bssids": [
                    {"bssid": b, "rssi_dbm": -35.0, "age": 11.0, "tsf": last_tsf}
                    for b, _ in base_aps
                ],
            },
        )
        self.assertEqual(res_all_stale["state"], "STILL")
        self.assertFalse(res_all_stale["state_changed"])
        self.assertEqual(len(det._ambient_windows["aa:00:00:00:00:01"]), 4)

    def test_peak_scoring_detects_localized_1_of_5_ap_motion_without_dilution(self):
        cfg = wml.DetectorConfig(
            window_s=60.0,
            short_window_s=10.0,
            ambient_short_window_s=20.0,
            ambient_warmup_samples=3,
            ambient_top_k=5,
            scan_interval_s=5.0,
            variance_threshold=1.5,
            z_threshold=2.5,
        )
        det = wml.MotionDetector(cfg)

        base_aps = [
            ("aa:11:00:00:00:01", -55.0),
            ("aa:11:00:00:00:02", -60.0),
            ("aa:11:00:00:00:03", -65.0),
            ("aa:11:00:00:00:04", -70.0),
            ("aa:11:00:00:00:05", -75.0),
        ]
        # 3 stationary warmup scans across all 5 APs
        for idx in range(3):
            res = det.update(
                10.0 + idx * 5.0,
                {
                    "source": "scan_results",
                    "sensing_mode": "unassociated_scan",
                    "scan_fresh": True,
                    "scan_interval_s": 5.0,
                    "ambient_bssids": [
                        {"bssid": b, "rssi_dbm": r, "age": 1.0, "tsf": 1000 + idx * 5000000}
                        for b, r in base_aps
                    ],
                },
            )
        self.assertEqual(res["state"], "STILL")

        # 4th scan: only AP1 moves (-55 -> -60.164 -> sample var = 6.6667 dB^2 over 4 samples);
        # AP2..AP5 remain completely stationary (0.0 dB^2).
        # Old 5-AP average diluted 6.6667 / 5 = 1.3333 (< 1.5, STILL); peak scoring keeps 6.6667 -> MOTION.
        perturbed_aps = [
            ("aa:11:00:00:00:01", -60.164),
            ("aa:11:00:00:00:02", -60.0),
            ("aa:11:00:00:00:03", -65.0),
            ("aa:11:00:00:00:04", -70.0),
            ("aa:11:00:00:00:05", -75.0),
        ]
        res_motion = det.update(
            25.0,
            {
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "scan_fresh": True,
                "scan_interval_s": 5.0,
                "ambient_bssids": [
                    {"bssid": b, "rssi_dbm": r, "age": 1.0, "tsf": 1000 + 3 * 5000000}
                    for b, r in perturbed_aps
                ],
            },
        )
        self.assertEqual(res_motion["state"], "MOTION")
        self.assertEqual(res_motion["reason"], "VARIANCE_EXCEEDED")
        self.assertGreater(res_motion["variance"], 6.0)

    def test_end_to_end_daemon_bss_freshness_and_prima_fallback(self):
        # Part A: BSS provides age/tsf -> stale rows skipped, fresh localized motion triggers MOTION
        td = tempfile.mkdtemp(prefix="mlab_bss_e2e_")
        self.addCleanup(shutil.rmtree, td, True)
        sock_path = os.path.join(td, "wlan0")
        missing_proc = os.path.join(td, "no_proc_wireless")
        state_file = os.path.join(td, "wifi_motion_state.json")
        events_file = os.path.join(td, "wifi_motion_events.jsonl")

        aps = [
            "aa:22:00:00:00:01",
            "aa:22:00:00:00:02",
            "aa:22:00:00:00:03",
            "aa:22:00:00:00:04",
            "aa:22:00:00:00:05",
        ]
        # Each frame: (rssis_dict, bss_meta_dict)
        frames = [
            ({a: -55 - i * 4 for i, a in enumerate(aps)}, {a: (1, 1000000) for a in aps}),
            ({a: -55 - i * 4 for i, a in enumerate(aps)}, {a: (1, 6000000) for a in aps}),
            ({a: -55 - i * 4 for i, a in enumerate(aps)}, {a: (1, 11000000) for a in aps}),
            # Frame 3: All 5 APs stale (unchanged tsf=11000000, high age) with fake huge RSSI swings
            ({a: -35 for a in aps}, {a: (12, 11000000) for a in aps}),
            # Frame 4: Partial refresh (only AP1 & AP2 fresh; AP1 has localized -61 dBm perturbation)
            (
                {
                    aps[0]: -61,
                    aps[1]: -59,
                    aps[2]: -63,
                    aps[3]: -67,
                    aps[4]: -71,
                },
                {
                    aps[0]: (1, 16000000),
                    aps[1]: (1, 16000000),
                    aps[2]: (17, 11000000),
                    aps[3]: (17, 11000000),
                    aps[4]: (17, 11000000),
                },
            ),
        ]
        frame_idx = {"i": 0}

        def handle_cmd(cmd: str):
            idx = min(frame_idx["i"], len(frames) - 1)
            rssis, meta = frames[idx]
            if cmd == "SIGNAL_POLL":
                return "RSSI=-9999\nLINKSPEED=0\n"
            if cmd == "SCAN":
                return "OK\n"
            if cmd == "SCAN_RESULTS":
                lines = ["bssid / frequency / signal level / flags / ssid"]
                for a in aps:
                    lines.append(f"{a}\t5180\t{rssis[a]}\t[WPA2-PSK-CCMP][ESS]\tAP")
                return "\n".join(lines) + "\n"
            if cmd.startswith("BSS "):
                bssid = cmd.split(" ", 1)[1]
                if bssid in meta:
                    age_v, tsf_v = meta[bssid]
                    return f"bssid={bssid}\nage={age_v}\ntsf={tsf_v:016d}\n"
            return "FAIL\n"

        server = FakeWpaServer(sock_path, handle_cmd)
        server.start()
        self.addCleanup(server.close)

        clock = {"t": 100.0}
        client = wml.WpaSignalClient(sock_path=sock_path, timeout_s=0.2, client_dir=td)
        sampler = wml.RssiSampler(
            wpa_client=client,
            proc_wireless_path=missing_proc,
            unassociated_scan_mode=True,
            scan_interval_s=5.0,
            monotonic_fn=lambda: clock["t"],
            ambient_top_k=5,
        )
        detector = wml.MotionDetector(
            wml.DetectorConfig(
                ambient_warmup_samples=3,
                ambient_short_window_s=25.0,
                ambient_top_k=5,
                scan_interval_s=5.0,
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

        for i in range(3):
            frame_idx["i"] = i
            doc = daemon.step()
            clock["t"] += 5.0
        self.assertEqual(doc["state"], "STILL")

        # Frame 3: all stale -> stays STILL
        frame_idx["i"] = 3
        doc_stale = daemon.step()
        self.assertEqual(doc_stale["state"], "STILL")
        clock["t"] += 5.0

        # Frame 4: partial fresh refresh with localized motion on AP1 -> MOTION
        frame_idx["i"] = 4
        doc_motion = daemon.step()
        self.assertEqual(doc_motion["state"], "MOTION")
        self.assertEqual(
            [v["bssid"] for v in doc_motion["bssid_vectors"]],
            [aps[1], aps[0]],
        )

        # Part B: Fallback path when BSS omits age and tsf (prima 3.18.140)
        td_fb = tempfile.mkdtemp(prefix="mlab_bss_fb_")
        self.addCleanup(shutil.rmtree, td_fb, True)
        sock_fb = os.path.join(td_fb, "wlan0")
        fb_step = {"i": 0}

        def handle_prima_fallback(cmd: str):
            if cmd == "SIGNAL_POLL":
                return "RSSI=-9999\nLINKSPEED=0\n"
            if cmd == "SCAN":
                return "OK\n"
            if cmd == "SCAN_RESULTS":
                r0 = -62 if fb_step["i"] >= 3 else -55
                lines = [
                    "bssid / frequency / signal level / flags / ssid",
                    f"{aps[0]}\t5180\t{r0}\t[WPA2-PSK-CCMP][ESS]\tAP1",
                    f"{aps[1]}\t5180\t-60\t[WPA2-PSK-CCMP][ESS]\tAP2",
                    f"{aps[2]}\t5180\t-65\t[WPA2-PSK-CCMP][ESS]\tAP3",
                    f"{aps[3]}\t5180\t-70\t[WPA2-PSK-CCMP][ESS]\tAP4",
                    f"{aps[4]}\t5180\t-75\t[WPA2-PSK-CCMP][ESS]\tAP5",
                ]
                return "\n".join(lines) + "\n"
            if cmd.startswith("BSS "):
                bssid = cmd.split(" ", 1)[1]
                # No age or tsf lines at all
                return f"bssid={bssid}\nfreq=5180\nlevel=-60\n"
            return "FAIL\n"

        srv_fb = FakeWpaServer(sock_fb, handle_prima_fallback)
        srv_fb.start()
        self.addCleanup(srv_fb.close)

        clock_fb = {"t": 200.0}
        client_fb = wml.WpaSignalClient(sock_path=sock_fb, timeout_s=0.2, client_dir=td_fb)
        sampler_fb = wml.RssiSampler(
            wpa_client=client_fb,
            proc_wireless_path=missing_proc,
            unassociated_scan_mode=True,
            scan_interval_s=5.0,
            monotonic_fn=lambda: clock_fb["t"],
            ambient_top_k=5,
        )
        det_fb = wml.MotionDetector(
            wml.DetectorConfig(
                ambient_warmup_samples=3,
                ambient_short_window_s=25.0,
                ambient_top_k=5,
                scan_interval_s=5.0,
            )
        )
        daemon_fb = wml.WifiMotionLabDaemon(
            sampler=sampler_fb,
            detector=det_fb,
            state_path=os.path.join(td_fb, "state.json"),
            events_writer=wml.RotatingJsonlWriter(os.path.join(td_fb, "events.jsonl"), max_total_bytes=16384),
            poll_hz=2.0,
            monotonic_fn=lambda: clock_fb["t"],
        )
        self.addCleanup(sampler_fb.close)

        for i in range(3):
            fb_step["i"] = i
            doc_fb = daemon_fb.step()
            clock_fb["t"] += 5.0
        self.assertEqual(doc_fb["state"], "STILL")
        self.assertEqual(len(doc_fb["bssid_vectors"]), 5)

        fb_step["i"] = 3
        doc_fb_motion = daemon_fb.step()
        self.assertEqual(doc_fb_motion["state"], "MOTION")


if __name__ == "__main__":
    unittest.main()
