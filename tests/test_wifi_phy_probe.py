#!/usr/bin/env python3
"""Offline unit tests for deck/lab/wifi_phy_probe.py."""

import json
import os
import shutil
import socket
import subprocess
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


class TestWifiPhyHardwareCapabilitiesAndEvidence(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="wphy_hw_")
        self.sys_root = os.path.join(self.tmpdir, "sys")
        os.makedirs(self.sys_root, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_probe_prima_con_mode_read_only_states(self):
        # 1. Absent con_mode
        absent = wifi_phy_probe.probe_prima_con_mode(sys_root=self.sys_root)
        self.assertFalse(absent["exists"])
        self.assertIsNone(absent["value"])
        self.assertFalse(absent["root_writable"])
        self.assertFalse(absent["monitor_mode_active"])
        self.assertEqual(absent["status"], "ABSENT")

        # 2. Present with value 0 and root-writable (0o644)
        con_mode_path = os.path.join(
            self.sys_root, "module", "wlan", "parameters", "con_mode"
        )
        os.makedirs(os.path.dirname(con_mode_path), exist_ok=True)
        with open(con_mode_path, "w", encoding="utf-8") as fh:
            fh.write("0\n")
        os.chmod(con_mode_path, 0o644)
        before_stat = os.stat(con_mode_path)

        obs_sta = wifi_phy_probe.probe_prima_con_mode(sys_root=self.sys_root)
        after_stat = os.stat(con_mode_path)
        self.assertTrue(obs_sta["exists"])
        self.assertEqual(obs_sta["value"], 0)
        self.assertTrue(obs_sta["root_writable"])
        self.assertFalse(obs_sta["monitor_mode_active"])
        self.assertEqual(obs_sta["status"], "OBSERVED")
        # Strictly read-only: content and mtime unchanged
        self.assertEqual(before_stat.st_mtime_ns, after_stat.st_mtime_ns)
        with open(con_mode_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "0\n")

        # 3. Present with value 4 (monitor mode) and read-only (0o444)
        with open(con_mode_path, "w", encoding="utf-8") as fh:
            fh.write("4\n")
        os.chmod(con_mode_path, 0o444)
        try:
            obs_mon = wifi_phy_probe.probe_prima_con_mode(sys_root=self.sys_root)
            self.assertTrue(obs_mon["exists"])
            self.assertEqual(obs_mon["value"], 4)
            self.assertFalse(obs_mon["root_writable"])
            self.assertTrue(obs_mon["monitor_mode_active"])
            self.assertEqual(obs_mon["status"], "OBSERVED")
        finally:
            os.chmod(con_mode_path, 0o644)

    def test_probe_wireless_interfaces_and_usb_monitor_dongle(self):
        # Single primary wlan0 + loaded ath9k_htc driver with NO bound device -> no dual-radio yet
        wlan0 = os.path.join(self.sys_root, "class", "net", "wlan0")
        os.makedirs(os.path.join(wlan0, "wireless"), exist_ok=True)
        with open(os.path.join(wlan0, "type"), "w", encoding="utf-8") as fh:
            fh.write("1\n")
        with open(os.path.join(wlan0, "operstate"), "w", encoding="utf-8") as fh:
            fh.write("up\n")
        # Non-wireless eth0 must be ignored
        eth0 = os.path.join(self.sys_root, "class", "net", "eth0")
        os.makedirs(eth0, exist_ok=True)
        with open(os.path.join(eth0, "type"), "w", encoding="utf-8") as fh:
            fh.write("1\n")

        ath_drv = os.path.join(self.sys_root, "bus", "usb", "drivers", "ath9k_htc")
        os.makedirs(ath_drv, exist_ok=True)
        for ctrl in ("bind", "unbind", "uevent"):
            with open(os.path.join(ath_drv, ctrl), "w", encoding="utf-8") as fh:
                fh.write("")

        single = wifi_phy_probe.probe_wireless_interfaces_and_usb(sys_root=self.sys_root)
        self.assertEqual([i["name"] for i in single["wireless_interfaces"]], ["wlan0"])
        self.assertEqual(single["secondary_wireless_interfaces"], [])
        self.assertEqual(single["monitor_interfaces"], [])
        self.assertFalse(single["dual_radio_available"])
        self.assertEqual(len(single["usb_monitor_drivers"]), 1)
        self.assertEqual(single["usb_monitor_drivers"][0]["driver"], "ath9k_htc")
        self.assertEqual(single["usb_monitor_drivers"][0]["bound_devices"], [])

        # Attach AR9271 USB dongle (bound device + secondary wlan1 + radiotap mon0)
        os.makedirs(os.path.join(ath_drv, "1-1:1.0"), exist_ok=True)
        wlan1 = os.path.join(self.sys_root, "class", "net", "wlan1")
        os.makedirs(os.path.join(wlan1, "phy80211"), exist_ok=True)
        os.makedirs(os.path.join(wlan1, "device"), exist_ok=True)
        os.symlink(ath_drv, os.path.join(wlan1, "device", "driver"))
        with open(os.path.join(wlan1, "type"), "w", encoding="utf-8") as fh:
            fh.write("1\n")

        mon0 = os.path.join(self.sys_root, "class", "net", "mon0")
        os.makedirs(mon0, exist_ok=True)
        with open(os.path.join(mon0, "type"), "w", encoding="utf-8") as fh:
            fh.write("803\n")

        dual = wifi_phy_probe.probe_wireless_interfaces_and_usb(sys_root=self.sys_root)
        self.assertTrue(dual["dual_radio_available"])
        self.assertEqual(dual["secondary_wireless_interfaces"], ["mon0", "wlan1"])
        self.assertEqual(dual["monitor_interfaces"], ["mon0"])
        self.assertEqual(dual["usb_monitor_drivers"][0]["bound_devices"], ["1-1:1.0"])
        wlan1_entry = [i for i in dual["wireless_interfaces"] if i["name"] == "wlan1"][0]
        self.assertEqual(wlan1_entry["driver"], "ath9k_htc")
        self.assertTrue(wlan1_entry["is_usb"])
        self.assertTrue(wlan1_entry["is_secondary"])

    def test_iw_phy_parser_and_graceful_fallbacks(self):
        sample_iw = (
            "Wiphy phy0\n"
            "\tSupported interface modes:\n"
            "\t\t * IBSS\n"
            "\t\t * managed\n"
            "\t\t * AP\n"
            "\t\t * monitor\n"
            "\t\t * mesh point\n"
            "\tSupported extended features:\n"
            "\t\t * [ FTM_RESPONDER ]: enable FTM responder\n"
            "\t\t * [ FTM_INITIATOR ]: enable FTM initiator\n"
        )

        class _FakeProc:
            returncode = 0
            stdout = sample_iw

        obs = wifi_phy_probe.probe_iw_phy(runner=lambda *a, **kw: _FakeProc())
        self.assertTrue(obs["available"])
        self.assertEqual(obs["status"], "OBSERVED")
        self.assertEqual(obs["phy_count"], 1)
        self.assertTrue(obs["supports_monitor"])
        self.assertTrue(obs["supports_mesh"])
        self.assertTrue(obs["supports_ftm_responder"])
        self.assertTrue(obs["supports_ftm_initiator"])
        self.assertTrue(obs["supports_rtt_ftm"])

        # Missing iw binary -> graceful UNAVAILABLE
        def _raise_missing(*_a, **_kw):
            raise FileNotFoundError("iw")

        missing = wifi_phy_probe.probe_iw_phy(runner=_raise_missing)
        self.assertFalse(missing["available"])
        self.assertEqual(missing["status"], "UNAVAILABLE")
        self.assertEqual(missing["reason"], "iw_not_found")

        # Bounded timeout -> graceful TIMEOUT
        def _raise_timeout(*_a, **_kw):
            raise subprocess.TimeoutExpired(cmd=["iw", "phy"], timeout=0.5)

        timed_out = wifi_phy_probe.probe_iw_phy(timeout=0.5, runner=_raise_timeout)
        self.assertFalse(timed_out["available"])
        self.assertEqual(timed_out["status"], "TIMEOUT")
        self.assertEqual(timed_out["reason"], "iw_timeout")

    def test_probe_once_emits_hw_caps_and_prima_field_evidence_to_jsonl_and_sqlite(self):
        con_mode_path = os.path.join(
            self.sys_root, "module", "wlan", "parameters", "con_mode"
        )
        os.makedirs(os.path.dirname(con_mode_path), exist_ok=True)
        with open(con_mode_path, "w", encoding="utf-8") as fh:
            fh.write("0\n")
        os.chmod(con_mode_path, 0o644)

        sock_path = os.path.join(self.tmpdir, "wlan0")
        db_path = os.path.join(self.tmpdir, "wifi_phy.db")
        jsonl_path = os.path.join(self.tmpdir, "wifi_phy.jsonl")
        vht_80 = _make_tlv(192, bytes([1, 42, 0, 0, 0]))
        ext_cap = _make_tlv(127, bytes(8) + bytes([0x40]))
        responses = {
            "SIGNAL_POLL": "RSSI=-50\nNOISE=-93\nFREQUENCY=5180\n",
            "SCAN_RESULTS": (
                "bssid / frequency / signal level / flags / ssid\n"
                "aa:bb:cc:dd:ee:ff\t5180\t-52\t[WPA2-PSK-CCMP][ESS]\tLabAP\n"
            ),
            "BSS aa:bb:cc:dd:ee:ff": (
                "bssid=aa:bb:cc:dd:ee:ff\n"
                "freq=5180\n"
                "level=-52\n"
                "noise=-91\n"
                "age=4\n"
                "tsf=123456\n"
                f"ie={(vht_80 + ext_cap).hex()}\n"
                "ssid=LabAP\n"
            ),
        }
        server = _FakeWpaServer(sock_path, responses)
        server.start()
        conn = wifi_phy_probe.init_lab_db(db_path)
        try:
            cycle = wifi_phy_probe.probe_once(
                sock_path=sock_path,
                db_conn=conn,
                jsonl_path=jsonl_path,
                timeout=1.0,
                sys_root=self.sys_root,
                query_iw=False,
            )
            self.assertEqual(cycle["status"], "LIVE")
            self.assertTrue(cycle["hw_capabilities"]["prima_con_mode"]["exists"])
            self.assertEqual(cycle["hw_capabilities"]["prima_con_mode"]["value"], 0)
            self.assertTrue(cycle["hw_capabilities"]["prima_con_mode"]["root_writable"])
            self.assertEqual(cycle["hw_capabilities"]["iw_phy"]["status"], "SKIPPED")

            evidence = cycle["prima_field_evidence"]
            self.assertEqual(set(evidence.keys()), set(wifi_phy_probe.UNVERIFIED_PRIMA_FIELDS.keys()))
            self.assertEqual(evidence["noise"], "observed")
            self.assertEqual(evidence["age"], "observed")
            self.assertEqual(evidence["tsf"], "observed")
            self.assertEqual(evidence["width"], "observed")
            self.assertEqual(evidence["ie"], "observed")
            self.assertEqual(evidence["ftm_responder"], "observed")
            self.assertEqual(evidence["ftm_initiator"], "observed")
            self.assertEqual(evidence["snr"], "absent")

            # Verify SQLite persistence
            hw_row = conn.execute(
                "SELECT con_mode_exists, con_mode_value, con_mode_root_writable, dual_radio_available "
                "FROM hw_capabilities"
            ).fetchone()
            self.assertEqual(hw_row, (1, 0, 1, 0))
            ev_rows = dict(
                conn.execute("SELECT field, status FROM prima_field_evidence").fetchall()
            )
            self.assertEqual(ev_rows["noise"], "observed")
            self.assertEqual(ev_rows["snr"], "absent")
            self.assertEqual(len(ev_rows), 8)

            # Verify JSONL persistence contains both cycle evidence and hw_capabilities record
            with open(jsonl_path, "r", encoding="utf-8") as fh:
                lines = [json.loads(ln) for ln in fh if ln.strip()]
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[0]["prima_field_evidence"]["noise"], "observed")
            self.assertEqual(lines[0]["prima_field_evidence"]["snr"], "absent")
            self.assertEqual(lines[1]["record_type"], "hw_capabilities")
            self.assertTrue(lines[1]["hw_capabilities"]["prima_con_mode"]["exists"])
        finally:
            conn.close()
            server.stop()


if __name__ == "__main__":
    unittest.main()
