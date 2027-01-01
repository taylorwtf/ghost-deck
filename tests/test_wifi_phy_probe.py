#!/usr/bin/env python3
"""Offline unit tests for deck/lab/wifi_phy_probe.py."""

import contextlib
import errno
import io
import json
import os
import signal
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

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
        self.received_commands = []
        self.client_addrs = []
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
            self.received_commands.append(cmd)
            self.client_addrs.append(addr)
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
        self.assertEqual(failed["reason"], "NO_SIGNAL_POLL")
        self.assertIsNone(failed["rssi"])

    def test_parse_signal_poll_filters_sentinels_and_validates_bounds(self):
        # 1. Connected link with prima NOISE=9999 sentinel stays LIVE; noise becomes None
        #    and summarize_unverified_fields keeps noise in STANDBY.
        connected_bad_noise = wifi_phy_probe.parse_signal_poll(
            "RSSI=-54\nLINKSPEED=433\nNOISE=9999\nFREQUENCY=5180\n"
        )
        self.assertEqual(connected_bad_noise["status"], "LIVE")
        self.assertEqual(connected_bad_noise["reason"], "OK")
        self.assertEqual(connected_bad_noise["rssi"], -54)
        self.assertIsNone(connected_bad_noise["noise"])
        self.assertEqual(connected_bad_noise["freq"], 5180)
        self.assertEqual(connected_bad_noise["linkspeed"], 433)
        self.assertEqual(connected_bad_noise["raw"]["NOISE"], "9999")
        field_status = wifi_phy_probe.summarize_unverified_fields(connected_bad_noise, [])
        self.assertTrue(field_status["noise"].startswith("STANDBY:"))

        # 2. Disconnected prima radio sentinel reply -> STANDBY / WIFI_DISCONNECTED, all 4 fields None
        disconnected = wifi_phy_probe.parse_signal_poll(
            "RSSI=-9999\nLINKSPEED=0\nNOISE=9999\nFREQUENCY=0\n"
        )
        self.assertEqual(disconnected["status"], "STANDBY")
        self.assertEqual(disconnected["reason"], "WIFI_DISCONNECTED")
        self.assertIsNone(disconnected["rssi"])
        self.assertIsNone(disconnected["noise"])
        self.assertIsNone(disconnected["freq"])
        self.assertIsNone(disconnected["linkspeed"])
        self.assertEqual(
            disconnected["raw"],
            {"RSSI": "-9999", "LINKSPEED": "0", "NOISE": "9999", "FREQUENCY": "0"},
        )
        disconnected_fields = wifi_phy_probe.summarize_unverified_fields(disconnected, [])
        self.assertTrue(disconnected_fields["noise"].startswith("STANDBY:"))

        # 3. Zero sentinels and non-positive link fields
        zeros = wifi_phy_probe.parse_signal_poll(
            "RSSI=0\nNOISE=0\nFREQUENCY=0\nLINKSPEED=-1\n"
        )
        self.assertEqual(zeros["status"], "STANDBY")
        self.assertEqual(zeros["reason"], "WIFI_DISCONNECTED")
        self.assertIsNone(zeros["rssi"])
        self.assertIsNone(zeros["noise"])
        self.assertIsNone(zeros["freq"])
        self.assertIsNone(zeros["linkspeed"])

        # 4. Exact dBm boundaries [-120, -1] accepted; out-of-range rejected
        low_bound = wifi_phy_probe.parse_signal_poll(
            "RSSI=-120\nNOISE=-1\nFREQUENCY=2412\nLINKSPEED=1\n"
        )
        self.assertEqual(low_bound["status"], "LIVE")
        self.assertEqual(low_bound["reason"], "OK")
        self.assertEqual(low_bound["rssi"], -120)
        self.assertEqual(low_bound["noise"], -1)
        self.assertEqual(low_bound["freq"], 2412)
        self.assertEqual(low_bound["linkspeed"], 1)

        high_bound = wifi_phy_probe.parse_signal_poll(
            "RSSI=-1\nNOISE=-120\nFREQUENCY=5180\nLINKSPEED=866\n"
        )
        self.assertEqual(high_bound["status"], "LIVE")
        self.assertEqual(high_bound["reason"], "OK")
        self.assertEqual(high_bound["rssi"], -1)
        self.assertEqual(high_bound["noise"], -120)

        out_of_bounds = wifi_phy_probe.parse_signal_poll(
            "RSSI=-121\nNOISE=1\nFREQUENCY=-2412\nLINKSPEED=0\n"
        )
        self.assertEqual(out_of_bounds["status"], "STANDBY")
        self.assertEqual(out_of_bounds["reason"], "WIFI_DISCONNECTED")
        self.assertIsNone(out_of_bounds["rssi"])
        self.assertIsNone(out_of_bounds["noise"])
        self.assertIsNone(out_of_bounds["freq"])
        self.assertIsNone(out_of_bounds["linkspeed"])

    def test_parse_ies_width_and_ftm_bits(self):
        # HT Operation (tag 61): 22 bytes, byte[1] = 0x05 (STA width=1, SCA) -> 40 MHz
        ht_40 = _make_tlv(61, bytes([36, 0x05]) + bytes(20))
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

    def test_parse_ies_ht_secondary_channel_offset(self):
        # IEEE 802.11-2020 Table 9-168: 40 MHz requires STA Channel Width (bit 2)
        # AND a valid Secondary Channel Offset (1=SCA or 3=SCB).
        cases = [
            (0x00, "20 MHz"),  # STA width=0, SCN
            (0x01, "20 MHz"),  # STA width=0, SCA
            (0x03, "20 MHz"),  # STA width=0, SCB
            (0x04, "20 MHz"),  # STA width=1, SCN (no secondary channel)
            (0x05, "40 MHz"),  # STA width=1, SCA (secondary above)
            (0x06, "20 MHz"),  # STA width=1, reserved offset
            (0x07, "40 MHz"),  # STA width=1, SCB (secondary below)
        ]
        for op_info_byte1, expected_width in cases:
            with self.subTest(op_info_byte1=hex(op_info_byte1)):
                ht_ie = _make_tlv(61, bytes([36, op_info_byte1]) + bytes(20))
                self.assertEqual(
                    wifi_phy_probe.parse_ies(ht_ie.hex())["width"],
                    expected_width,
                )

    def test_parse_ies_vht_channel_widths(self):
        ht_40 = _make_tlv(61, bytes([36, 0x05]) + bytes(20))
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

    def test_is_valid_dbm_bounds(self):
        self.assertTrue(wifi_phy_probe.is_valid_dbm(-120))
        self.assertTrue(wifi_phy_probe.is_valid_dbm(-54))
        self.assertTrue(wifi_phy_probe.is_valid_dbm(-1))
        self.assertFalse(wifi_phy_probe.is_valid_dbm(-121))
        self.assertFalse(wifi_phy_probe.is_valid_dbm(-9999))
        self.assertFalse(wifi_phy_probe.is_valid_dbm(0))
        self.assertFalse(wifi_phy_probe.is_valid_dbm(1))
        self.assertFalse(wifi_phy_probe.is_valid_dbm(None))
        self.assertFalse(wifi_phy_probe.is_valid_dbm(True))
        self.assertFalse(wifi_phy_probe.is_valid_dbm(False))

    def test_parse_bss_beacon_ie_fallback_and_tlv_merge(self):
        vht_80 = _make_tlv(192, bytes([1, 42, 0, 0, 0]))
        vht_160 = _make_tlv(192, bytes([1, 42, 50, 0, 0]))
        vht_80p80 = _make_tlv(192, bytes([1, 42, 155, 0, 0]))
        ht_20 = _make_tlv(61, bytes([36, 0x00]) + bytes(20))
        ht_40 = _make_tlv(61, bytes([36, 0x05]) + bytes(20))
        ext_cap_both = _make_tlv(127, bytes(8) + bytes([0xC0]))
        ext_cap_false = _make_tlv(127, bytes(8) + bytes([0x00]))

        # Passive AP: beacon_ie= only, no ie=
        beacon_hex = (vht_80 + ext_cap_both).hex()
        passive_raw = (
            "bssid=aa:bb:cc:dd:ee:01\n"
            "freq=5180\n"
            "level=-62\n"
            f"beacon_ie={beacon_hex}\n"
            "ssid=PassiveAP\n"
        )
        passive = wifi_phy_probe.parse_bss(passive_raw)
        self.assertEqual(passive["width"], "80 MHz")
        self.assertIs(passive["ftm_responder"], True)
        self.assertIs(passive["ftm_initiator"], True)
        self.assertEqual(passive["ie"], beacon_hex)

        # Merge ie= and beacon_ie=: wider VHT width in beacon_ie beats HT-only ie,
        # while ie= remains the raw IE blob and beacon_ie fills missing FTM bits.
        ie_hex = ht_40.hex()
        merged_raw = (
            "bssid=aa:bb:cc:dd:ee:02\n"
            "freq=5180\n"
            "level=-58\n"
            f"ie={ie_hex}\n"
            f"beacon_ie={beacon_hex}\n"
        )
        merged = wifi_phy_probe.parse_bss(merged_raw)
        self.assertEqual(merged["width"], "80 MHz")
        self.assertIs(merged["ftm_responder"], True)
        self.assertIs(merged["ftm_initiator"], True)
        self.assertEqual(merged["ie"], ie_hex)

        # VHT 160 MHz in beacon_ie beats HT 20 MHz in ie
        merged_160 = wifi_phy_probe.parse_bss(
            "bssid=aa:bb:cc:dd:ee:06\n"
            "freq=5180\n"
            "level=-56\n"
            f"ie={ht_20.hex()}\n"
            f"beacon_ie={vht_160.hex()}\n"
        )
        self.assertEqual(merged_160["width"], "160 MHz")

        # Wider VHT width in ie beats narrower HT width in beacon_ie
        ie_wider = wifi_phy_probe.parse_bss(
            "bssid=aa:bb:cc:dd:ee:07\n"
            "freq=5180\n"
            "level=-57\n"
            f"ie={vht_80.hex()}\n"
            f"beacon_ie={ht_40.hex()}\n"
        )
        self.assertEqual(ie_wider["width"], "80 MHz")

        # Equal-rank widths (160 MHz vs 80+80 MHz) break ties in favor of ie
        tie_160_ie = wifi_phy_probe.parse_bss(
            "bssid=aa:bb:cc:dd:ee:08\n"
            "freq=5180\n"
            "level=-57\n"
            f"ie={vht_160.hex()}\n"
            f"beacon_ie={vht_80p80.hex()}\n"
        )
        self.assertEqual(tie_160_ie["width"], "160 MHz")

        tie_80p80_ie = wifi_phy_probe.parse_bss(
            "bssid=aa:bb:cc:dd:ee:09\n"
            "freq=5180\n"
            "level=-57\n"
            f"ie={vht_80p80.hex()}\n"
            f"beacon_ie={vht_160.hex()}\n"
        )
        self.assertEqual(tie_80p80_ie["width"], "80+80 MHz")

        # Preserve False booleans decoded from ie= instead of overwriting from beacon_ie=
        false_ie_hex = ext_cap_false.hex()
        false_preserved_raw = (
            "bssid=aa:bb:cc:dd:ee:03\n"
            "freq=5180\n"
            "level=-61\n"
            f"ie={false_ie_hex}\n"
            f"beacon_ie={beacon_hex}\n"
        )
        false_preserved = wifi_phy_probe.parse_bss(false_preserved_raw)
        self.assertEqual(false_preserved["width"], "80 MHz")
        self.assertIs(false_preserved["ftm_responder"], False)
        self.assertIs(false_preserved["ftm_initiator"], False)

        # Explicit width/WIDTH takes precedence over IE-derived width
        explicit_width = wifi_phy_probe.parse_bss(
            f"bssid=aa:bb:cc:dd:ee:04\nfreq=5180\nlevel=-55\nwidth=160 MHz\nbeacon_ie={beacon_hex}\n"
        )
        self.assertEqual(explicit_width["width"], "160 MHz")

        # Malformed hex in both ie= and beacon_ie= yields None for derived fields
        malformed = wifi_phy_probe.parse_bss(
            "bssid=aa:bb:cc:dd:ee:05\nfreq=5180\nlevel=-60\nie=zzzz\nbeacon_ie=xxxx\n"
        )
        self.assertIsNone(malformed["width"])
        self.assertIsNone(malformed["ftm_responder"])
        self.assertIsNone(malformed["ftm_initiator"])

    def test_parse_bss_rejects_out_of_range_dbm_and_keeps_noise_standby(self):
        vht_80 = _make_tlv(192, bytes([1, 42, 0, 0, 0]))
        ext_cap = _make_tlv(127, bytes(8) + bytes([0x40]))
        beacon_hex = (vht_80 + ext_cap).hex()

        rec_zero = wifi_phy_probe.parse_bss(
            f"bssid=aa:bb:cc:dd:ee:10\nfreq=5180\nlevel=0\nnoise=0\nbeacon_ie={beacon_hex}\n"
        )
        self.assertIsNone(rec_zero["rssi"])
        self.assertIsNone(rec_zero["noise"])
        self.assertEqual(rec_zero["width"], "80 MHz")
        self.assertIs(rec_zero["ftm_responder"], True)
        self.assertIs(rec_zero["ftm_initiator"], False)

        rec_sentinel = wifi_phy_probe.parse_bss(
            "bssid=aa:bb:cc:dd:ee:11\nfreq=2412\nlevel=-9999\nnoise=-9999\n"
        )
        self.assertIsNone(rec_sentinel["rssi"])
        self.assertIsNone(rec_sentinel["noise"])

        rec_bounds = wifi_phy_probe.parse_bss(
            "bssid=aa:bb:cc:dd:ee:12\nfreq=2412\nlevel=-1\nnoise=-120\n"
        )
        self.assertEqual(rec_bounds["rssi"], -1)
        self.assertEqual(rec_bounds["noise"], -120)

        # summarize_unverified_fields must keep noise in STANDBY when BSS reports noise=0
        signal_standby = wifi_phy_probe.parse_signal_poll("")
        field_status = wifi_phy_probe.summarize_unverified_fields(signal_standby, [rec_zero])
        self.assertTrue(field_status["noise"].startswith("STANDBY:"))
        self.assertEqual(field_status["width"], "OBSERVED")
        self.assertEqual(field_status["ie"], "OBSERVED")
        self.assertEqual(field_status["ftm_responder"], "OBSERVED")
        self.assertEqual(field_status["ftm_initiator"], "OBSERVED")

    def test_parse_scan_results_filters_sentinel_rssi_and_deduplicates_bssids(self):
        raw = (
            "bssid / frequency / signal level / flags / ssid\n"
            "AA:BB:CC:DD:EE:01\t5180\t-9999\t[WPA2-PSK-CCMP][ESS]\tSentinelFirst\n"
            "AA:BB:CC:DD:EE:01\t5180\t-54\t[WPA2-PSK-CCMP][ESS]\tValidAfterSentinel\n"
            "aa:bb:cc:dd:ee:01\t5180\t-48\t[WPA2-PSK-CCMP][ESS]\tMixedCaseDup\n"
            "11:22:33:44:55:66\t2412\t0\t[ESS]\tZeroSentinel\n"
            "11:22:33:44:55:67\t2412\t-121\t[ESS]\tTooLowSentinel\n"
            "11:22:33:44:55:68\t2412\t1\t[ESS]\tPositiveSentinel\n"
            "22:33:44:55:66:77\t2437\t-120\t[ESS]\tLowBoundAP\n"
            "22:33:44:55:66:77\t2437\t-60\t[ESS]\tExactDup\n"
            "33:44:55:66:77:88\t5200\t-1\t[ESS]\tHighBoundAP\n"
        )
        rows = wifi_phy_probe.parse_scan_results(raw)
        self.assertEqual(
            [(r["bssid"], r["rssi"], r["ssid"]) for r in rows],
            [
                ("AA:BB:CC:DD:EE:01", -54, "ValidAfterSentinel"),
                ("22:33:44:55:66:77", -120, "LowBoundAP"),
                ("33:44:55:66:77:88", -1, "HighBoundAP"),
            ],
        )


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

    def test_disconnected_signal_poll_sentinels_degrade_to_standby_and_store_nulls(self):
        sock_path = os.path.join(self.tmpdir, "disconnected_wlan0")
        db_path = os.path.join(self.tmpdir, "disconnected.db")
        jsonl_path = os.path.join(self.tmpdir, "disconnected.jsonl")
        responses = {
            "SIGNAL_POLL": "RSSI=-9999\nLINKSPEED=0\nNOISE=9999\nFREQUENCY=0\n",
            "SCAN_RESULTS": "bssid / frequency / signal level / flags / ssid\n",
        }
        server = _FakeWpaServer(sock_path, responses)
        server.start()
        conn = wifi_phy_probe.init_lab_db(db_path)
        try:
            # 1. Disconnected sentinels + empty scan -> STANDBY / WIFI_DISCONNECTED, NULLs in SQLite
            cycle = wifi_phy_probe.probe_once(
                sock_path=sock_path,
                db_conn=conn,
                jsonl_path=jsonl_path,
                timeout=1.0,
            )
            self.assertEqual(cycle["status"], "STANDBY")
            self.assertEqual(cycle["reason"], "WIFI_DISCONNECTED")
            self.assertEqual(cycle["bss_count"], 0)
            self.assertEqual(cycle["signal_poll"]["status"], "STANDBY")
            self.assertEqual(cycle["signal_poll"]["reason"], "WIFI_DISCONNECTED")
            self.assertIsNone(cycle["signal_poll"]["rssi"])
            self.assertIsNone(cycle["signal_poll"]["noise"])
            self.assertIsNone(cycle["signal_poll"]["freq"])
            self.assertIsNone(cycle["signal_poll"]["linkspeed"])
            self.assertTrue(cycle["unverified_prima_fields"]["noise"].startswith("STANDBY:"))

            cycle_row = conn.execute("SELECT status, bss_count FROM probe_cycles").fetchone()
            self.assertEqual(cycle_row, ("STANDBY", 0))
            sig_row = conn.execute(
                "SELECT status, rssi, noise, freq, linkspeed, raw_json FROM signal_poll"
            ).fetchone()
            self.assertEqual(sig_row[:5], ("STANDBY", None, None, None, None))
            self.assertEqual(
                json.loads(sig_row[5]),
                {"RSSI": "-9999", "LINKSPEED": "0", "NOISE": "9999", "FREQUENCY": "0"},
            )
            with open(jsonl_path, encoding="utf-8") as fh:
                doc = json.loads(fh.readline())
            self.assertEqual(doc["status"], "STANDBY")
            self.assertEqual(doc["reason"], "WIFI_DISCONNECTED")
            self.assertIsNone(doc["signal_poll"]["rssi"])
            self.assertIsNone(doc["signal_poll"]["noise"])

            # 2. Disconnected sentinels + valid BSS -> cycle stays LIVE, signal_poll stores STANDBY + NULLs
            bssid = "aa:bb:cc:dd:ee:99"
            responses["SCAN_RESULTS"] = (
                "bssid / frequency / signal level / flags / ssid\n"
                f"{bssid}\t5180\t-57\t[WPA2-PSK-CCMP][ESS]\tScanOnlyAP\n"
            )
            responses[f"BSS {bssid}"] = f"bssid={bssid}\nfreq=5180\nlevel=-57\nssid=ScanOnlyAP\n"
            cycle_bss = wifi_phy_probe.probe_once(
                sock_path=sock_path,
                db_conn=conn,
                timeout=1.0,
            )
            self.assertEqual(cycle_bss["status"], "LIVE")
            self.assertEqual(cycle_bss["reason"], "OK")
            self.assertEqual(cycle_bss["bss_count"], 1)
            self.assertEqual(cycle_bss["signal_poll"]["status"], "STANDBY")
            self.assertEqual(cycle_bss["signal_poll"]["reason"], "WIFI_DISCONNECTED")
            self.assertIsNone(cycle_bss["signal_poll"]["rssi"])
            self.assertIsNone(cycle_bss["signal_poll"]["noise"])
            self.assertTrue(cycle_bss["unverified_prima_fields"]["noise"].startswith("STANDBY:"))
            latest_sig = conn.execute(
                "SELECT status, rssi, noise, freq, linkspeed FROM signal_poll ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            self.assertEqual(latest_sig, ("STANDBY", None, None, None, None))

            # 3. Connected SIGNAL_POLL with sentinel NOISE=9999 -> LIVE, noise NULL & STANDBY
            responses["SIGNAL_POLL"] = "RSSI=-53\nNOISE=9999\nFREQUENCY=5180\nLINKSPEED=433\n"
            responses["SCAN_RESULTS"] = "bssid / frequency / signal level / flags / ssid\n"
            cycle_live_bad_noise = wifi_phy_probe.probe_once(
                sock_path=sock_path,
                db_conn=conn,
                timeout=1.0,
            )
            self.assertEqual(cycle_live_bad_noise["status"], "LIVE")
            self.assertEqual(cycle_live_bad_noise["reason"], "OK")
            self.assertEqual(cycle_live_bad_noise["signal_poll"]["rssi"], -53)
            self.assertIsNone(cycle_live_bad_noise["signal_poll"]["noise"])
            self.assertTrue(
                cycle_live_bad_noise["unverified_prima_fields"]["noise"].startswith("STANDBY:")
            )
            latest_sig = conn.execute(
                "SELECT status, rssi, noise, freq, linkspeed FROM signal_poll ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            self.assertEqual(latest_sig, ("LIVE", -53, None, 5180, 433))

            # 4. Empty/FAIL SIGNAL_POLL + empty SCAN_RESULTS falls back to NO_LIVE_WIFI
            responses["SIGNAL_POLL"] = "FAIL\n"
            responses["SCAN_RESULTS"] = "bssid / frequency / signal level / flags / ssid\n"
            cycle_empty = wifi_phy_probe.probe_once(
                sock_path=sock_path,
                db_conn=conn,
                timeout=1.0,
            )
            self.assertEqual(cycle_empty["status"], "STANDBY")
            self.assertEqual(cycle_empty["reason"], "NO_LIVE_WIFI")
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

    def test_large_scan_results_and_bss_ie_no_truncation_and_single_socket_reuse(self):
        sock_path = os.path.join(self.tmpdir, "dense_wlan0")

        # Build a dense SCAN_RESULTS reply exceeding 8 KiB (120 APs).
        scan_lines = ["bssid / frequency / signal level / flags / ssid"]
        bssids = []
        for idx in range(120):
            bssid = f"02:00:00:00:{(idx >> 8) & 0xff:02x}:{idx & 0xff:02x}"
            bssids.append(bssid)
            scan_lines.append(
                f"{bssid}\t5180\t{-40 - (idx % 45)}\t[WPA2-PSK-CCMP][ESS]\tDenseLabAP_{idx:03d}_Network"
            )
        scan_payload = "\n".join(scan_lines) + "\n"
        self.assertGreater(len(scan_payload.encode("utf-8")), 8192)

        # Build a large BSS IE hex blob (> 4096 hex chars) with padding vendor TLVs
        # followed by VHT Operation (160 MHz) and Extended Capabilities (FTM responder+initiator)
        # placed past byte 4096 so any 4096-byte truncation would drop them.
        padding_tlvs = b"".join(_make_tlv(221, bytes([0x00, 0x50, 0xF2]) + bytes(200)) for _ in range(12))
        vht_160 = _make_tlv(192, bytes([2, 50, 0, 0, 0]))
        ext_cap = _make_tlv(127, bytes(8) + bytes([0xC0]))
        large_ie_hex = (padding_tlvs + vht_160 + ext_cap).hex()
        self.assertGreater(len(large_ie_hex), 4096)

        responses = {
            "SIGNAL_POLL": "RSSI=-49\nNOISE=-93\nFREQUENCY=5180\nLINKSPEED=866\n",
            "SCAN_RESULTS": scan_payload,
        }
        for idx, bssid in enumerate(bssids):
            responses[f"BSS {bssid}"] = (
                f"bssid={bssid}\n"
                "freq=5180\n"
                f"level={-40 - (idx % 45)}\n"
                "noise=-93\n"
                f"ie={large_ie_hex}\n"
                f"ssid=DenseLabAP_{idx:03d}_Network\n"
            )

        server = _FakeWpaServer(sock_path, responses)
        server.start()
        try:
            # Direct wpa_cmd receives the complete >8 KiB SCAN_RESULTS datagram.
            scan_status, scan_raw = wifi_phy_probe.wpa_cmd("SCAN_RESULTS", sock_path=sock_path, timeout=1.0)
            self.assertEqual(scan_status, "OK")
            self.assertEqual(scan_raw, scan_payload)
            self.assertEqual(len(wifi_phy_probe.parse_scan_results(scan_raw)), 120)

            server.received_commands.clear()
            server.client_addrs.clear()

            # probe_once queries SIGNAL_POLL + SCAN_RESULTS + all 120 BSS entries
            # over a single reused client socket.
            cycle = wifi_phy_probe.probe_once(
                sock_path=sock_path,
                timeout=1.0,
                max_bss=120,
            )
            self.assertEqual(cycle["status"], "LIVE")
            self.assertEqual(cycle["bss_count"], 120)
            self.assertEqual(cycle["bss"][-1]["bssid"], bssids[-1])
            self.assertEqual(cycle["bss"][-1]["ie"], large_ie_hex)
            self.assertEqual(cycle["bss"][-1]["width"], "160 MHz")
            self.assertIs(cycle["bss"][-1]["ftm_responder"], True)
            self.assertIs(cycle["bss"][-1]["ftm_initiator"], True)

            # Verify 122 commands (SIGNAL_POLL + SCAN_RESULTS + 120 BSS) reused one client socket.
            self.assertEqual(len(server.received_commands), 122)
            unique_client_addrs = set(server.client_addrs)
            self.assertEqual(len(unique_client_addrs), 1)

            # Client socket path must be unlinked after probe_once exits.
            client_sock_path = next(iter(unique_client_addrs))
            self.assertFalse(os.path.exists(client_sock_path))
        finally:
            server.stop()

    def test_msg_trunc_explicitly_flags_truncated_datagram(self):
        if not (getattr(socket, "MSG_TRUNC", 0) and hasattr(socket.socket, "recvmsg")):
            self.skipTest("Platform does not support MSG_TRUNC via recvmsg")
        sock_path = os.path.join(self.tmpdir, "trunc_wlan0")
        oversized_reply = "RSSI=-50\n" + ("X" * 512) + "\n"
        server = _FakeWpaServer(sock_path, {"SIGNAL_POLL": oversized_reply})
        server.start()
        try:
            status, payload = wifi_phy_probe.wpa_cmd(
                "SIGNAL_POLL",
                sock_path=sock_path,
                timeout=1.0,
                bufsize=64,
            )
            self.assertEqual(status, "STANDBY")
            self.assertEqual(payload, "ERR wpa_ctrl_truncated")
        finally:
            server.stop()

    def test_wpa_ctrl_session_latches_timeout_and_allows_explicit_reopen(self):
        sock_path = os.path.join(self.tmpdir, "latch_wlan0")
        responses = {
            "SIGNAL_POLL": None,
            "SCAN_RESULTS": "bssid / frequency / signal level / flags / ssid\n",
        }
        server = _FakeWpaServer(sock_path, responses)
        server.start()
        try:
            with wifi_phy_probe.WpaCtrlSession(sock_path=sock_path, timeout=0.08) as session:
                st1, pl1 = session.cmd("SIGNAL_POLL")
                self.assertEqual(st1, "STANDBY")
                self.assertEqual(pl1, "ERR wpa_ctrl_timeout")

                t0 = time.monotonic()
                st2, pl2 = session.cmd("SCAN_RESULTS")
                st3, pl3 = session.cmd("BSS aa:bb:cc:dd:ee:01")
                elapsed = time.monotonic() - t0

                self.assertEqual((st2, pl2), ("STANDBY", "ERR wpa_ctrl_timeout"))
                self.assertEqual((st3, pl3), ("STANDBY", "ERR wpa_ctrl_timeout"))
                self.assertLess(elapsed, 0.05)
                self.assertEqual(server.received_commands, ["SIGNAL_POLL"])
                self.assertEqual(len(set(server.client_addrs)), 1)

                # Explicit reopen clears the latched error and resumes commands.
                responses["SIGNAL_POLL"] = "RSSI=-55\nFREQUENCY=5180\n"
                session.open()
                st4, pl4 = session.cmd("SIGNAL_POLL")
                self.assertEqual(st4, "OK")
                self.assertIn("RSSI=-55", pl4)
        finally:
            server.stop()

    def test_mid_cycle_bss_timeout_aborts_immediately_single_socket_and_reports_live_signal(self):
        sock_path = os.path.join(self.tmpdir, "mid_timeout_wlan0")
        db_path = os.path.join(self.tmpdir, "mid_timeout.db")
        bssids = [f"02:00:00:00:00:{i:02x}" for i in range(5)]
        scan_lines = ["bssid / frequency / signal level / flags / ssid"] + [
            f"{b}\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tLabAP_{i}" for i, b in enumerate(bssids)
        ]
        responses = {
            "SIGNAL_POLL": "RSSI=-50\nFREQUENCY=5180\n",
            "SCAN_RESULTS": "\n".join(scan_lines) + "\n",
        }
        for b in bssids:
            responses[f"BSS {b}"] = None

        server = _FakeWpaServer(sock_path, responses)
        server.start()
        conn = wifi_phy_probe.init_lab_db(db_path)
        try:
            t0 = time.monotonic()
            cycle = wifi_phy_probe.probe_once(
                sock_path=sock_path,
                db_conn=conn,
                timeout=0.08,
                max_bss=5,
            )
            elapsed = time.monotonic() - t0

            self.assertEqual(cycle["status"], "LIVE")
            self.assertEqual(cycle["signal_poll"]["status"], "LIVE")
            self.assertEqual(cycle["reason"], "WPA_CTRL_UNRESPONSIVE")
            self.assertEqual(cycle["bss_count"], 0)
            self.assertEqual(
                conn.execute("SELECT status FROM probe_cycles").fetchall(),
                [("LIVE",)],
            )
            self.assertEqual(
                conn.execute("SELECT status FROM signal_poll").fetchall(),
                [("LIVE",)],
            )
            self.assertEqual(
                server.received_commands,
                ["SIGNAL_POLL", "SCAN_RESULTS", f"BSS {bssids[0]}"],
            )
            self.assertEqual(len(set(server.client_addrs)), 1)
            self.assertLess(elapsed, 0.30)
            self.assertFalse(os.path.exists(server.client_addrs[0]))
        finally:
            conn.close()
            server.stop()

    def test_mid_cycle_bss_timeout_preserves_partial_records_with_degraded_reason(self):
        sock_path = os.path.join(self.tmpdir, "partial_timeout_wlan0")
        bssids = [f"02:00:00:00:01:{i:02x}" for i in range(5)]
        scan_lines = ["bssid / frequency / signal level / flags / ssid"] + [
            f"{b}\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tPartialAP_{i}" for i, b in enumerate(bssids)
        ]
        responses = {
            "SIGNAL_POLL": "RSSI=-50\nFREQUENCY=5180\n",
            "SCAN_RESULTS": "\n".join(scan_lines) + "\n",
            f"BSS {bssids[0]}": f"bssid={bssids[0]}\nfreq=5180\nlevel=-52\nssid=PartialAP_0\n",
            f"BSS {bssids[1]}": f"bssid={bssids[1]}\nfreq=5180\nlevel=-56\nssid=PartialAP_1\n",
            f"BSS {bssids[2]}": None,
            f"BSS {bssids[3]}": None,
            f"BSS {bssids[4]}": None,
        }
        server = _FakeWpaServer(sock_path, responses)
        server.start()
        try:
            cycle = wifi_phy_probe.probe_once(sock_path=sock_path, timeout=0.08, max_bss=5)
            self.assertEqual(cycle["status"], "LIVE")
            self.assertEqual(cycle["reason"], "WPA_CTRL_UNRESPONSIVE")
            self.assertEqual(cycle["bss_count"], 2)
            self.assertEqual([r["bssid"] for r in cycle["bss"]], bssids[:2])
            self.assertEqual(
                server.received_commands,
                [
                    "SIGNAL_POLL",
                    "SCAN_RESULTS",
                    f"BSS {bssids[0]}",
                    f"BSS {bssids[1]}",
                    f"BSS {bssids[2]}",
                ],
            )
            self.assertEqual(len(set(server.client_addrs)), 1)
        finally:
            server.stop()

    def test_bss_loop_continues_on_non_transport_failures(self):
        sock_path = os.path.join(self.tmpdir, "non_transport_wlan0")
        bssids = [f"02:00:00:00:02:{i:02x}" for i in range(3)]
        scan_lines = ["bssid / frequency / signal level / flags / ssid"] + [
            f"{b}\t5180\t-58\t[WPA2-PSK-CCMP][ESS]\tContAP_{i}" for i, b in enumerate(bssids)
        ]
        responses = {
            "SIGNAL_POLL": "RSSI=-52\nFREQUENCY=5180\n",
            "SCAN_RESULTS": "\n".join(scan_lines) + "\n",
            f"BSS {bssids[0]}": "FAIL\n",
            f"BSS {bssids[1]}": "   \n",
            f"BSS {bssids[2]}": f"bssid={bssids[2]}\nfreq=5180\nlevel=-58\nssid=ContAP_2\n",
        }
        server = _FakeWpaServer(sock_path, responses)
        server.start()
        try:
            cycle = wifi_phy_probe.probe_once(sock_path=sock_path, timeout=0.5, max_bss=5)
            self.assertEqual(cycle["status"], "LIVE")
            self.assertEqual(cycle["reason"], "OK")
            self.assertEqual(cycle["bss_count"], 1)
            self.assertEqual(cycle["bss"][0]["bssid"], bssids[2])
            self.assertEqual(
                server.received_commands,
                [
                    "SIGNAL_POLL",
                    "SCAN_RESULTS",
                    f"BSS {bssids[0]}",
                    f"BSS {bssids[1]}",
                    f"BSS {bssids[2]}",
                ],
            )
            self.assertEqual(len(set(server.client_addrs)), 1)

            self.assertFalse(wifi_phy_probe._is_transport_error("STANDBY", "ERR empty_reply"))
            self.assertFalse(wifi_phy_probe._is_transport_error("STANDBY", "ERR wpa_ctrl_truncated"))
            self.assertTrue(wifi_phy_probe._is_transport_error("STANDBY", "ERR wpa_ctrl_timeout"))
            self.assertTrue(wifi_phy_probe._is_transport_error("STANDBY", "ERR socket_absent"))
            self.assertTrue(wifi_phy_probe._is_transport_error("STANDBY", "ERR [Errno 111] Connection refused"))
        finally:
            server.stop()

    def test_stop_check_interrupts_before_scan_and_mid_bss_loop(self):
        sock_path = os.path.join(self.tmpdir, "stop_check_wlan0")
        db_path = os.path.join(self.tmpdir, "stop_check.db")
        jsonl_path = os.path.join(self.tmpdir, "stop_check.jsonl")
        bssids = [f"02:00:00:00:03:{i:02x}" for i in range(5)]
        scan_lines = ["bssid / frequency / signal level / flags / ssid"] + [
            f"{b}\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tStopAP_{i}" for i, b in enumerate(bssids)
        ]
        responses = {
            "SIGNAL_POLL": "RSSI=-48\nFREQUENCY=5180\n",
            "SCAN_RESULTS": "\n".join(scan_lines) + "\n",
        }
        for i, b in enumerate(bssids):
            responses[f"BSS {b}"] = f"bssid={b}\nfreq=5180\nlevel=-55\nssid=StopAP_{i}\n"

        server = _FakeWpaServer(sock_path, responses)
        server.start()
        conn = wifi_phy_probe.init_lab_db(db_path)
        try:
            # 1. Stop immediately before SCAN_RESULTS.
            cycle_before_scan = wifi_phy_probe.probe_once(
                sock_path=sock_path,
                db_conn=conn,
                jsonl_path=jsonl_path,
                timeout=0.5,
                max_bss=5,
                stop_check=lambda: True,
            )
            self.assertEqual(server.received_commands, ["SIGNAL_POLL"])
            self.assertEqual(cycle_before_scan["status"], "STANDBY")
            self.assertEqual(cycle_before_scan["reason"], "STOPPED")
            self.assertEqual(cycle_before_scan["bss_count"], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM probe_cycles").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM signal_poll").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM bss_phy").fetchone()[0], 0)
            self.assertFalse(os.path.exists(jsonl_path))

            server.received_commands.clear()
            server.client_addrs.clear()

            # 2. Stop after 2 BSS queries (stop_check is checked before SCAN_RESULTS
            # and before each BSS query, so 1st, 2nd, 3rd calls return False and 4th returns True).
            checks = iter([False, False, False, True])
            cycle_mid_bss = wifi_phy_probe.probe_once(
                sock_path=sock_path,
                db_conn=conn,
                jsonl_path=jsonl_path,
                timeout=0.5,
                max_bss=5,
                stop_check=lambda: next(checks, True),
            )
            self.assertEqual(
                server.received_commands,
                ["SIGNAL_POLL", "SCAN_RESULTS", f"BSS {bssids[0]}", f"BSS {bssids[1]}"],
            )
            self.assertEqual(cycle_mid_bss["status"], "STANDBY")
            self.assertEqual(cycle_mid_bss["reason"], "STOPPED")
            self.assertEqual(cycle_mid_bss["bss_count"], 2)
            self.assertEqual([r["bssid"] for r in cycle_mid_bss["bss"]], bssids[:2])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM probe_cycles").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM signal_poll").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM bss_phy").fetchone()[0], 0)
            self.assertFalse(os.path.exists(jsonl_path))

            # 3. Transport error on SIGNAL_POLL before stop_check still records transport error.
            responses["SIGNAL_POLL"] = None
            cycle_transport = wifi_phy_probe.probe_once(
                sock_path=sock_path,
                db_conn=conn,
                jsonl_path=jsonl_path,
                timeout=0.08,
                max_bss=5,
                stop_check=lambda: True,
            )
            self.assertEqual(cycle_transport["status"], "STANDBY")
            self.assertEqual(cycle_transport["reason"], "WPA_CTRL_UNRESPONSIVE")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM probe_cycles").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM signal_poll").fetchone()[0], 1)
            self.assertTrue(os.path.exists(jsonl_path))
        finally:
            conn.close()
            server.stop()

    def test_main_skips_prune_lab_db_on_signal_shutdown_but_prunes_on_once(self):
        sock_path = os.path.join(self.tmpdir, "shutdown_wlan0")
        db_path = os.path.join(self.tmpdir, "shutdown.db")
        lock_path = os.path.join(self.tmpdir, "shutdown.lock")
        jsonl_path = os.path.join(self.tmpdir, "shutdown.jsonl")
        bssids = [f"02:00:00:00:04:{i:02x}" for i in range(3)]
        scan_lines = ["bssid / frequency / signal level / flags / ssid"] + [
            f"{b}\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tShutAP_{i}" for i, b in enumerate(bssids)
        ]
        responses = {
            "SIGNAL_POLL": "RSSI=-49\nFREQUENCY=5180\n",
            "SCAN_RESULTS": "\n".join(scan_lines) + "\n",
        }
        for i, b in enumerate(bssids):
            responses[f"BSS {b}"] = f"bssid={b}\nfreq=5180\nlevel=-55\nssid=ShutAP_{i}\n"

        server = _FakeWpaServer(sock_path, responses)
        server.start()
        try:
            real_probe_once = wifi_phy_probe.probe_once

            def _sigterm_mid_probe(*args, **kwargs):
                orig_stop_check = kwargs["stop_check"]
                calls = 0

                def _triggering_stop_check():
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        os.kill(os.getpid(), signal.SIGTERM)
                    return orig_stop_check()

                kwargs["stop_check"] = _triggering_stop_check
                return real_probe_once(*args, **kwargs)

            with (
                mock.patch.object(wifi_phy_probe, "probe_once", side_effect=_sigterm_mid_probe),
                mock.patch.object(wifi_phy_probe, "prune_lab_db") as prune_mock,
            ):
                rc = wifi_phy_probe.main(
                    [
                        "--sock",
                        sock_path,
                        "--db",
                        db_path,
                        "--lockfile",
                        lock_path,
                        "--jsonl",
                        jsonl_path,
                        "--timeout",
                        "0.5",
                        "--max-bss",
                        "3",
                    ]
                )
            self.assertEqual(rc, 0)
            prune_mock.assert_not_called()
            conn = wifi_phy_probe.init_lab_db(db_path)
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM probe_cycles").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM signal_poll").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM bss_phy").fetchone()[0], 0)
            finally:
                conn.close()
            self.assertFalse(os.path.exists(jsonl_path))

            # Normal --once run without a signal still prunes and persists normally.
            with mock.patch.object(wifi_phy_probe, "prune_lab_db") as prune_once_mock:
                rc_once = wifi_phy_probe.main(
                    [
                        "--sock",
                        sock_path,
                        "--db",
                        db_path,
                        "--lockfile",
                        lock_path,
                        "--jsonl",
                        jsonl_path,
                        "--timeout",
                        "0.5",
                        "--max-bss",
                        "3",
                        "--once",
                    ]
                )
            self.assertEqual(rc_once, 0)
            prune_once_mock.assert_called_once()
            conn = wifi_phy_probe.init_lab_db(db_path)
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM probe_cycles").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM bss_phy").fetchone()[0], 3)
            finally:
                conn.close()
            with open(jsonl_path, "r", encoding="utf-8") as fh:
                self.assertEqual(len(fh.readlines()), 1)
        finally:
            server.stop()

    def test_probe_once_survives_symlink_and_enospc_on_both_jsonl_branches_and_recovers(self):
        sock_path = os.path.join(self.tmpdir, "evlog_wlan0")
        db_path = os.path.join(self.tmpdir, "evlog.db")
        writer_jsonl = os.path.join(self.tmpdir, "writer_events.jsonl")
        fallback_jsonl = os.path.join(self.tmpdir, "fallback_events.jsonl")
        victim1 = os.path.join(self.tmpdir, "victim1.txt")
        victim2 = os.path.join(self.tmpdir, "victim2.txt")
        with open(victim1, "w", encoding="utf-8") as fh:
            fh.write("UNTOUCHED_1\n")
        with open(victim2, "w", encoding="utf-8") as fh:
            fh.write("UNTOUCHED_2\n")

        bssid = "02:00:00:00:05:01"
        responses = {
            "SIGNAL_POLL": "RSSI=-51\nFREQUENCY=5180\n",
            "SCAN_RESULTS": (
                "bssid / frequency / signal level / flags / ssid\n"
                f"{bssid}\t5180\t-54\t[WPA2-PSK-CCMP][ESS]\tEvLogAP\n"
            ),
            f"BSS {bssid}": f"bssid={bssid}\nfreq=5180\nlevel=-54\nssid=EvLogAP\n",
        }
        server = _FakeWpaServer(sock_path, responses)
        server.start()
        conn = wifi_phy_probe.init_lab_db(db_path)
        try:
            # 0. JSONL disabled -> no event_log key attached
            cycle_no_jsonl = wifi_phy_probe.probe_once(
                sock_path=sock_path,
                db_conn=conn,
                timeout=0.5,
                max_bss=4,
            )
            self.assertNotIn("event_log", cycle_no_jsonl)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM probe_cycles").fetchone()[0], 1)

            # 1. jsonl_writer branch: symlink (ELOOP)
            os.symlink(victim1, writer_jsonl)
            writer = wifi_phy_probe.RotatingJsonlWriter(writer_jsonl, max_total_bytes=65536)
            cycle_w_eloop = wifi_phy_probe.probe_once(
                sock_path=sock_path,
                db_conn=conn,
                jsonl_writer=writer,
                timeout=0.5,
                max_bss=4,
            )
            self.assertEqual(cycle_w_eloop["status"], "LIVE")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM probe_cycles").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM bss_phy").fetchone()[0], 2)
            self.assertEqual(
                cycle_w_eloop["event_log"],
                {
                    "status": wifi_phy_probe.EVENT_LOG_DEGRADED,
                    "reason": "EVENT_LOG_UNSAFE_SYMLINK",
                    "errno": errno.ELOOP,
                    "dropped_count": 1,
                    "path": writer_jsonl,
                },
            )
            with open(victim1, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "UNTOUCHED_1\n")

            # 2. jsonl_writer branch: recovery after symlink removed
            os.unlink(writer_jsonl)
            cycle_w_ok = wifi_phy_probe.probe_once(
                sock_path=sock_path,
                db_conn=conn,
                jsonl_writer=writer,
                timeout=0.5,
                max_bss=4,
            )
            self.assertEqual(
                cycle_w_ok["event_log"],
                {
                    "status": wifi_phy_probe.EVENT_LOG_OK,
                    "reason": wifi_phy_probe.EVENT_LOG_OK,
                    "errno": None,
                    "dropped_count": 0,
                    "path": writer_jsonl,
                },
            )
            with open(writer_jsonl, "r", encoding="utf-8") as fh:
                self.assertEqual(len(fh.readlines()), 1)

            # 3. jsonl_writer branch: simulated ENOSPC and recovery
            with mock.patch.object(
                writer,
                "append",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ):
                cycle_w_enospc = wifi_phy_probe.probe_once(
                    sock_path=sock_path,
                    db_conn=conn,
                    jsonl_writer=writer,
                    timeout=0.5,
                    max_bss=4,
                )
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM probe_cycles").fetchone()[0], 4)
            self.assertEqual(
                cycle_w_enospc["event_log"],
                {
                    "status": wifi_phy_probe.EVENT_LOG_DEGRADED,
                    "reason": f"EVENT_LOG_IO_ERROR:{errno.ENOSPC}",
                    "errno": errno.ENOSPC,
                    "dropped_count": 1,
                    "path": writer_jsonl,
                },
            )
            cycle_w_rec2 = wifi_phy_probe.probe_once(
                sock_path=sock_path,
                db_conn=conn,
                jsonl_writer=writer,
                timeout=0.5,
                max_bss=4,
            )
            self.assertEqual(cycle_w_rec2["event_log"]["status"], wifi_phy_probe.EVENT_LOG_OK)
            with open(writer_jsonl, "r", encoding="utf-8") as fh:
                self.assertEqual(len(fh.readlines()), 2)

            # 4. jsonl_path fallback branch: symlink (ELOOP), ENOSPC, and recovery
            os.symlink(victim2, fallback_jsonl)
            cycle_p_eloop = wifi_phy_probe.probe_once(
                sock_path=sock_path,
                db_conn=conn,
                jsonl_path=fallback_jsonl,
                timeout=0.5,
                max_bss=4,
            )
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM probe_cycles").fetchone()[0], 6)
            self.assertEqual(
                cycle_p_eloop["event_log"],
                {
                    "status": wifi_phy_probe.EVENT_LOG_DEGRADED,
                    "reason": "EVENT_LOG_UNSAFE_SYMLINK",
                    "errno": errno.ELOOP,
                    "dropped_count": 1,
                    "path": fallback_jsonl,
                },
            )
            with open(victim2, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "UNTOUCHED_2\n")

            with mock.patch.object(
                wifi_phy_probe.RotatingJsonlWriter,
                "append",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ):
                cycle_p_enospc = wifi_phy_probe.probe_once(
                    sock_path=sock_path,
                    db_conn=conn,
                    jsonl_path=fallback_jsonl,
                    timeout=0.5,
                    max_bss=4,
                )
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM probe_cycles").fetchone()[0], 7)
            self.assertEqual(
                cycle_p_enospc["event_log"],
                {
                    "status": wifi_phy_probe.EVENT_LOG_DEGRADED,
                    "reason": f"EVENT_LOG_IO_ERROR:{errno.ENOSPC}",
                    "errno": errno.ENOSPC,
                    "dropped_count": 1,
                    "path": fallback_jsonl,
                },
            )

            os.unlink(fallback_jsonl)
            cycle_p_ok = wifi_phy_probe.probe_once(
                sock_path=sock_path,
                db_conn=conn,
                jsonl_path=fallback_jsonl,
                timeout=0.5,
                max_bss=4,
            )
            self.assertEqual(
                cycle_p_ok["event_log"],
                {
                    "status": wifi_phy_probe.EVENT_LOG_OK,
                    "reason": wifi_phy_probe.EVENT_LOG_OK,
                    "errno": None,
                    "dropped_count": 0,
                    "path": fallback_jsonl,
                },
            )
            with open(fallback_jsonl, "r", encoding="utf-8") as fh:
                self.assertEqual(len(fh.readlines()), 1)
        finally:
            conn.close()
            server.stop()

    def test_main_tracks_cumulative_event_log_dropped_and_surfaces_degraded_and_recovery(self):
        sock_path = os.path.join(self.tmpdir, "main_evlog_wlan0")
        db_path = os.path.join(self.tmpdir, "main_evlog.db")
        lock_path = os.path.join(self.tmpdir, "main_evlog.lock")
        jsonl_path = os.path.join(self.tmpdir, "main_evlog.jsonl")
        victim_path = os.path.join(self.tmpdir, "main_victim.txt")
        with open(victim_path, "w", encoding="utf-8") as fh:
            fh.write("UNTOUCHED_MAIN\n")
        os.symlink(victim_path, jsonl_path)

        bssid = "02:00:00:00:06:01"
        responses = {
            "SIGNAL_POLL": "RSSI=-50\nFREQUENCY=5180\n",
            "SCAN_RESULTS": (
                "bssid / frequency / signal level / flags / ssid\n"
                f"{bssid}\t5180\t-53\t[WPA2-PSK-CCMP][ESS]\tMainEvAP\n"
            ),
            f"BSS {bssid}": f"bssid={bssid}\nfreq=5180\nlevel=-53\nssid=MainEvAP\n",
        }
        server = _FakeWpaServer(sock_path, responses)
        server.start()
        try:
            real_probe_once = wifi_phy_probe.probe_once
            cycle_count = 0

            def _stepping_probe_once(*args, **kwargs):
                nonlocal cycle_count
                cycle_count += 1
                if cycle_count == 3 and os.path.islink(jsonl_path):
                    os.unlink(jsonl_path)
                res = real_probe_once(*args, **kwargs)
                return res

            def _sleep_and_stop(_s):
                if cycle_count >= 3:
                    os.kill(os.getpid(), signal.SIGTERM)

            buf = io.StringIO()
            with (
                mock.patch.object(wifi_phy_probe, "probe_once", side_effect=_stepping_probe_once),
                mock.patch.object(wifi_phy_probe.time, "sleep", side_effect=_sleep_and_stop),
                contextlib.redirect_stdout(buf),
            ):
                rc = wifi_phy_probe.main(
                    [
                        "--sock",
                        sock_path,
                        "--db",
                        db_path,
                        "--lockfile",
                        lock_path,
                        "--jsonl",
                        jsonl_path,
                        "--interval",
                        "0.5",
                        "--timeout",
                        "0.5",
                        "--max-bss",
                        "2",
                    ]
                )
            self.assertEqual(rc, 0)
            lines = [ln for ln in buf.getvalue().splitlines() if ln.startswith("[wifi_phy_probe]")]
            self.assertEqual(len(lines), 3)
            self.assertIn("event_log=DEGRADED", lines[0])
            self.assertIn("event_log_reason=EVENT_LOG_UNSAFE_SYMLINK", lines[0])
            self.assertIn("event_log_dropped=1", lines[0])
            self.assertIn("event_log=DEGRADED", lines[1])
            self.assertIn("event_log_reason=EVENT_LOG_UNSAFE_SYMLINK", lines[1])
            self.assertIn("event_log_dropped=2", lines[1])
            self.assertIn("event_log=OK", lines[2])
            self.assertIn("event_log_dropped=2", lines[2])

            conn = wifi_phy_probe.init_lab_db(db_path)
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM probe_cycles").fetchone()[0], 3)
            finally:
                conn.close()
            with open(jsonl_path, "r", encoding="utf-8") as fh:
                self.assertEqual(len(fh.readlines()), 1)
            with open(victim_path, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "UNTOUCHED_MAIN\n")
        finally:
            server.stop()

    def test_sentinel_only_bss_reports_standby_no_live_wifi(self):
        sock_path = os.path.join(self.tmpdir, "sentinel_bss_wlan0")
        db_path = os.path.join(self.tmpdir, "sentinel_bss.db")
        bssid_a = "02:00:00:00:07:01"
        bssid_b = "02:00:00:00:07:02"
        responses = {
            "SIGNAL_POLL": "FAIL\n",
            "SCAN_RESULTS": (
                "bssid / frequency / signal level / flags / ssid\n"
                f"{bssid_a}\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tSentinelAP\n"
            ),
            f"BSS {bssid_a}": (
                f"bssid={bssid_a}\n"
                "freq=5180\n"
                "level=-9999\n"
                "noise=9999\n"
                "ssid=SentinelAP\n"
            ),
        }
        server = _FakeWpaServer(sock_path, responses)
        server.start()
        conn = wifi_phy_probe.init_lab_db(db_path)
        try:
            # 1. Failing SIGNAL_POLL + sentinel-only BSS -> STANDBY / NO_LIVE_WIFI
            cycle = wifi_phy_probe.probe_once(sock_path=sock_path, db_conn=conn, timeout=0.5)
            self.assertEqual(cycle["status"], "STANDBY")
            self.assertEqual(cycle["reason"], "NO_LIVE_WIFI")
            self.assertEqual(cycle["bss_count"], 1)
            self.assertIsNone(cycle["bss"][0]["rssi"])
            self.assertIsNone(cycle["bss"][0]["noise"])
            self.assertEqual(
                conn.execute("SELECT status, bss_count FROM probe_cycles").fetchone(),
                ("STANDBY", 1),
            )
            self.assertEqual(
                conn.execute("SELECT rssi, noise FROM bss_phy").fetchone(),
                (None, None),
            )

            # 2. Sentinel-only BSS followed by mid-cycle transport error -> STANDBY
            responses["SCAN_RESULTS"] = (
                "bssid / frequency / signal level / flags / ssid\n"
                f"{bssid_a}\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tSentinelAP\n"
                f"{bssid_b}\t5180\t-58\t[WPA2-PSK-CCMP][ESS]\tTimeoutAP\n"
            )
            responses[f"BSS {bssid_b}"] = None
            cycle_err = wifi_phy_probe.probe_once(sock_path=sock_path, db_conn=conn, timeout=0.08)
            self.assertEqual(cycle_err["status"], "STANDBY")
            self.assertEqual(cycle_err["reason"], "WPA_CTRL_UNRESPONSIVE")
            self.assertEqual(cycle_err["bss_count"], 1)

            # 3. Valid noise alone on a BSS record still qualifies as LIVE
            responses["SCAN_RESULTS"] = (
                "bssid / frequency / signal level / flags / ssid\n"
                f"{bssid_a}\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tNoiseOnlyAP\n"
            )
            responses[f"BSS {bssid_a}"] = (
                f"bssid={bssid_a}\n"
                "freq=5180\n"
                "level=0\n"
                "noise=-92\n"
                "ssid=NoiseOnlyAP\n"
            )
            cycle_noise = wifi_phy_probe.probe_once(sock_path=sock_path, db_conn=conn, timeout=0.5)
            self.assertEqual(cycle_noise["status"], "LIVE")
            self.assertEqual(cycle_noise["reason"], "OK")
            self.assertIsNone(cycle_noise["bss"][0]["rssi"])
            self.assertEqual(cycle_noise["bss"][0]["noise"], -92)
        finally:
            conn.close()
            server.stop()

    def test_probe_once_deduplicates_and_filters_scan_results_before_bss_queries(self):
        sock_path = os.path.join(self.tmpdir, "dedup_wlan0")
        db_path = os.path.join(self.tmpdir, "dedup.db")
        bssid_1_upper = "AA:BB:CC:DD:EE:01"
        bssid_1_lower = "aa:bb:cc:dd:ee:01"
        bssid_bad = "AA:BB:CC:DD:EE:02"
        bssid_2 = "AA:BB:CC:DD:EE:03"
        responses = {
            "SIGNAL_POLL": "RSSI=-50\nFREQUENCY=5180\n",
            "SCAN_RESULTS": (
                "bssid / frequency / signal level / flags / ssid\n"
                f"{bssid_1_upper}\t5180\t-52\t[WPA2-PSK-CCMP][ESS]\tAP1\n"
                f"{bssid_1_lower}\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tAP1_Dup\n"
                f"{bssid_bad}\t5180\t-9999\t[WPA2-PSK-CCMP][ESS]\tSentinelAP\n"
                f"{bssid_2}\t2437\t-63\t[WPA2-PSK-CCMP][ESS]\tAP2\n"
                f"{bssid_2.lower()}\t2437\t-64\t[WPA2-PSK-CCMP][ESS]\tAP2_Dup\n"
            ),
            f"BSS {bssid_1_upper}": f"bssid={bssid_1_upper}\nfreq=5180\nlevel=-52\nssid=AP1\n",
            f"BSS {bssid_2}": f"bssid={bssid_2}\nfreq=2437\nlevel=-63\nssid=AP2\n",
        }
        server = _FakeWpaServer(sock_path, responses)
        server.start()
        conn = wifi_phy_probe.init_lab_db(db_path)
        try:
            cycle = wifi_phy_probe.probe_once(sock_path=sock_path, db_conn=conn, timeout=0.5)
            self.assertEqual(cycle["status"], "LIVE")
            self.assertEqual(cycle["bss_count"], 2)
            self.assertEqual(
                server.received_commands,
                ["SIGNAL_POLL", "SCAN_RESULTS", f"BSS {bssid_1_upper}", f"BSS {bssid_2}"],
            )
            rows = conn.execute("SELECT bssid, rssi FROM bss_phy ORDER BY rowid").fetchall()
            self.assertEqual(rows, [(bssid_1_upper, -52), (bssid_2, -63)])
        finally:
            conn.close()
            server.stop()

    def test_probe_once_max_bss_zero_and_invalid_bounds(self):
        sock_path = os.path.join(self.tmpdir, "max_bss_wlan0")
        bssid = "02:00:00:00:08:01"
        responses = {
            "SIGNAL_POLL": "RSSI=-48\nFREQUENCY=5180\n",
            "SCAN_RESULTS": (
                "bssid / frequency / signal level / flags / ssid\n"
                f"{bssid}\t5180\t-54\t[WPA2-PSK-CCMP][ESS]\tZeroMaxAP\n"
            ),
            f"BSS {bssid}": f"bssid={bssid}\nfreq=5180\nlevel=-54\nssid=ZeroMaxAP\n",
        }
        server = _FakeWpaServer(sock_path, responses)
        server.start()
        try:
            cycle = wifi_phy_probe.probe_once(sock_path=sock_path, timeout=0.5, max_bss=0)
            self.assertEqual(cycle["status"], "LIVE")
            self.assertEqual(cycle["reason"], "OK")
            self.assertEqual(cycle["bss_count"], 0)
            self.assertEqual(server.received_commands, ["SIGNAL_POLL", "SCAN_RESULTS"])
        finally:
            server.stop()

        missing_sock = os.path.join(self.tmpdir, "absent_bounds_wlan0")
        for bad_max_bss in (-1, -10, True, False, 1.5, "abc"):
            with self.subTest(bad_max_bss=bad_max_bss):
                with self.assertRaises(ValueError):
                    wifi_phy_probe.probe_once(sock_path=missing_sock, max_bss=bad_max_bss)

        for bad_timeout in (0, -1.0, float("nan"), float("inf"), float("-inf"), True):
            with self.subTest(bad_timeout=bad_timeout):
                with self.assertRaises(ValueError):
                    wifi_phy_probe.probe_once(sock_path=missing_sock, timeout=bad_timeout)

    def test_wpa_ctrl_session_timeout_validation_and_overflow_handling(self):
        sock_path = os.path.join(self.tmpdir, "bounds_wlan0")
        responses = {"SIGNAL_POLL": "RSSI=-50\nFREQUENCY=5180\n"}
        server = _FakeWpaServer(sock_path, responses)
        server.start()
        try:
            for bad_timeout in (0, -0.5, float("nan"), float("inf"), float("-inf"), True, False):
                with self.subTest(init_timeout=bad_timeout):
                    with self.assertRaises(ValueError):
                        wifi_phy_probe.WpaCtrlSession(sock_path=sock_path, timeout=bad_timeout)

            with wifi_phy_probe.WpaCtrlSession(sock_path=sock_path, timeout=0.5) as session:
                for bad_timeout in (0, -1.0, float("nan"), float("inf"), float("-inf"), True):
                    with self.subTest(cmd_timeout=bad_timeout):
                        with self.assertRaises(ValueError):
                            session.cmd("SIGNAL_POLL", timeout=bad_timeout)

                # Huge finite timeout triggers OverflowError in socket.settimeout() and degrades cleanly
                st_cmd, pl_cmd = session.cmd("SIGNAL_POLL", timeout=1e300)
                self.assertEqual(st_cmd, "STANDBY")
                self.assertTrue(pl_cmd.startswith("ERR "))

            # OverflowError during open() is caught, socket cleaned up, and cmd() returns STANDBY
            with wifi_phy_probe.WpaCtrlSession(sock_path=sock_path, timeout=1e300) as session:
                self.assertIsNone(session._sock)
                st_open, pl_open = session.cmd("SIGNAL_POLL")
                self.assertEqual(st_open, "STANDBY")
                self.assertTrue(pl_open.startswith("ERR "))
        finally:
            server.stop()

    def test_main_cli_numeric_bounds_validation(self):
        sock_path = os.path.join(self.tmpdir, "cli_bounds_wlan0")
        db_path = os.path.join(self.tmpdir, "cli_bounds.db")
        lock_path = os.path.join(self.tmpdir, "cli_bounds.lock")

        invalid_flag_cases = [
            ["--timeout", "0"],
            ["--timeout", "-1"],
            ["--timeout", "nan"],
            ["--timeout", "inf"],
            ["--timeout", "-inf"],
            ["--interval", "0"],
            ["--interval", "-0.5"],
            ["--interval", "nan"],
            ["--interval", "inf"],
            ["--prune-interval", "0"],
            ["--prune-interval", "-5"],
            ["--prune-interval", "nan"],
            ["--prune-interval", "inf"],
            ["--duration", "-1"],
            ["--duration", "nan"],
            ["--duration", "inf"],
            ["--duration", "-inf"],
            ["--retention-s", "-1"],
            ["--retention-s", "nan"],
            ["--retention-s", "inf"],
            ["--max-bss", "-1"],
            ["--max-bss", "1.5"],
            ["--max-bss", "nan"],
            ["--jsonl-max-bytes", "0"],
            ["--jsonl-max-bytes", "511"],
            ["--jsonl-max-bytes", "-1"],
            ["--jsonl-max-bytes", "1.5"],
            ["--jsonl-max-bytes", "nan"],
            ["--jsonl-backups", "-1"],
            ["--jsonl-backups", "1.5"],
            ["--jsonl-backups", "nan"],
            ["--max-db-bytes", "-1"],
            ["--max-db-bytes", "1.5"],
            ["--max-db-bytes", "nan"],
        ]
        for flags in invalid_flag_cases:
            with self.subTest(flags=flags):
                stderr_buf = io.StringIO()
                with contextlib.redirect_stderr(stderr_buf):
                    with self.assertRaises(SystemExit) as ctx:
                        wifi_phy_probe.main(
                            [
                                "--sock",
                                sock_path,
                                "--db",
                                db_path,
                                "--lockfile",
                                lock_path,
                                "--once",
                                *flags,
                            ]
                        )
                self.assertEqual(ctx.exception.code, 2)
                self.assertFalse(os.path.exists(lock_path))
                self.assertFalse(os.path.exists(db_path))

        # Valid boundary values: --max-bss 0, --duration 0, --retention-s 0,
        # --jsonl-max-bytes 512, --jsonl-backups 0, --max-db-bytes 0
        jsonl_path = os.path.join(self.tmpdir, "cli_bounds.jsonl")
        bssid = "02:00:00:00:09:01"
        responses = {
            "SIGNAL_POLL": "RSSI=-49\nFREQUENCY=5180\n",
            "SCAN_RESULTS": (
                "bssid / frequency / signal level / flags / ssid\n"
                f"{bssid}\t5180\t-52\t[WPA2-PSK-CCMP][ESS]\tCliBoundAP\n"
            ),
            f"BSS {bssid}": f"bssid={bssid}\nfreq=5180\nlevel=-52\nssid=CliBoundAP\n",
        }
        server = _FakeWpaServer(sock_path, responses)
        server.start()
        try:
            stdout_buf = io.StringIO()
            with contextlib.redirect_stdout(stdout_buf):
                rc = wifi_phy_probe.main(
                    [
                        "--sock",
                        sock_path,
                        "--db",
                        db_path,
                        "--lockfile",
                        lock_path,
                        "--jsonl",
                        jsonl_path,
                        "--jsonl-max-bytes",
                        "512",
                        "--jsonl-backups",
                        "0",
                        "--max-db-bytes",
                        "0",
                        "--max-bss",
                        "0",
                        "--duration",
                        "0",
                        "--retention-s",
                        "0",
                        "--timeout",
                        "0.5",
                        "--interval",
                        "0.5",
                        "--prune-interval",
                        "1.0",
                        "--once",
                    ]
                )
            self.assertEqual(rc, 0)
            stdout_text = stdout_buf.getvalue()
            self.assertIn("status=LIVE bss=0", stdout_text)
            self.assertIn("event_log=DEGRADED", stdout_text)
            self.assertIn("event_log_reason=EVENT_LOG_RECORD_TOO_LARGE", stdout_text)
            self.assertEqual(server.received_commands, ["SIGNAL_POLL", "SCAN_RESULTS"])
            self.assertFalse(os.path.exists(jsonl_path))
        finally:
            server.stop()

    def test_main_startup_failure_restores_signals_and_releases_lock(self):
        sock_path = os.path.join(self.tmpdir, "startup_fail_wlan0")
        db_path = os.path.join(self.tmpdir, "startup_fail.db")
        lock_path = os.path.join(self.tmpdir, "startup_fail.lock")
        jsonl_path = os.path.join(self.tmpdir, "startup_fail.jsonl")

        orig_sigint = signal.getsignal(signal.SIGINT)
        orig_sigterm = signal.getsignal(signal.SIGTERM)

        with self.subTest(failure="RotatingJsonlWriter"):
            with mock.patch.object(
                wifi_phy_probe,
                "RotatingJsonlWriter",
                side_effect=ValueError("simulated writer init failure"),
            ):
                with self.assertRaisesRegex(ValueError, "simulated writer init failure"):
                    wifi_phy_probe.main(
                        [
                            "--sock",
                            sock_path,
                            "--db",
                            db_path,
                            "--lockfile",
                            lock_path,
                            "--jsonl",
                            jsonl_path,
                            "--once",
                        ]
                    )
            self.assertEqual(signal.getsignal(signal.SIGINT), orig_sigint)
            self.assertEqual(signal.getsignal(signal.SIGTERM), orig_sigterm)
            probe_lock = wifi_phy_probe.LabInstanceLock(lock_path)
            res = probe_lock.try_acquire()
            try:
                self.assertTrue(res.acquired, "lock leaked after RotatingJsonlWriter failure")
            finally:
                probe_lock.release()

        with self.subTest(failure="init_lab_db"):
            with mock.patch.object(
                wifi_phy_probe,
                "init_lab_db",
                side_effect=RuntimeError("simulated db init failure"),
            ):
                with self.assertRaisesRegex(RuntimeError, "simulated db init failure"):
                    wifi_phy_probe.main(
                        [
                            "--sock",
                            sock_path,
                            "--db",
                            db_path,
                            "--lockfile",
                            lock_path,
                            "--once",
                        ]
                    )
            self.assertEqual(signal.getsignal(signal.SIGINT), orig_sigint)
            self.assertEqual(signal.getsignal(signal.SIGTERM), orig_sigterm)
            probe_lock = wifi_phy_probe.LabInstanceLock(lock_path)
            res = probe_lock.try_acquire()
            try:
                self.assertTrue(res.acquired, "lock leaked after init_lab_db failure")
            finally:
                probe_lock.release()

    def test_main_cleanup_error_still_restores_signals_and_releases_lock(self):
        sock_path = os.path.join(self.tmpdir, "cleanup_err_wlan0")
        db_path = os.path.join(self.tmpdir, "cleanup_err.db")
        lock_path = os.path.join(self.tmpdir, "cleanup_err.lock")

        orig_sigint = signal.getsignal(signal.SIGINT)
        orig_sigterm = signal.getsignal(signal.SIGTERM)

        with self.subTest(failure="conn_close"):
            fake_conn = mock.MagicMock()
            fake_conn.close.side_effect = RuntimeError("simulated close failure")
            with (
                mock.patch.object(wifi_phy_probe, "init_lab_db", return_value=fake_conn),
                mock.patch.object(
                    wifi_phy_probe,
                    "probe_once",
                    side_effect=RuntimeError("simulated probe failure"),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "simulated close failure"):
                    wifi_phy_probe.main(
                        [
                            "--sock",
                            sock_path,
                            "--db",
                            db_path,
                            "--lockfile",
                            lock_path,
                            "--once",
                        ]
                    )
            self.assertEqual(signal.getsignal(signal.SIGINT), orig_sigint)
            self.assertEqual(signal.getsignal(signal.SIGTERM), orig_sigterm)
            probe_lock = wifi_phy_probe.LabInstanceLock(lock_path)
            res = probe_lock.try_acquire()
            try:
                self.assertTrue(res.acquired, "lock leaked after conn.close() failure")
            finally:
                probe_lock.release()

        with self.subTest(failure="signal_restore"):
            real_signal = signal.signal
            restore_calls = []

            def flaky_signal(sig, handler):
                if handler in (orig_sigint, orig_sigterm):
                    restore_calls.append(sig)
                    if sig == signal.SIGTERM:
                        real_signal(sig, handler)
                        raise OSError("simulated signal restore failure")
                return real_signal(sig, handler)

            with (
                mock.patch.object(wifi_phy_probe.signal, "signal", side_effect=flaky_signal),
                mock.patch.object(
                    wifi_phy_probe,
                    "init_lab_db",
                    side_effect=RuntimeError("simulated db init failure"),
                ),
            ):
                with self.assertRaisesRegex(OSError, "simulated signal restore failure"):
                    wifi_phy_probe.main(
                        [
                            "--sock",
                            sock_path,
                            "--db",
                            db_path,
                            "--lockfile",
                            lock_path,
                            "--once",
                        ]
                    )
            self.assertIn(signal.SIGINT, restore_calls)
            self.assertIn(signal.SIGTERM, restore_calls)
            self.assertEqual(signal.getsignal(signal.SIGINT), orig_sigint)
            self.assertEqual(signal.getsignal(signal.SIGTERM), orig_sigterm)
            probe_lock = wifi_phy_probe.LabInstanceLock(lock_path)
            res = probe_lock.try_acquire()
            try:
                self.assertTrue(res.acquired, "lock leaked after signal.signal() failure")
            finally:
                probe_lock.release()


class TestWifiPhyProbeAudit(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="wphy_audit_")

    def _assert_audit_schema(self, report):
        expected_top = {
            "schema_version",
            "mode",
            "read_only",
            "ts",
            "status",
            "reason",
            "interface",
            "latency_ms",
            "capabilities",
            "unverified_prima_fields",
            "con_mode",
            "probes",
        }
        self.assertEqual(set(report.keys()), expected_top)
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["mode"], "audit")
        self.assertIs(report["read_only"], True)
        self.assertIn(report["status"], ("LIVE", "STANDBY"))
        self.assertIsInstance(report["latency_ms"], float)
        self.assertGreaterEqual(report["latency_ms"], 0.0)

        # Every UNVERIFIED_PRIMA_FIELDS key must be present with OBSERVED or ABSENT
        self.assertEqual(
            list(report["capabilities"].keys()),
            list(wifi_phy_probe.UNVERIFIED_PRIMA_FIELDS.keys()),
        )
        self.assertEqual(
            list(report["unverified_prima_fields"].keys()),
            list(wifi_phy_probe.UNVERIFIED_PRIMA_FIELDS.keys()),
        )
        for field, entry in report["capabilities"].items():
            self.assertIn(entry["status"], ("OBSERVED", "ABSENT"))
            self.assertIsInstance(entry["sources"], list)
            self.assertEqual(
                entry["unverified_note"],
                wifi_phy_probe.UNVERIFIED_PRIMA_FIELDS[field],
            )
            if entry["status"] == "OBSERVED":
                self.assertTrue(entry["sources"])
                self.assertEqual(report["unverified_prima_fields"][field], "OBSERVED")
            else:
                self.assertEqual(entry["sources"], [])
                self.assertTrue(
                    report["unverified_prima_fields"][field].startswith("STANDBY:")
                )

        # con_mode block
        con = report["con_mode"]
        self.assertEqual(
            set(con.keys()),
            {"status", "reason", "path", "exists", "readable", "writable", "value", "mode"},
        )
        self.assertIn(con["status"], ("LIVE", "STANDBY"))
        self.assertIsInstance(con["exists"], bool)
        self.assertIsInstance(con["readable"], bool)
        self.assertIsInstance(con["writable"], bool)

        # probes block
        probes = report["probes"]
        self.assertEqual(
            set(probes.keys()),
            {"wpa_supplicant", "iw_station_dump", "proc_wireless"},
        )
        self.assertIn(probes["wpa_supplicant"]["status"], ("LIVE", "STANDBY"))
        self.assertIn(probes["iw_station_dump"]["status"], ("LIVE", "STANDBY"))
        self.assertIn(probes["proc_wireless"]["status"], ("LIVE", "STANDBY"))

    def test_parse_and_probe_proc_wireless(self):
        proc_path = os.path.join(self.tmpdir, "wireless")
        # 1. Standard signed dBm with valid noise
        with open(proc_path, "w", encoding="utf-8") as fh:
            fh.write(
                "Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE\n"
                " face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22\n"
                " wlan0: 0000   58.  -52.  -95.        0      0      0      0      0        0\n"
            )
        live = wifi_phy_probe.probe_proc_wireless(proc_path, iface="wlan0")
        self.assertEqual(live["status"], "LIVE")
        self.assertEqual(live["reason"], "OK")
        self.assertEqual(live["rssi"], -52)
        self.assertEqual(live["noise"], -95)
        self.assertEqual(live["link_quality"], 58.0)

        # 2. WEXT unsigned 8-bit dBm level (204 -> -52) and unsupported noise (-256 -> None)
        with open(proc_path, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000   64.  204.  -256        0      0      0      0      0        0\n")
        wext = wifi_phy_probe.probe_proc_wireless(proc_path, iface="wlan0")
        self.assertEqual(wext["status"], "LIVE")
        self.assertEqual(wext["rssi"], -52)
        self.assertIsNone(wext["noise"])

        # 3. Disconnected sentinels -> STANDBY / WIFI_DISCONNECTED
        with open(proc_path, "w", encoding="utf-8") as fh:
            fh.write(" wlan0: 0000    0.    0.  -256        0      0      0      0      0        0\n")
        disc = wifi_phy_probe.probe_proc_wireless(proc_path, iface="wlan0")
        self.assertEqual(disc["status"], "STANDBY")
        self.assertEqual(disc["reason"], "WIFI_DISCONNECTED")
        self.assertIsNone(disc["rssi"])
        self.assertIsNone(disc["noise"])

        # 4. Missing interface -> STANDBY / INTERFACE_NOT_FOUND
        missing_if = wifi_phy_probe.probe_proc_wireless(proc_path, iface="wlan9")
        self.assertEqual(missing_if["status"], "STANDBY")
        self.assertEqual(missing_if["reason"], "INTERFACE_NOT_FOUND")

        # 5. Missing file -> STANDBY / PROC_WIRELESS_UNAVAILABLE
        missing_file = wifi_phy_probe.probe_proc_wireless(
            os.path.join(self.tmpdir, "no_such_wireless"), iface="wlan0"
        )
        self.assertEqual(missing_file["status"], "STANDBY")
        self.assertEqual(missing_file["reason"], "PROC_WIRELESS_UNAVAILABLE")

        # 6. Symlink refusal -> STANDBY / UNSAFE_SYMLINK
        link_path = os.path.join(self.tmpdir, "wireless_link")
        os.symlink(proc_path, link_path)
        sym = wifi_phy_probe.probe_proc_wireless(link_path, iface="wlan0")
        self.assertEqual(sym["status"], "STANDBY")
        self.assertEqual(sym["reason"], "UNSAFE_SYMLINK")

    def test_parse_and_probe_iw_station_dump(self):
        sample_dump = (
            "Station aa:bb:cc:dd:ee:ff (on wlan0)\n"
            "\tinactive time:\t120 ms\n"
            "\tsignal:  \t-52 [-54, -56] dBm\n"
            "\tsignal avg:\t-53 dBm\n"
            "\ttx bitrate:\t433.3 MBit/s VHT-MCS 9 80MHz short GI VHT-NSS 1\n"
            "\trx bitrate:\t390.0 MBit/s VHT-MCS 8 40MHz VHT-NSS 1\n"
            "\tconnected time:\t3600 seconds\n"
        )
        from deck.lab.prima_con_mode import CommandResult

        def fake_runner_live(cmd, _timeout):
            self.assertEqual(cmd, ["iw", "dev", "wlan0", "station", "dump"])
            return CommandResult(returncode=0, stdout=sample_dump)

        live = wifi_phy_probe.probe_iw_station_dump(
            iface="wlan0", timeout=1.0, command_runner=fake_runner_live
        )
        self.assertEqual(live["status"], "LIVE")
        self.assertEqual(live["reason"], "OK")
        self.assertEqual(live["station_count"], 1)
        st = live["stations"][0]
        self.assertEqual(st["bssid"], "aa:bb:cc:dd:ee:ff")
        self.assertEqual(st["rssi"], -52)
        self.assertIsNone(st["noise"])
        self.assertEqual(st["width"], "80 MHz")
        self.assertEqual(st["inactive_ms"], 120)
        self.assertEqual(st["connected_time_s"], 3600)

        # Missing iw binary
        not_found = wifi_phy_probe.probe_iw_station_dump(
            iface="wlan0",
            timeout=1.0,
            command_runner=lambda _c, _t: CommandResult(returncode=127, stderr="NOT_FOUND:iw"),
        )
        self.assertEqual(not_found["status"], "STANDBY")
        self.assertEqual(not_found["reason"], "IW_NOT_FOUND")

        # Missing interface
        no_dev = wifi_phy_probe.probe_iw_station_dump(
            iface="wlan0",
            timeout=1.0,
            command_runner=lambda _c, _t: CommandResult(
                returncode=237, stderr="command failed: No such device (-19)"
            ),
        )
        self.assertEqual(no_dev["status"], "STANDBY")
        self.assertEqual(no_dev["reason"], "INTERFACE_NOT_FOUND")

        # Timeout
        timed_out = wifi_phy_probe.probe_iw_station_dump(
            iface="wlan0",
            timeout=1.0,
            command_runner=lambda _c, _t: CommandResult(returncode=124, timed_out=True),
        )
        self.assertEqual(timed_out["status"], "STANDBY")
        self.assertEqual(timed_out["reason"], "IW_TIMEOUT")

        # Empty output (not associated)
        empty = wifi_phy_probe.probe_iw_station_dump(
            iface="wlan0",
            timeout=1.0,
            command_runner=lambda _c, _t: CommandResult(returncode=0, stdout=""),
        )
        self.assertEqual(empty["status"], "STANDBY")
        self.assertEqual(empty["reason"], "NO_ASSOCIATED_STATION")

    def test_probe_con_mode_strictly_read_only(self):
        con_path = os.path.join(self.tmpdir, "con_mode")
        with open(con_path, "w", encoding="utf-8") as fh:
            fh.write("0\n")
        os.chmod(con_path, 0o644)
        before_stat = os.stat(con_path)

        rw = wifi_phy_probe.probe_con_mode(con_path)
        after_stat = os.stat(con_path)
        self.assertEqual(rw["status"], "LIVE")
        self.assertEqual(rw["reason"], "OK")
        self.assertIs(rw["exists"], True)
        self.assertIs(rw["readable"], True)
        self.assertIs(rw["writable"], True)
        self.assertEqual(rw["value"], 0)
        self.assertEqual(rw["mode"], "0o0644")
        # Confirm file was never modified
        self.assertEqual(before_stat.st_mtime_ns, after_stat.st_mtime_ns)
        with open(con_path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "0\n")

        # Read-only permissions (0444) -> readable=True, writable=False
        os.chmod(con_path, 0o444)
        try:
            ro = wifi_phy_probe.probe_con_mode(con_path)
            self.assertEqual(ro["status"], "LIVE")
            self.assertIs(ro["readable"], True)
            self.assertIs(ro["writable"], False)
            self.assertEqual(ro["value"], 0)
            self.assertEqual(ro["mode"], "0o0444")
        finally:
            os.chmod(con_path, 0o644)

        # Symlink refused
        link_path = os.path.join(self.tmpdir, "con_mode_link")
        os.symlink(con_path, link_path)
        sym = wifi_phy_probe.probe_con_mode(link_path)
        self.assertEqual(sym["status"], "STANDBY")
        self.assertEqual(sym["reason"], "UNSAFE_SYMLINK")
        self.assertIs(sym["readable"], False)
        self.assertIs(sym["writable"], False)
        self.assertIsNone(sym["value"])

        # Missing file
        missing = wifi_phy_probe.probe_con_mode(os.path.join(self.tmpdir, "missing_con_mode"))
        self.assertEqual(missing["status"], "STANDBY")
        self.assertEqual(missing["reason"], "CON_MODE_MISSING")
        self.assertIs(missing["exists"], False)
        self.assertIs(missing["readable"], False)
        self.assertIs(missing["writable"], False)
        self.assertIsNone(missing["value"])

    def test_audit_cli_populated_mock_fixtures(self):
        from deck.lab.prima_con_mode import CommandResult

        sock_path = os.path.join(self.tmpdir, "audit_wlan0")
        proc_path = os.path.join(self.tmpdir, "wireless")
        con_path = os.path.join(self.tmpdir, "con_mode")
        db_path = os.path.join(self.tmpdir, "should_not_exist.db")
        lock_path = os.path.join(self.tmpdir, "should_not_exist.lock")
        jsonl_path = os.path.join(self.tmpdir, "should_not_exist.jsonl")

        with open(proc_path, "w", encoding="utf-8") as fh:
            fh.write(
                "Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE\n"
                " face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22\n"
                " wlan0: 0000   62.  -51.  -94.        0      0      0      0      0        0\n"
            )
        with open(con_path, "w", encoding="utf-8") as fh:
            fh.write("0\n")
        os.chmod(con_path, 0o644)

        vht_80 = _make_tlv(192, bytes([1, 42, 0, 0, 0]))
        ext_cap = _make_tlv(127, bytes(8) + bytes([0x40]))
        ie_hex = (vht_80 + ext_cap).hex()
        bssid = "aa:bb:cc:dd:ee:01"
        responses = {
            "SIGNAL_POLL": "RSSI=-51\nNOISE=-94\nFREQUENCY=5180\nLINKSPEED=433\n",
            "SCAN_RESULTS": (
                "bssid / frequency / signal level / flags / ssid\n"
                f"{bssid}\t5180\t-54\t[WPA2-PSK-CCMP][ESS]\tAuditAP\n"
            ),
            f"BSS {bssid}": (
                f"bssid={bssid}\n"
                "freq=5180\n"
                "level=-54\n"
                "noise=-92\n"
                "age=4\n"
                "tsf=123456789\n"
                f"ie={ie_hex}\n"
                "ssid=AuditAP\n"
            ),
        }
        iw_stdout = (
            f"Station {bssid} (on wlan0)\n"
            "\tsignal:\t-51 dBm\n"
            "\ttx bitrate:\t433.3 MBit/s VHT-MCS 9 80MHz short GI VHT-NSS 1\n"
        )
        server = _FakeWpaServer(sock_path, responses)
        server.start()
        try:
            stdout_buf = io.StringIO()
            t0 = time.monotonic()
            with (
                mock.patch.object(
                    wifi_phy_probe,
                    "default_command_runner",
                    return_value=CommandResult(returncode=0, stdout=iw_stdout),
                ),
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc = wifi_phy_probe.main(
                    [
                        "--audit",
                        "--sock",
                        sock_path,
                        "--iface",
                        "wlan0",
                        "--proc-wireless",
                        proc_path,
                        "--con-mode-path",
                        con_path,
                        "--db",
                        db_path,
                        "--lockfile",
                        lock_path,
                        "--jsonl",
                        jsonl_path,
                        "--timeout",
                        "1.0",
                    ]
                )
            elapsed = time.monotonic() - t0
            self.assertEqual(rc, 0)
            self.assertLess(elapsed, 5.0)
            report = json.loads(stdout_buf.getvalue())
            self._assert_audit_schema(report)

            self.assertEqual(report["status"], "LIVE")
            self.assertEqual(report["reason"], "OK")
            self.assertEqual(report["interface"], "wlan0")

            # Verify OBSERVED vs ABSENT across all UNVERIFIED_PRIMA_FIELDS
            caps = report["capabilities"]
            self.assertEqual(caps["noise"]["status"], "OBSERVED")
            self.assertEqual(caps["noise"]["sources"], ["signal_poll", "bss", "proc_wireless"])
            self.assertEqual(caps["snr"]["status"], "ABSENT")
            self.assertEqual(caps["snr"]["sources"], [])
            self.assertEqual(caps["age"]["status"], "OBSERVED")
            self.assertEqual(caps["age"]["sources"], ["bss"])
            self.assertEqual(caps["tsf"]["status"], "OBSERVED")
            self.assertEqual(caps["tsf"]["sources"], ["bss"])
            self.assertEqual(caps["width"]["status"], "OBSERVED")
            self.assertEqual(caps["width"]["sources"], ["bss", "iw_station_dump"])
            self.assertEqual(caps["ie"]["status"], "OBSERVED")
            self.assertEqual(caps["ftm_responder"]["status"], "OBSERVED")
            self.assertEqual(caps["ftm_initiator"]["status"], "OBSERVED")

            # con_mode populated and read-only
            self.assertEqual(report["con_mode"]["status"], "LIVE")
            self.assertIs(report["con_mode"]["readable"], True)
            self.assertIs(report["con_mode"]["writable"], True)
            self.assertEqual(report["con_mode"]["value"], 0)

            # Strictly read-only: no DB, JSONL, or lockfile created
            self.assertFalse(os.path.exists(db_path))
            self.assertFalse(os.path.exists(lock_path))
            self.assertFalse(os.path.exists(jsonl_path))
        finally:
            server.stop()

    def test_audit_cli_missing_interface_standby(self):
        from deck.lab.prima_con_mode import CommandResult

        missing_sock = os.path.join(self.tmpdir, "missing_wlan0")
        missing_proc = os.path.join(self.tmpdir, "missing_wireless")
        missing_con = os.path.join(self.tmpdir, "missing_con_mode")
        db_path = os.path.join(self.tmpdir, "standby_should_not_exist.db")
        lock_path = os.path.join(self.tmpdir, "standby_should_not_exist.lock")

        stdout_buf = io.StringIO()
        with (
            mock.patch.object(
                wifi_phy_probe,
                "default_command_runner",
                return_value=CommandResult(
                    returncode=237, stderr="command failed: No such device (-19)"
                ),
            ),
            contextlib.redirect_stdout(stdout_buf),
        ):
            rc = wifi_phy_probe.main(
                [
                    "--audit",
                    "--sock",
                    missing_sock,
                    "--iface",
                    "wlan0",
                    "--proc-wireless",
                    missing_proc,
                    "--con-mode-path",
                    missing_con,
                    "--db",
                    db_path,
                    "--lockfile",
                    lock_path,
                    "--timeout",
                    "0.5",
                ]
            )
        self.assertEqual(rc, 0)
        report = json.loads(stdout_buf.getvalue())
        self._assert_audit_schema(report)

        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], "NO_LIVE_WIFI_SOURCES")
        for field in wifi_phy_probe.UNVERIFIED_PRIMA_FIELDS:
            self.assertEqual(report["capabilities"][field]["status"], "ABSENT")
            self.assertEqual(report["capabilities"][field]["sources"], [])
            self.assertTrue(report["unverified_prima_fields"][field].startswith("STANDBY:"))

        self.assertEqual(report["con_mode"]["status"], "STANDBY")
        self.assertEqual(report["con_mode"]["reason"], "CON_MODE_MISSING")
        self.assertIs(report["con_mode"]["exists"], False)
        self.assertIs(report["con_mode"]["readable"], False)
        self.assertIs(report["con_mode"]["writable"], False)
        self.assertIsNone(report["con_mode"]["value"])

        self.assertEqual(report["probes"]["wpa_supplicant"]["status"], "STANDBY")
        self.assertEqual(
            report["probes"]["wpa_supplicant"]["reason"], "WPA_SOCKET_MOUNT_MISSING"
        )
        self.assertEqual(report["probes"]["iw_station_dump"]["status"], "STANDBY")
        self.assertEqual(
            report["probes"]["iw_station_dump"]["reason"], "INTERFACE_NOT_FOUND"
        )
        self.assertEqual(report["probes"]["proc_wireless"]["status"], "STANDBY")
        self.assertEqual(
            report["probes"]["proc_wireless"]["reason"], "PROC_WIRELESS_UNAVAILABLE"
        )
        self.assertFalse(os.path.exists(db_path))
        self.assertFalse(os.path.exists(lock_path))

    def test_audit_cli_rejects_invalid_interface_name(self):
        for bad_iface in ("../wlan0", "-dev", "wlan 0"):
            with self.subTest(iface=bad_iface):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        wifi_phy_probe.main(["--audit", "--iface", bad_iface])
                self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
