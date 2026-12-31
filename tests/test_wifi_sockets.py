"""Unit and integration tests for shared WPA Unix socket liveness probing.

Covers:
- Pure ``is_unix_socket()`` vs live ``is_live_unix_socket()`` probing (zero-write,
  no temporary socket files created on disk).
- ``resolve_wpa_socket()`` stale-first, live-first, all-stale, explicit override,
  and custom verifier behavior.
- ``verify_socks_available()``, ``WpaSignalClient`` (including mid-session
  staleness retry refresh), ``LiveWpaSampler``, ``rf_collector.wpa()``, and
  ``wifi_phy_probe.WpaCtrlSession`` / ``run_probe_cycle()``.
"""

from __future__ import annotations

import os
import shutil
import socket
import tempfile
import threading
import unittest
from unittest import mock

import deck.rf_collector as rf_collector
from deck.lab import wifi_motion_lab as wml
from deck.lab import wifi_phy_probe
from deck.lab import wifi_sockets
from deck.lab.rfmap.live_wpa import LiveWpaSampler


def _create_stale_unix_socket(path: str) -> str:
    """Create a real AF_UNIX SOCK_DGRAM socket file and close it without unlinking."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        sock.bind(path)
    finally:
        sock.close()
    return path


class _FakeWpaDgramServer:
    """Minimal real AF_UNIX SOCK_DGRAM wpa_supplicant test server."""

    def __init__(self, sock_path: str, handler):
        self.sock_path = sock_path
        self.handler = handler
        self.received_cmds = []
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self._sock.bind(sock_path)
        self._sock.settimeout(0.05)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                data, peer = self._sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            cmd = data.decode("utf-8", "replace").strip()
            self.received_cmds.append(cmd)
            reply = self.handler(cmd)
            if reply is not None and peer:
                try:
                    self._sock.sendto(reply.encode("utf-8"), peer)
                except OSError:
                    pass

    def close(self, unlink: bool = True) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)
        if unlink:
            try:
                os.unlink(self.sock_path)
            except OSError:
                pass


class TestWifiSocketsLiveness(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.mkdtemp(prefix="wpa_liveness_")
        self.addCleanup(shutil.rmtree, self.td, True)

    def test_is_unix_socket_vs_is_live_unix_socket_and_zero_disk_writes(self) -> None:
        stale_sock = _create_stale_unix_socket(os.path.join(self.td, "stale_wlan0"))
        live_sock = os.path.join(self.td, "live_wlan0")
        regular_file = os.path.join(self.td, "plain.txt")
        missing_path = os.path.join(self.td, "missing_wlan0")
        with open(regular_file, "w", encoding="utf-8") as fh:
            fh.write("not a socket")

        srv = _FakeWpaDgramServer(live_sock, lambda _cmd: "OK\n")
        srv.start()
        self.addCleanup(srv.close)

        # Pure stat.S_ISSOCK check remains True for stale socket
        self.assertTrue(wifi_sockets.is_unix_socket(stale_sock))
        self.assertTrue(wifi_sockets.is_unix_socket(live_sock))
        self.assertFalse(wifi_sockets.is_unix_socket(regular_file))
        self.assertFalse(wifi_sockets.is_unix_socket(missing_path))
        self.assertFalse(wifi_sockets.is_unix_socket(""))

        # Liveness probe rejects stale socket, regular file, missing path, and empty path
        before_entries = sorted(os.listdir(self.td))
        self.assertFalse(wifi_sockets.is_live_unix_socket(stale_sock))
        self.assertTrue(wifi_sockets.is_live_unix_socket(live_sock))
        self.assertFalse(wifi_sockets.is_live_unix_socket(regular_file))
        self.assertFalse(wifi_sockets.is_live_unix_socket(missing_path))
        self.assertFalse(wifi_sockets.is_live_unix_socket(""))
        after_entries = sorted(os.listdir(self.td))

        # Zero temporary client socket files created during liveness probing
        self.assertEqual(before_entries, after_entries)

    def test_resolve_wpa_socket_stale_first_live_first_all_stale_and_override(self) -> None:
        stale0 = _create_stale_unix_socket(os.path.join(self.td, "stale0"))
        stale1 = _create_stale_unix_socket(os.path.join(self.td, "stale1"))
        live0 = os.path.join(self.td, "live0")
        live1 = os.path.join(self.td, "live1")

        srv0 = _FakeWpaDgramServer(live0, lambda _cmd: "OK\n")
        srv1 = _FakeWpaDgramServer(live1, lambda _cmd: "OK\n")
        srv0.start()
        srv1.start()
        self.addCleanup(srv0.close)
        self.addCleanup(srv1.close)

        # Stale at index 0, live at index 1 -> returns index 1
        self.assertEqual(
            wifi_sockets.resolve_wpa_socket(candidates=(stale0, live1)),
            live1,
        )
        # Live at index 0, stale at index 1 -> returns index 0
        self.assertEqual(
            wifi_sockets.resolve_wpa_socket(candidates=(live0, stale1)),
            live0,
        )
        # All stale -> returns None
        self.assertIsNone(
            wifi_sockets.resolve_wpa_socket(candidates=(stale0, stale1))
        )
        # Explicit stale sock_path -> strict single-path override, no fallback
        self.assertIsNone(
            wifi_sockets.resolve_wpa_socket(sock_path=stale0, candidates=(live0, live1))
        )
        # Custom verifier (e.g. pure is_unix_socket) is still honored
        self.assertEqual(
            wifi_sockets.resolve_wpa_socket(
                candidates=(stale0, live1),
                verifier=wifi_sockets.is_unix_socket,
            ),
            stale0,
        )

    def test_verify_socks_available_uses_liveness_predicate(self) -> None:
        stale = _create_stale_unix_socket(os.path.join(self.td, "stale_vendor"))
        live = os.path.join(self.td, "live_misc")
        srv = _FakeWpaDgramServer(live, lambda _cmd: "OK\n")
        srv.start()
        self.addCleanup(srv.close)

        self.assertFalse(wml.verify_socks_available(sock_path=stale))
        self.assertFalse(wml.verify_socks_available(candidates=(stale,)))
        self.assertTrue(wml.verify_socks_available(candidates=(stale, live)))
        self.assertTrue(wml.verify_socks_available(sock_path=live))


class TestWpaConsumersStaleSocketFallback(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.mkdtemp(prefix="wpa_consumers_")
        self.addCleanup(shutil.rmtree, self.td, True)

    @staticmethod
    def _signal_handler(rssi: int, bssid: str):
        def _handle(cmd: str):
            if cmd == "SIGNAL_POLL":
                return f"RSSI={rssi}\nLINKSPEED=86\nNOISE=-92\nFREQUENCY=5180\n"
            if cmd == "STATUS":
                return f"bssid={bssid}\nwpa_state=COMPLETED\n"
            if cmd == "SCAN":
                return "OK\n"
            if cmd == "SCAN_RESULTS":
                return (
                    "bssid / frequency / signal level / flags / ssid\n"
                    f"{bssid}\t5180\t{rssi}\t[WPA2-PSK-CCMP][ESS]\tFallbackAP\n"
                )
            return "OK\n"

        return _handle

    def test_wpa_signal_client_stale_first_returns_live_rssi_and_bssid(self) -> None:
        stale_vendor = _create_stale_unix_socket(os.path.join(self.td, "vendor_wlan0"))
        live_misc = os.path.join(self.td, "misc_wlan0")
        srv = _FakeWpaDgramServer(live_misc, self._signal_handler(-52, "aa:bb:cc:dd:ee:02"))
        srv.start()
        self.addCleanup(srv.close)

        client = wml.WpaSignalClient(
            sock_path=None,
            timeout_s=0.3,
            client_dir=self.td,
            sock_candidates=(stale_vendor, live_misc),
        )
        self.addCleanup(client.close)

        reading, err = client.query_signal_poll()
        self.assertIsNone(err)
        self.assertIsNotNone(reading)
        self.assertEqual(client.resolved_sock_path, live_misc)
        self.assertEqual(reading["rssi_dbm"], -52.0)
        self.assertEqual(reading["bssid"], "aa:bb:cc:dd:ee:02")
        self.assertEqual(reading["wpa_state"], "COMPLETED")

    def test_wpa_signal_client_live_first_uses_primary_candidate(self) -> None:
        live_vendor = os.path.join(self.td, "vendor_wlan0")
        stale_misc = _create_stale_unix_socket(os.path.join(self.td, "misc_wlan0"))
        srv = _FakeWpaDgramServer(live_vendor, self._signal_handler(-47, "aa:bb:cc:dd:ee:01"))
        srv.start()
        self.addCleanup(srv.close)

        client = wml.WpaSignalClient(
            sock_path=None,
            timeout_s=0.3,
            client_dir=self.td,
            sock_candidates=(live_vendor, stale_misc),
        )
        self.addCleanup(client.close)

        reading, err = client.query_signal_poll()
        self.assertIsNone(err)
        self.assertEqual(client.resolved_sock_path, live_vendor)
        self.assertEqual(reading["rssi_dbm"], -47.0)
        self.assertEqual(reading["bssid"], "aa:bb:cc:dd:ee:01")

    def test_wpa_signal_client_mid_session_staleness_refreshes_target_on_retry(self) -> None:
        vendor_sock = os.path.join(self.td, "vendor_wlan0")
        misc_sock = os.path.join(self.td, "misc_wlan0")
        vendor_srv = _FakeWpaDgramServer(vendor_sock, self._signal_handler(-49, "aa:bb:cc:dd:ee:11"))
        misc_srv = _FakeWpaDgramServer(misc_sock, self._signal_handler(-55, "aa:bb:cc:dd:ee:22"))
        vendor_srv.start()
        misc_srv.start()
        self.addCleanup(vendor_srv.close, True)
        self.addCleanup(misc_srv.close, True)

        client = wml.WpaSignalClient(
            sock_path=None,
            timeout_s=0.3,
            client_dir=self.td,
            sock_candidates=(vendor_sock, misc_sock),
        )
        self.addCleanup(client.close)

        # Initial poll connects to candidate 0 (vendor_sock)
        reading1, err1 = client.query_signal_poll()
        self.assertIsNone(err1)
        self.assertEqual(client.resolved_sock_path, vendor_sock)
        self.assertEqual(reading1["rssi_dbm"], -49.0)

        # Simulate candidate 0 going stale AFTER initial _resolve_active_sock() in
        # _send_command() so attempt 0 hits OSError (ConnectionRefusedError) on sendall
        # and attempt 1 must re-resolve target_sock to candidate 1 (misc_sock).
        orig_resolve = client._resolve_active_sock
        triggered = {"done": False}

        def resolve_then_kill_vendor():
            res = orig_resolve()
            if not triggered["done"] and res == vendor_sock:
                triggered["done"] = True
                # Close server socket WITHOUT unlinking -> stale S_ISSOCK remains on disk
                vendor_srv.close(unlink=False)
            return res

        with mock.patch.object(client, "_resolve_active_sock", side_effect=resolve_then_kill_vendor):
            reading2, err2 = client.query_signal_poll()

        self.assertTrue(triggered["done"])
        self.assertIsNone(err2)
        self.assertIsNotNone(reading2)
        self.assertTrue(wifi_sockets.is_unix_socket(vendor_sock))
        self.assertFalse(wifi_sockets.is_live_unix_socket(vendor_sock))
        self.assertEqual(client.resolved_sock_path, misc_sock)
        self.assertEqual(reading2["rssi_dbm"], -55.0)
        self.assertEqual(reading2["bssid"], "aa:bb:cc:dd:ee:22")

    def test_wpa_signal_client_all_stale_reports_standby_without_mocking(self) -> None:
        stale0 = _create_stale_unix_socket(os.path.join(self.td, "stale0"))
        stale1 = _create_stale_unix_socket(os.path.join(self.td, "stale1"))
        proc_file = os.path.join(self.td, "wireless")
        with open(proc_file, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000    0.    0.  -256  0 0 0 0 0 0\n")

        client = wml.WpaSignalClient(
            sock_path=None,
            timeout_s=0.2,
            client_dir=self.td,
            sock_candidates=(stale0, stale1),
        )
        sampler = wml.RssiSampler(wpa_client=client, proc_wireless_path=proc_file, iface="wlan0")
        detector = wml.MotionDetector()
        self.addCleanup(sampler.close)

        reading, err = sampler.sample()
        self.assertIsNone(reading)
        self.assertEqual(err, "WPA_SOCKET_MOUNT_MISSING")

        res = detector.update(1.0, reading, error_reason=err)
        self.assertEqual(res["state"], "STANDBY")
        self.assertEqual(res["reason"], "WPA_SOCKET_MOUNT_MISSING")
        self.assertIsNone(res["rssi_dbm"])

    def test_live_wpa_sampler_falls_back_from_stale_to_live_and_standby_on_all_stale(self) -> None:
        stale_vendor = _create_stale_unix_socket(os.path.join(self.td, "vendor_wlan0"))
        live_misc = os.path.join(self.td, "misc_wlan0")
        srv = _FakeWpaDgramServer(live_misc, self._signal_handler(-58, "aa:bb:cc:dd:ee:33"))
        srv.start()
        self.addCleanup(srv.close)

        client = wml.WpaSignalClient(
            sock_path=None,
            timeout_s=0.3,
            client_dir=self.td,
            sock_candidates=(stale_vendor, live_misc),
        )
        with LiveWpaSampler(
            client=client,
            min_scan_interval_s=0.0,
            scan_settle_s=0.0,
            monotonic_fn=lambda: 100.0,
            time_fn=lambda: 1700000000.0,
            sleep_fn=lambda _s: None,
        ) as sampler:
            obs, ts = sampler.sample_observations()
            self.assertIsNone(sampler.last_error)
            self.assertIsNotNone(obs)
            self.assertEqual(ts, 1700000000.0)
            self.assertIn("aa:bb:cc:dd:ee:33", obs)
            self.assertEqual(obs["aa:bb:cc:dd:ee:33"]["rssi_dbm"], -58.0)

        # All-stale -> fatal WPA_SOCKET_MOUNT_MISSING -> None observations (STANDBY)
        stale_misc = _create_stale_unix_socket(os.path.join(self.td, "stale_misc"))
        dead_client = wml.WpaSignalClient(
            sock_path=None,
            timeout_s=0.2,
            client_dir=self.td,
            sock_candidates=(stale_vendor, stale_misc),
        )
        with LiveWpaSampler(
            client=dead_client,
            min_scan_interval_s=0.0,
            scan_settle_s=0.0,
            monotonic_fn=lambda: 100.0,
            time_fn=lambda: 1700000000.0,
            sleep_fn=lambda _s: None,
        ) as sampler:
            obs, ts = sampler.sample_observations()
            self.assertIsNone(obs)
            self.assertIsNone(ts)
            self.assertEqual(sampler.last_error, "WPA_SOCKET_MOUNT_MISSING")

    def test_rf_collector_wpa_skips_stale_candidate_and_uses_live_fallback(self) -> None:
        stale_vendor = _create_stale_unix_socket(os.path.join(self.td, "vendor_wlan0"))
        live_misc = os.path.join(self.td, "misc_wlan0")
        srv = _FakeWpaDgramServer(live_misc, self._signal_handler(-51, "aa:bb:cc:dd:ee:44"))
        srv.start()
        self.addCleanup(srv.close)

        with mock.patch.object(rf_collector, "SOCK_CANDIDATES", (stale_vendor, live_misc)):
            reply = rf_collector.wpa("SCAN_RESULTS")
        self.assertIn("aa:bb:cc:dd:ee:44", reply)
        self.assertIn("-51", reply)
        self.assertFalse(reply.startswith("ERR"))

        # All-stale -> explicit ERR no wpa socket
        stale_misc = _create_stale_unix_socket(os.path.join(self.td, "stale_misc"))
        with mock.patch.object(rf_collector, "SOCK_CANDIDATES", (stale_vendor, stale_misc)):
            err_reply = rf_collector.wpa("SCAN_RESULTS")
        self.assertEqual(err_reply, "ERR no wpa socket")

    def test_wifi_phy_probe_session_and_cycle_skip_stale_candidate(self) -> None:
        stale_vendor = _create_stale_unix_socket(os.path.join(self.td, "vendor_wlan0"))
        live_misc = os.path.join(self.td, "misc_wlan0")
        srv = _FakeWpaDgramServer(live_misc, self._signal_handler(-54, "aa:bb:cc:dd:ee:55"))
        srv.start()
        self.addCleanup(srv.close)

        with wifi_phy_probe.WpaCtrlSession(
            sock_path=None,
            timeout=0.3,
            candidates=(stale_vendor, live_misc),
        ) as session:
            self.assertEqual(session.resolved_sock, live_misc)
            status, raw = session.cmd("SIGNAL_POLL")
            self.assertEqual(status, "OK")
            self.assertIn("RSSI=-54", raw)

        cycle = wifi_phy_probe.probe_once(
            sock_path=None,
            timeout=0.3,
            candidates=(stale_vendor, live_misc),
            jsonl_path=os.path.join(self.td, "phy_events.jsonl"),
        )
        self.assertEqual(cycle["status"], "LIVE")
        self.assertEqual(cycle["sock_path"], live_misc)
        self.assertEqual(cycle["signal_poll"]["rssi"], -54)

        # All-stale -> STANDBY with WPA_SOCKET_MOUNT_MISSING
        stale_misc = _create_stale_unix_socket(os.path.join(self.td, "stale_misc"))
        cycle_stale = wifi_phy_probe.probe_once(
            sock_path=None,
            timeout=0.3,
            candidates=(stale_vendor, stale_misc),
            jsonl_path=os.path.join(self.td, "phy_events_stale.jsonl"),
        )
        self.assertEqual(cycle_stale["status"], "STANDBY")
        self.assertEqual(cycle_stale["reason"], "WPA_SOCKET_MOUNT_MISSING")
        self.assertIsNone(cycle_stale["sock_path"])


if __name__ == "__main__":
    unittest.main()
