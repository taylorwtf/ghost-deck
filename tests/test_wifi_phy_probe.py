#!/usr/bin/env python3
"""Offline unit tests for deck/lab/wifi_phy_probe.py."""

import json
import os
import socket
import sys
import tempfile
import threading
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAB_DIR = os.path.join(REPO_ROOT, "deck", "lab")
if LAB_DIR not in sys.path:
    sys.path.insert(0, LAB_DIR)

import wifi_phy_probe


def _make_tlv(tag, payload):
    return bytes([tag, len(payload)]) + payload


class _FakeWpaServer:
    """Minimal local AF_UNIX SOCK_DGRAM wpa_supplicant responder for offline tests."""

    def __init__(self, sock_path, responses):
        self.sock_path = sock_path
        self.responses = responses
        self._stop = threading.Event()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.bind(sock_path)
        self.sock.settimeout(0.1)
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self.thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            cmd = data.decode("utf-8", "replace").strip()
            reply = self.responses.get(cmd, "FAIL\n")
            if reply is not None:
                self.sock.sendto(reply.encode("utf-8"), addr)

    def stop(self):
        self._stop.set()
        self.thread.join(timeout=2)
        try:
            self.sock.close()
        except OSError:
            pass
        try:
            os.unlink(self.sock_path)
        except OSError:
            pass


class TestWifiPhyProbeParsers(unittest.TestCase):
    def test_parse_signal_poll_full_and_partial(self):
        full = wifi_phy_probe.parse_signal_poll(
            "RSSI=-52\nLINKSPEED=433\nNOISE=-95\nFREQUENCY=5180\nWIDTH=80 MHz\nSNR=43\n"
        )
        self.assertEqual(full["status"], "LIVE")
        self.assertEqual(full["rssi"], -52)
        self.assertEqual(full["noise"], -95)
        self.assertEqual(full["snr"], 43)
        self.assertEqual(full["freq"], 5180)
        self.assertEqual(full["linkspeed"], 433)
        self.assertEqual(full["width"], "80 MHz")

        partial = wifi_phy_probe.parse_signal_poll("RSSI=-60\nFREQUENCY=2437\n")
        self.assertEqual(partial["status"], "LIVE")
        self.assertEqual(partial["rssi"], -60)
        self.assertIsNone(partial["noise"])
        self.assertIsNone(partial["snr"])
        self.assertIsNone(partial["width"])

        failed = wifi_phy_probe.parse_signal_poll("FAIL\n")
        self.assertEqual(failed["status"], "STANDBY")
        self.assertIsNone(failed["rssi"])

    def test_parse_ies_width_and_ftm_bits(self):
        # HT Operation (tag 61): 22 bytes, byte[1] = 0x04 -> 40 MHz
        ht_40 = _make_tlv(61, bytes([36, 0x04]) + bytes(20))
        # VHT Operation (tag 192): byte[0] = 1 -> 80 MHz
        vht_80 = _make_tlv(192, bytes([1, 42, 0, 0, 0]))
        # Extended Capabilities (tag 127): 9 bytes, byte[8] = 0x40 (FTM responder only)
        ext_cap_resp = _make_tlv(127, bytes(8) + bytes([0x40]))

        parsed = wifi_phy_probe.parse_ies((ht_40 + vht_80 + ext_cap_resp).hex())
        self.assertEqual(parsed["width"], "80 MHz")
        self.assertIs(parsed["ftm_responder"], True)
        self.assertIs(parsed["ftm_initiator"], False)

        # HT 20 MHz only, no Extended Capabilities
        ht_20 = _make_tlv(61, bytes([6, 0x00]) + bytes(20))
        parsed_ht = wifi_phy_probe.parse_ies(ht_20.hex())
        self.assertEqual(parsed_ht["width"], "20 MHz")
        self.assertIsNone(parsed_ht["ftm_responder"])
        self.assertIsNone(parsed_ht["ftm_initiator"])

        # Malformed hex returns all None
        bad = wifi_phy_probe.parse_ies("zzzz-not-hex")
        self.assertEqual(bad, {"width": None, "ftm_responder": None, "ftm_initiator": None})

    def test_parse_ies_vht_channel_widths(self):
        ht_40 = _make_tlv(61, bytes([36, 0x04]) + bytes(20))
        ht_20 = _make_tlv(61, bytes([36, 0x00]) + bytes(20))

        # IEEE 802.11-2016/2020 Table 9-274 (cw == 1)
        vht_80 = _make_tlv(192, bytes([1, 42, 0, 0, 0]))
        self.assertEqual(wifi_phy_probe.parse_ies(vht_80.hex())["width"], "80 MHz")

        # 160 MHz: abs(ccfs1 - ccfs0) == 8 (both directions)
        vht_160_up = _make_tlv(192, bytes([1, 42, 50, 0, 0]))
        vht_160_down = _make_tlv(192, bytes([1, 58, 50, 0, 0]))
        self.assertEqual(wifi_phy_probe.parse_ies(vht_160_up.hex())["width"], "160 MHz")
        self.assertEqual(wifi_phy_probe.parse_ies(vht_160_down.hex())["width"], "160 MHz")

        # 80+80 MHz: abs(ccfs1 - ccfs0) > 16 (both directions)
        vht_80p80_up = _make_tlv(192, bytes([1, 42, 155, 0, 0]))
        vht_80p80_down = _make_tlv(192, bytes([1, 155, 42, 0, 0]))
        self.assertEqual(wifi_phy_probe.parse_ies(vht_80p80_up.hex())["width"], "80+80 MHz")
        self.assertEqual(wifi_phy_probe.parse_ies(vht_80p80_down.hex())["width"], "80+80 MHz")

        # cw == 1 with unrecognized nonzero ccfs1 delta falls back to 80 MHz
        vht_unknown_delta_16 = _make_tlv(192, bytes([1, 42, 58, 0, 0]))
        vht_unknown_delta_4 = _make_tlv(192, bytes([1, 42, 46, 0, 0]))
        self.assertEqual(wifi_phy_probe.parse_ies(vht_unknown_delta_16.hex())["width"], "80 MHz")
        self.assertEqual(wifi_phy_probe.parse_ies(vht_unknown_delta_4.hex())["width"], "80 MHz")

        # cw == 0 defers to HT Operation IE width (or None if absent)
        vht_cw0 = _make_tlv(192, bytes([0, 36, 0, 0, 0]))
        self.assertEqual(wifi_phy_probe.parse_ies((ht_20 + vht_cw0).hex())["width"], "20 MHz")
        self.assertEqual(wifi_phy_probe.parse_ies((ht_40 + vht_cw0).hex())["width"], "40 MHz")
        self.assertIsNone(wifi_phy_probe.parse_ies(vht_cw0.hex())["width"])

        # Legacy 802.11ac cw == 2 (160 MHz) and cw == 3 (80+80 MHz)
        vht_legacy_160 = _make_tlv(192, bytes([2, 50, 0, 0, 0]))
        vht_legacy_80p80 = _make_tlv(192, bytes([3, 42, 155, 0, 0]))
        self.assertEqual(wifi_phy_probe.parse_ies(vht_legacy_160.hex())["width"], "160 MHz")
        self.assertEqual(wifi_phy_probe.parse_ies(vht_legacy_80p80.hex())["width"], "80+80 MHz")

        # Truncated VHT Operation IEs (< 3 bytes) are ignored without error
        for payload in (b"", bytes([1]), bytes([1, 42]), bytes([2, 50])):
            trunc_vht = _make_tlv(192, payload)
            self.assertIsNone(wifi_phy_probe.parse_ies(trunc_vht.hex())["width"])
            self.assertEqual(
                wifi_phy_probe.parse_ies((ht_40 + trunc_vht).hex())["width"],
                "40 MHz",
            )

        # parse_bss propagates decoded 160 MHz and 80+80 MHz widths
        for ie_bytes, expected in ((vht_160_up, "160 MHz"), (vht_80p80_up, "80+80 MHz")):
            raw = f"bssid=aa:bb:cc:dd:ee:ff\nfreq=5180\nlevel=-50\nie={ie_bytes.hex()}\n"
            rec = wifi_phy_probe.parse_bss(raw)
            self.assertEqual(rec["width"], expected)

    def test_parse_bss_with_and_without_unverified_fields(self):
        vht_80 = _make_tlv(192, bytes([1, 42, 0, 0, 0]))
        ext_cap = _make_tlv(127, bytes(8) + bytes([0xC0]))  # responder + initiator
        ie_hex = (vht_80 + ext_cap).hex()
        raw = (
            "id=0\n"
            "bssid=aa:bb:cc:dd:ee:ff\n"
            "freq=5180\n"
            "level=-54\n"
            "noise=-92\n"
            "snr=38\n"
            "age=3\n"
            "tsf=0000001234567890\n"
            f"ie={ie_hex}\n"
            "ssid=MyLabAP\n"
        )
        rec = wifi_phy_probe.parse_bss(raw)
        self.assertEqual(rec["bssid"], "aa:bb:cc:dd:ee:ff")
        self.assertEqual(rec["ssid"], "MyLabAP")
        self.assertEqual(rec["freq"], 5180)
        self.assertEqual(rec["rssi"], -54)
        self.assertEqual(rec["noise"], -92)
        self.assertEqual(rec["snr"], 38)
        self.assertEqual(rec["age"], 3)
        self.assertEqual(rec["tsf"], 1234567890)
        self.assertEqual(rec["width"], "80 MHz")
        self.assertIs(rec["ftm_responder"], True)
        self.assertIs(rec["ftm_initiator"], True)

        minimal = wifi_phy_probe.parse_bss("bssid=11:22:33:44:55:66\nfreq=2412\nlevel=-70\n")
        self.assertEqual(minimal["ssid"], "<hidden>")
        self.assertIsNone(minimal["noise"])
        self.assertIsNone(minimal["snr"])
        self.assertIsNone(minimal["age"])
        self.assertIsNone(minimal["tsf"])
        self.assertIsNone(minimal["width"])
        self.assertIsNone(minimal["ie"])
        self.assertIsNone(minimal["ftm_responder"])
        self.assertIsNone(minimal["ftm_initiator"])


class TestWifiPhyProbeRuntime(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="wphy_")
        self.db_path = os.path.join(self.tmpdir, "wifi_phy.db")
        self.jsonl_path = os.path.join(self.tmpdir, "wifi_phy.jsonl")

    def test_missing_socket_degrades_to_standby_and_writes_lab_store(self):
        missing_sock = os.path.join(self.tmpdir, "missing_wlan0")
        conn = wifi_phy_probe.init_lab_db(self.db_path)
        try:
            cycle = wifi_phy_probe.probe_once(
                sock_path=missing_sock,
                db_conn=conn,
                jsonl_path=self.jsonl_path,
                timeout=0.5,
            )
            self.assertEqual(cycle["status"], "STANDBY")
            self.assertEqual(cycle["bss_count"], 0)
            self.assertIsNone(cycle["signal_poll"]["rssi"])
            self.assertIsNone(cycle["signal_poll"]["noise"])
            for field in wifi_phy_probe.UNVERIFIED_PRIMA_FIELDS:
                self.assertTrue(cycle["unverified_prima_fields"][field].startswith("STANDBY:"))

            row = conn.execute("SELECT status, bss_count FROM probe_cycles").fetchone()
            self.assertEqual(row, ("STANDBY", 0))
            with open(self.jsonl_path, encoding="utf-8") as fh:
                line = json.loads(fh.readline())
            self.assertEqual(line["status"], "STANDBY")
            self.assertIsNone(line["signal_poll"]["noise"])
        finally:
            conn.close()

    def test_live_local_unix_socket_probe_end_to_end(self):
        sock_path = os.path.join(self.tmpdir, "wlan0")
        vht_80 = _make_tlv(192, bytes([1, 42, 0, 0, 0]))
        ext_cap = _make_tlv(127, bytes(8) + bytes([0x40]))
        responses = {
            "SIGNAL_POLL": "RSSI=-51\nNOISE=-94\nFREQUENCY=5180\nLINKSPEED=433\n",
            "SCAN_RESULTS": (
                "bssid / frequency / signal level / flags / ssid\n"
                "aa:bb:cc:dd:ee:ff\t5180\t-54\t[WPA2-PSK-CCMP][ESS]\tMyLabAP\n"
            ),
            "BSS aa:bb:cc:dd:ee:ff": (
                "bssid=aa:bb:cc:dd:ee:ff\n"
                "freq=5180\n"
                "level=-54\n"
                "noise=-92\n"
                "age=2\n"
                "tsf=987654321\n"
                f"ie={(vht_80 + ext_cap).hex()}\n"
                "ssid=MyLabAP\n"
            ),
        }
        server = _FakeWpaServer(sock_path, responses)
        server.start()
        conn = wifi_phy_probe.init_lab_db(self.db_path)
        try:
            cycle = wifi_phy_probe.probe_once(
                sock_path=sock_path,
                db_conn=conn,
                jsonl_path=self.jsonl_path,
                timeout=1.0,
            )
            self.assertEqual(cycle["status"], "LIVE")
            self.assertEqual(cycle["bss_count"], 1)
            self.assertEqual(cycle["signal_poll"]["rssi"], -51)
            self.assertEqual(cycle["signal_poll"]["noise"], -94)
            self.assertIsNone(cycle["signal_poll"]["snr"])
            self.assertEqual(cycle["unverified_prima_fields"]["noise"], "OBSERVED")
            self.assertEqual(cycle["unverified_prima_fields"]["width"], "OBSERVED")
            self.assertEqual(cycle["unverified_prima_fields"]["ftm_responder"], "OBSERVED")
            self.assertTrue(cycle["unverified_prima_fields"]["snr"].startswith("STANDBY:"))

            bss_row = conn.execute(
                "SELECT bssid, ssid, freq, rssi, noise, snr, age, tsf, width, ftm_responder, ftm_initiator "
                "FROM bss_phy"
            ).fetchone()
            self.assertEqual(
                bss_row,
                ("aa:bb:cc:dd:ee:ff", "MyLabAP", 5180, -54, -92, None, 2, 987654321, "80 MHz", 1, 0),
            )
        finally:
            conn.close()
            server.stop()

    def test_vendor_first_socket_resolution_and_timeout_vs_absent(self):
        vendor_sock = os.path.join(self.tmpdir, "vendor_wlan0")
        legacy_sock = os.path.join(self.tmpdir, "legacy_wlan0")
        missing_sock = os.path.join(self.tmpdir, "absent_wlan0")

        # 1. Both missing -> ERR socket_absent & WPA_SOCKET_MOUNT_MISSING
        status, payload = wifi_phy_probe.wpa_cmd(
            "SIGNAL_POLL",
            sock_path=None,
            timeout=0.1,
            candidates=(missing_sock, legacy_sock),
        )
        self.assertEqual(status, "STANDBY")
        self.assertEqual(payload, "ERR socket_absent")

        cycle_missing = wifi_phy_probe.probe_once(
            sock_path=None,
            timeout=0.1,
            candidates=(missing_sock, legacy_sock),
        )
        self.assertEqual(cycle_missing["status"], "STANDBY")
        self.assertEqual(cycle_missing["reason"], "WPA_SOCKET_MOUNT_MISSING")
        self.assertIsNone(cycle_missing["sock_path"])

        # 2. Vendor + legacy both present -> prefers vendor socket
        vendor_srv = _FakeWpaServer(
            vendor_sock,
            {
                "SIGNAL_POLL": "RSSI=-47\nFREQUENCY=5180\n",
                "SCAN_RESULTS": "bssid / frequency / signal level / flags / ssid\n",
            },
        )
        legacy_srv = _FakeWpaServer(
            legacy_sock,
            {
                "SIGNAL_POLL": "RSSI=-69\nFREQUENCY=2437\n",
                "SCAN_RESULTS": "bssid / frequency / signal level / flags / ssid\n",
            },
        )
        vendor_srv.start()
        legacy_srv.start()
        try:
            cycle_vendor = wifi_phy_probe.probe_once(
                sock_path=None,
                timeout=0.5,
                candidates=(vendor_sock, legacy_sock),
            )
            self.assertEqual(cycle_vendor["status"], "LIVE")
            self.assertEqual(cycle_vendor["sock_path"], vendor_sock)
            self.assertEqual(cycle_vendor["signal_poll"]["rssi"], -47)

            # Stop vendor -> falls back to legacy
            vendor_srv.stop()
            cycle_legacy = wifi_phy_probe.probe_once(
                sock_path=None,
                timeout=0.5,
                candidates=(vendor_sock, legacy_sock),
            )
            self.assertEqual(cycle_legacy["status"], "LIVE")
            self.assertEqual(cycle_legacy["sock_path"], legacy_sock)
            self.assertEqual(cycle_legacy["signal_poll"]["rssi"], -69)
        finally:
            vendor_srv.stop()
            legacy_srv.stop()

        # 3. Present socket that never replies -> ERR wpa_ctrl_timeout & WPA_CTRL_UNRESPONSIVE
        silent_sock = os.path.join(self.tmpdir, "silent_wlan0")
        silent_srv = _FakeWpaServer(silent_sock, {"SIGNAL_POLL": None, "SCAN_RESULTS": None})
        silent_srv.start()
        try:
            st_to, pl_to = wifi_phy_probe.wpa_cmd("SIGNAL_POLL", sock_path=silent_sock, timeout=0.1)
            self.assertEqual(st_to, "STANDBY")
            self.assertEqual(pl_to, "ERR wpa_ctrl_timeout")

            cycle_to = wifi_phy_probe.probe_once(sock_path=silent_sock, timeout=0.1)
            self.assertEqual(cycle_to["status"], "STANDBY")
            self.assertEqual(cycle_to["reason"], "WPA_CTRL_UNRESPONSIVE")
            self.assertEqual(cycle_to["sock_path"], silent_sock)
        finally:
            silent_srv.stop()


if __name__ == "__main__":
    unittest.main()
