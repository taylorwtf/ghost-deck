"""Unit and integration tests for deck/lab/wifi_monitor_probe/."""

from __future__ import annotations

import ast
import gzip
import json
import os
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.wifi_monitor_probe import (
    ENV_OPT_IN,
    STATE_LIVE_MONITOR,
    STATE_LIVE_READY,
    STATE_STANDBY_FW_REJECTED,
    STATE_STANDBY_LOCK_CONTENTION,
    STATE_STANDBY_NO_KERNEL_DRIVER,
    STATE_STANDBY_NO_OOB_CONTROL,
    STATE_STANDBY_NO_USB_ADAPTER,
    STATE_STANDBY_OPT_IN_DISABLED,
    STATE_STANDBY_SYSFS_ABSENT,
    acquire_exclusive_lock,
    append_jsonl,
    release_exclusive_lock,
    write_json_atomic,
)
from deck.lab.wifi_monitor_probe.capture import (
    DLT_IEEE802_11_RADIO,
    PcapJsonlRing,
    capture_monitor_frames,
    inspect_pcap_file,
    parse_dot11_frame,
    parse_radiotap_dot11_packet,
    parse_radiotap_header,
)
from deck.lab.wifi_monitor_probe.gates import evaluate_all_gates
from deck.lab.wifi_monitor_probe.probe import run_probe
from deck.lab.wifi_monitor_probe.rollback import (
    RollbackSupervisor,
    check_oob_control_plane,
    read_con_mode,
)
from deck.lab.wifi_monitor_probe.usb_audit import (
    USB_DESC_STRUCT_FMT,
    parse_usb_device_descriptor,
    run_usb_audit,
)

LAB_DIR = REPO_ROOT / "deck" / "lab" / "wifi_monitor_probe"


def _make_usb_descriptor(vid: int, pid: int) -> bytes:
    return struct.pack(
        USB_DESC_STRUCT_FMT,
        18,
        0x01,
        0x0200,
        0x00,
        0x00,
        0x00,
        64,
        vid,
        pid,
        0x0100,
        1,
        2,
        3,
        1,
    )


def _build_radiotap(
    *,
    channel_mhz: int = 2437,
    rssi_dbm: int = -58,
    noise_dbm: int = -92,
    rate_500kbps: int = 2,
    flags: int = 0x00,
    extended_present: bool = False,
) -> bytes:
    """Build a valid IEEE 802.11 radiotap header with proper field alignment."""
    # Bits: 1 (flags), 2 (rate), 3 (channel), 5 (dbm_antsignal), 6 (dbm_antnoise)
    present0 = (1 << 1) | (1 << 2) | (1 << 3) | (1 << 5) | (1 << 6)
    if extended_present:
        present0 |= 1 << 31
    body = bytearray()
    # Header placeholder (8 bytes + optional 4-byte extended present word)
    hdr_prefix_len = 12 if extended_present else 8
    offset = hdr_prefix_len
    # Bit 1: flags (1 byte, align 1)
    body += struct.pack("<B", flags)
    offset += 1
    # Bit 2: rate (1 byte, align 1)
    body += struct.pack("<B", rate_500kbps)
    offset += 1
    # Bit 3: channel (4 bytes, align 2)
    if offset % 2:
        body += b"\x00"
        offset += 1
    body += struct.pack("<HH", channel_mhz, 0x00A0)
    offset += 4
    # Bit 5: rssi (1 signed byte, align 1)
    body += struct.pack("<b", rssi_dbm)
    offset += 1
    # Bit 6: noise (1 signed byte, align 1)
    body += struct.pack("<b", noise_dbm)
    offset += 1

    total_len = hdr_prefix_len + len(body)
    if extended_present:
        hdr = struct.pack("<BBHII", 0, 0, total_len, present0, 0)
    else:
        hdr = struct.pack("<BBHI", 0, 0, total_len, present0)
    return hdr + bytes(body)


def _mac_bytes(mac_str: str) -> bytes:
    return bytes(int(tok, 16) for tok in mac_str.split(":"))


def _build_mgmt_frame(
    *,
    subtype: int,
    dst: str = "ff:ff:ff:ff:ff:ff",
    src: str = "aa:bb:cc:dd:ee:01",
    bssid: str = "aa:bb:cc:dd:ee:01",
    ssid: Optional[str] = None,
    reason_code: Optional[int] = None,
) -> bytes:
    fc = (0 << 2) | (subtype << 4)
    hdr = (
        struct.pack("<HH", fc, 0)
        + _mac_bytes(dst)
        + _mac_bytes(src)
        + _mac_bytes(bssid)
        + struct.pack("<H", 0x0010)
    )
    payload = bytearray()
    if subtype in (8, 5):  # beacon / probe_resp: 12-byte fixed params
        payload += b"\x00" * 12
    if reason_code is not None and subtype in (10, 12):
        payload += struct.pack("<H", reason_code)
    if ssid is not None:
        raw_ssid = ssid.encode("utf-8")
        payload += bytes([0, len(raw_ssid)]) + raw_ssid
    return hdr + bytes(payload)


def _make_sample_packets() -> List[Tuple[float, bytes]]:
    t0 = 1766000000.0
    beacon = _build_radiotap(channel_mhz=2437, rssi_dbm=-52) + _build_mgmt_frame(
        subtype=8,
        dst="ff:ff:ff:ff:ff:ff",
        src="10:22:33:44:55:66",
        bssid="10:22:33:44:55:66",
        ssid="DeckLabAP",
    )
    probe_req = _build_radiotap(
        channel_mhz=2412, rssi_dbm=-64, extended_present=True
    ) + _build_mgmt_frame(
        subtype=4,
        dst="ff:ff:ff:ff:ff:ff",
        src="de:ad:be:ef:00:01",
        bssid="ff:ff:ff:ff:ff:ff",
        ssid="CorpGuest",
    )
    deauth = _build_radiotap(channel_mhz=5180, rssi_dbm=-71) + _build_mgmt_frame(
        subtype=12,
        dst="de:ad:be:ef:00:01",
        src="10:22:33:44:55:66",
        bssid="10:22:33:44:55:66",
        reason_code=7,
    )
    disassoc = _build_radiotap(channel_mhz=5180, rssi_dbm=-73) + _build_mgmt_frame(
        subtype=10,
        dst="de:ad:be:ef:00:01",
        src="10:22:33:44:55:66",
        bssid="10:22:33:44:55:66",
        reason_code=8,
    )
    return [
        (t0 + 0.1, beacon),
        (t0 + 0.2, probe_req),
        (t0 + 0.3, deauth),
        (t0 + 0.4, disassoc),
    ]


class TestPreflightAndGuardrails(unittest.TestCase):
    def test_opt_in_disabled_cli_exits_zero_and_writes_zero_frames(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            env = dict(os.environ)
            env.pop(ENV_OPT_IN, None)
            proc = subprocess.run(
                [
                    sys.executable,
                    str(LAB_DIR / "probe.py"),
                    "--out-dir",
                    str(out_dir),
                    "--json",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], STATE_STANDBY_OPT_IN_DISABLED)
            self.assertIsNone(payload["capture"])
            self.assertEqual(list(out_dir.glob("*.pcap")), [])
            self.assertEqual(list(out_dir.glob("wifi_mon_*.jsonl")), [])

    def test_lock_contention_returns_standby_lock_contention(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            lock_fd = acquire_exclusive_lock(out_dir / "wifi_monitor_probe.lock")
            self.assertIsNotNone(lock_fd)
            try:
                report = run_probe(
                    out_dir=out_dir,
                    env={ENV_OPT_IN: "1"},
                    oob_checker=lambda: {"oob_active": True, "transports": ["adb"]},
                )
                self.assertEqual(report["status"], STATE_STANDBY_LOCK_CONTENTION)
                self.assertIsNone(report["capture"])
            finally:
                release_exclusive_lock(lock_fd)

    def test_no_oob_control_plane_refuses_and_leaves_con_mode_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            con_mode = tmp / "con_mode"
            con_mode.write_text("0\n", encoding="ascii")
            out_dir = tmp / "out"

            # Fake empty /proc and /sys with SSH_CONNECTION set -> Wi-Fi LAN SSH only
            fake_proc = tmp / "proc"
            fake_proc.mkdir()
            oob = check_oob_control_plane(
                proc_root=str(fake_proc),
                net_sys_root=str(tmp / "no_net"),
                proc_net_dev=str(tmp / "no_dev"),
                usb_state_paths=(str(tmp / "no_usb_state"),),
                env={"SSH_CONNECTION": "192.168.1.10 50000 192.168.1.50 2222"},
                getprop_fn=lambda _k: "",
                ipv4_fn=lambda _if: [],
            )
            self.assertFalse(oob["oob_active"])
            self.assertTrue(oob["ssh_only_detected"])

            report = run_probe(
                con_mode_path=con_mode,
                out_dir=out_dir,
                env={ENV_OPT_IN: "1", "SSH_CONNECTION": "192.168.1.10 50000 192.168.1.50 2222"},
                oob_checker=lambda: oob,
            )
            self.assertEqual(report["status"], STATE_STANDBY_NO_OOB_CONTROL)
            self.assertEqual(read_con_mode(con_mode), 0)
            self.assertEqual(list(out_dir.glob("*.pcap")), [])

    def test_oob_accepts_active_usb_rndis_or_adbd_configured(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # Case A: USB RNDIS up with IPv4
            net_sys = tmp / "sys_net"
            (net_sys / "rndis0").mkdir(parents=True)
            (net_sys / "rndis0" / "operstate").write_text("up\n")
            (net_sys / "rndis0" / "carrier").write_text("1\n")
            oob_rndis = check_oob_control_plane(
                proc_root=str(tmp / "empty_proc"),
                net_sys_root=str(net_sys),
                proc_net_dev=str(tmp / "no_dev"),
                usb_state_paths=(),
                env={},
                getprop_fn=lambda _k: "",
                ipv4_fn=lambda iface: ["192.168.42.129"] if iface == "rndis0" else [],
            )
            self.assertTrue(oob_rndis["oob_active"])
            self.assertTrue(oob_rndis["rndis_active"])
            self.assertIn("usb_rndis", oob_rndis["transports"])

            # Case B: adbd running + sys.usb.state=adb
            fake_proc = tmp / "proc_adb"
            (fake_proc / "4242").mkdir(parents=True)
            (fake_proc / "4242" / "comm").write_text("adbd\n")
            (fake_proc / "4242" / "cmdline").write_bytes(b"/apex/com.android.adbd/bin/adbd\x00")
            oob_adb = check_oob_control_plane(
                proc_root=str(fake_proc),
                net_sys_root=str(tmp / "no_net"),
                proc_net_dev=str(tmp / "no_dev"),
                usb_state_paths=(),
                env={},
                getprop_fn=lambda k: "adb" if k == "sys.usb.state" else "",
                ipv4_fn=lambda _if: [],
            )
            self.assertTrue(oob_adb["oob_active"])
            self.assertTrue(oob_adb["adb_active"])
            self.assertIn("adb", oob_adb["transports"])

    def test_sysfs_absent_chroot_exits_cleanly_with_adb_guidance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out_dir = tmp / "out"
            missing_con_mode = tmp / "sys_missing" / "con_mode"
            report = run_probe(
                con_mode_path=missing_con_mode,
                out_dir=out_dir,
                env={ENV_OPT_IN: "1"},
                oob_checker=lambda: {"oob_active": True, "transports": ["adb"]},
            )
            self.assertEqual(report["status"], STATE_STANDBY_SYSFS_ABSENT)
            self.assertIn("ADB", report.get("guidance") or "")
            self.assertIsNone(report["capture"])

    def test_firmware_rejected_reports_standby_fw_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            con_mode = tmp / "con_mode"
            con_mode.write_text("0\n", encoding="ascii")
            # Make file read-only so write_con_mode(4) fails with EACCES -> FirmwareRejectedError
            os.chmod(con_mode, 0o444)
            try:
                report = run_probe(
                    con_mode_path=con_mode,
                    out_dir=tmp / "out",
                    env={ENV_OPT_IN: "1"},
                    oob_checker=lambda: {"oob_active": True, "transports": ["adb"]},
                    run_interface_bounce=False,
                    recovery_timeout_sec=0.1,
                    ipv4_fn=lambda _if: ["192.168.1.50"],
                )
                self.assertEqual(report["status"], STATE_STANDBY_FW_REJECTED)
                self.assertEqual(read_con_mode(con_mode), 0)
            finally:
                os.chmod(con_mode, 0o644)


class TestRollbackSupervisor(unittest.TestCase):
    def test_sigkill_of_worker_triggers_forked_watchdog_rollback(self) -> None:
        """Spawn a worker that arms RollbackSupervisor and sets con_mode=4, then SIGKILL it."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            con_mode = tmp / "con_mode"
            con_mode.write_text("0\n", encoding="ascii")
            out_dir = tmp / "out"
            ready_file = tmp / "ready"

            worker_code = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(REPO_ROOT)!r})
from deck.lab.wifi_monitor_probe.rollback import RollbackSupervisor, write_con_mode

cm = Path({str(con_mode)!r})
sup = RollbackSupervisor(
    con_mode_path=cm,
    interface="wlan0",
    timeout_sec=30.0,
    grace_sec=2.0,
    out_dir=Path({str(out_dir)!r}),
    run_interface_bounce=False,
    recovery_timeout_sec=0.1,
    ipv4_fn=lambda _i: ["192.168.1.50"],
)
sup.arm()
write_con_mode(4, con_mode_path=cm)
Path({str(ready_file)!r}).write_text("ready\\n")
time.sleep(60)
"""
            proc = subprocess.Popen([sys.executable, "-c", worker_code])
            try:
                # Wait for worker to arm watchdog and set con_mode=4
                deadline = time.monotonic() + 5.0
                while not ready_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(ready_file.exists(), "worker did not reach armed state")
                self.assertEqual(read_con_mode(con_mode), 4)

                # Hard-kill worker with SIGKILL (unhandleable)
                os.kill(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5.0)

                # Forked watchdog must detect pipe EOF and restore con_mode=0 well under 15s
                restore_deadline = time.monotonic() + 5.0
                while read_con_mode(con_mode) != 0 and time.monotonic() < restore_deadline:
                    time.sleep(0.05)

                self.assertEqual(read_con_mode(con_mode), 0)

                status_file = out_dir / "rollback_status.json"
                # Wait briefly for watchdog to finish writing audit JSON
                audit_deadline = time.monotonic() + 3.0
                while not status_file.exists() and time.monotonic() < audit_deadline:
                    time.sleep(0.05)
                self.assertTrue(status_file.exists())
                audit = json.loads(status_file.read_text(encoding="utf-8"))
                self.assertTrue(audit["clean"])
                self.assertEqual(audit["con_mode_after"], 0)
                self.assertEqual(audit["trigger"], "watchdog:parent_death_eof")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2.0)

    def test_normal_exit_restores_con_mode_and_disarms_watchdog(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            con_mode = tmp / "con_mode"
            con_mode.write_text("0\n", encoding="ascii")
            out_dir = tmp / "out"

            sup = RollbackSupervisor(
                con_mode_path=con_mode,
                interface="wlan0",
                timeout_sec=10.0,
                grace_sec=1.0,
                out_dir=out_dir,
                run_interface_bounce=False,
                recovery_timeout_sec=0.1,
                ipv4_fn=lambda _i: ["192.168.1.50"],
            )
            wpid = sup.arm()
            self.assertGreater(wpid, 0)
            con_mode.write_text("4\n", encoding="ascii")
            res = sup.rollback_and_disarm(trigger="normal_exit")
            self.assertTrue(res["clean"])
            self.assertEqual(read_con_mode(con_mode), 0)
            self.assertFalse(sup.armed)


class TestRadiotapCaptureAndRing(unittest.TestCase):
    def test_parse_radiotap_and_80211_management_frames(self) -> None:
        packets = _make_sample_packets()
        parsed = [parse_radiotap_dot11_packet(pkt, ts=ts) for ts, pkt in packets]
        self.assertTrue(all(p is not None for p in parsed))

        beacon, probe_req, deauth, disassoc = parsed  # type: ignore[misc]
        assert beacon and probe_req and deauth and disassoc

        self.assertEqual(beacon["frame_type"], "beacon")
        self.assertEqual(beacon["ssid"], "DeckLabAP")
        self.assertEqual(beacon["channel_mhz"], 2437)
        self.assertEqual(beacon["channel"], 6)
        self.assertEqual(beacon["rssi_dbm"], -52)

        self.assertEqual(probe_req["frame_type"], "probe_req")
        self.assertEqual(probe_req["src_mac"], "de:ad:be:ef:00:01")
        self.assertEqual(probe_req["ssid"], "CorpGuest")
        self.assertEqual(probe_req["channel"], 1)
        self.assertEqual(probe_req["rssi_dbm"], -64)

        self.assertEqual(deauth["frame_type"], "deauth")
        self.assertEqual(deauth["reason_code"], 7)
        self.assertEqual(deauth["channel"], 36)

        self.assertEqual(disassoc["frame_type"], "disassoc")
        self.assertEqual(disassoc["reason_code"], 8)

        # Malformed packets must return None (zero fabrication)
        self.assertIsNone(parse_radiotap_header(b"\x00\x01"))
        self.assertIsNone(parse_radiotap_header(b"\x01\x00\x08\x00\x00\x00\x00\x00"))
        self.assertIsNone(parse_dot11_frame(b"\x00\x00\x00"))
        self.assertIsNone(parse_radiotap_dot11_packet(b"\x00" * 4))

    def test_ring_evicts_oldest_files_to_stay_within_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "ring"
            ring = PcapJsonlRing(out_dir=out_dir, max_bytes=4096, segment_bytes=1024)
            sample_ts, sample_pkt = _make_sample_packets()[0]
            parsed = parse_radiotap_dot11_packet(sample_pkt, ts=sample_ts)
            assert parsed is not None

            for i in range(40):
                ring.write_packet(sample_pkt, parsed, ts=sample_ts + i * 0.01)
            ring.close()

            self.assertLessEqual(ring.total_ring_bytes(), 4096)
            self.assertGreater(len(ring.evicted_files), 0)

            pcaps = sorted(out_dir.glob("wifi_mon_*.pcap"))
            self.assertGreater(len(pcaps), 0)
            info = inspect_pcap_file(pcaps[-1])
            self.assertTrue(info["valid_header"])
            self.assertEqual(info["dlt"], DLT_IEEE802_11_RADIO)
            self.assertGreater(info["radiotap_valid_count"], 0)

    def test_end_to_end_probe_capture_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            con_mode = tmp / "con_mode"
            con_mode.write_text("0\n", encoding="ascii")
            out_dir = tmp / "out"

            report = run_probe(
                con_mode_path=con_mode,
                duration_sec=5.0,
                out_dir=out_dir,
                env={ENV_OPT_IN: "1"},
                oob_checker=lambda: {"oob_active": True, "transports": ["adb"]},
                packet_source=_make_sample_packets(),
                run_interface_bounce=False,
                recovery_timeout_sec=0.1,
                ipv4_fn=lambda _i: ["192.168.1.50"],
            )
            self.assertEqual(report["status"], STATE_LIVE_MONITOR)
            self.assertEqual(read_con_mode(con_mode), 0)
            self.assertTrue(report["rollback"]["clean"])
            cap = report["capture"]
            self.assertEqual(cap["frame_counts"]["beacon"], 1)
            self.assertEqual(cap["frame_counts"]["probe_req"], 1)
            self.assertEqual(cap["frame_counts"]["deauth"], 1)
            self.assertEqual(cap["frame_counts"]["disassoc"], 1)
            self.assertGreater(len(cap["pcap_files"]), 0)
            self.assertGreater(len(cap["jsonl_files"]), 0)


class TestUsbAudit(unittest.TestCase):
    def _create_fake_ar9271(self, tmp: Path) -> Path:
        usbfs = tmp / "dev_bus_usb"
        node = usbfs / "001" / "003"
        node.parent.mkdir(parents=True, exist_ok=True)
        node.write_bytes(_make_usb_descriptor(0x0CF3, 0x9271))
        return usbfs

    def _write_config_gz(self, path: Path, lines: List[str]) -> Path:
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        return path

    def test_ar9271_with_ath9k_htc_loaded_reports_live_ready(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            usbfs = self._create_fake_ar9271(tmp)
            proc_mod = tmp / "modules"
            proc_mod.write_text("ath9k_htc 77824 0 - Live 0x00000000\nmac80211 500000 1 ath9k_htc\n")
            cfg_gz = self._write_config_gz(
                tmp / "config.gz",
                ["CONFIG_MODULES=y", "CONFIG_ATH9K_HTC=m", "CONFIG_MAC80211=m"],
            )

            report = run_usb_audit(
                dev_bus_usb_root=str(usbfs),
                sys_usb_root=str(tmp / "no_sysfs"),
                proc_modules_path=str(proc_mod),
                proc_config_gz_path=str(cfg_gz),
                modules_dirs=(),
                out_dir=tmp / "out",
            )
            self.assertEqual(report["status"], STATE_LIVE_READY)
            self.assertTrue(report["read_only"])
            self.assertFalse(report["wlan0_touched"])
            self.assertTrue(report["usb"]["ar9271_present"])
            self.assertTrue(report["kernel"]["config_modules_enabled"])
            self.assertTrue(report["kernel"]["ath9k_htc_loaded"])

    def test_ar9271_without_kernel_driver_reports_standby_no_kernel_driver(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            usbfs = self._create_fake_ar9271(tmp)
            proc_mod = tmp / "modules"
            proc_mod.write_text("")
            cfg_gz = self._write_config_gz(
                tmp / "config.gz",
                ["# CONFIG_MODULES is not set", "# CONFIG_ATH9K_HTC is not set"],
            )

            report = run_usb_audit(
                dev_bus_usb_root=str(usbfs),
                sys_usb_root=str(tmp / "no_sysfs"),
                proc_modules_path=str(proc_mod),
                proc_config_gz_path=str(cfg_gz),
                modules_dirs=(),
                out_dir=tmp / "out",
            )
            self.assertEqual(report["status"], STATE_STANDBY_NO_KERNEL_DRIVER)
            self.assertTrue(report["usb"]["ar9271_present"])
            self.assertFalse(report["kernel"]["config_modules_enabled"])
            self.assertFalse(report["kernel"]["ath9k_htc_ready"])

    def test_no_adapter_with_kernel_support_reports_standby_no_usb_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            usbfs = tmp / "empty_usbfs"
            usbfs.mkdir()
            proc_mod = tmp / "modules"
            proc_mod.write_text("ath9k_htc 77824 0 - Live 0x00000000\n")
            cfg_gz = self._write_config_gz(
                tmp / "config.gz",
                ["CONFIG_MODULES=y", "CONFIG_ATH9K_HTC=m"],
            )

            report = run_usb_audit(
                dev_bus_usb_root=str(usbfs),
                sys_usb_root=str(tmp / "no_sysfs"),
                proc_modules_path=str(proc_mod),
                proc_config_gz_path=str(cfg_gz),
                modules_dirs=(),
                out_dir=None,
            )
            self.assertEqual(report["status"], STATE_STANDBY_NO_USB_ADAPTER)
            self.assertIsNone(parse_usb_device_descriptor(b"\x00\x01"))


class TestGraduationGates(unittest.TestCase):
    def test_empty_out_dir_blocks_graduation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = evaluate_all_gates(Path(td))
            self.assertFalse(res["graduation_ready"])
            self.assertEqual(res["gates"][4]["status"], "BLOCKED")

    def test_full_graduation_passes_only_when_all_four_gates_pass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            # Gate 1: Real capture PCAP + JSONL with valid beacon + probe_req RSSI in [-100, -15]
            capture_monitor_frames(
                out_dir=out_dir,
                duration_sec=2.0,
                packet_source=_make_sample_packets(),
            )
            # Gate 2: 3 consecutive clean rollback cycles
            for i in range(3):
                append_jsonl(
                    out_dir / "rollback_history.jsonl",
                    {
                        "clean": True,
                        "con_mode_after": 0,
                        "recovery_elapsed_sec": 1.2 + i * 0.1,
                    },
                )
            # Gate 3: Peak RSS < 350 MB
            write_json_atomic(
                out_dir / "latest_probe.json",
                {"status": STATE_LIVE_MONITOR, "peak_rss_mb": 142.5},
            )

            # Still blocked before Gate 4 (uplink policy) is resolved
            before_g4 = evaluate_all_gates(out_dir)
            self.assertFalse(before_g4["graduation_ready"])
            self.assertEqual(before_g4["gates"][0]["status"], "PASS")
            self.assertEqual(before_g4["gates"][1]["status"], "PASS")
            self.assertEqual(before_g4["gates"][2]["status"], "PASS")
            self.assertEqual(before_g4["gates"][3]["status"], "PENDING")
            self.assertEqual(before_g4["gates"][4]["status"], "BLOCKED")

            # Resolve Gate 4 via dual-radio USB LIVE_READY
            write_json_atomic(
                out_dir / "latest_usb_audit.json",
                {"status": STATE_LIVE_READY},
            )
            after_g4 = evaluate_all_gates(out_dir)
            self.assertTrue(after_g4["graduation_ready"])
            self.assertEqual(after_g4["gates"][3]["status"], "PASS")
            self.assertEqual(after_g4["gates"][4]["status"], "READY")

    def test_broken_rollback_streak_or_over_rss_blocks_graduation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            capture_monitor_frames(
                out_dir=out_dir,
                duration_sec=2.0,
                packet_source=_make_sample_packets(),
            )
            # 2 clean, 1 failed, 2 clean -> trailing streak is 2 (< 3)
            for clean in (True, True, False, True, True):
                append_jsonl(
                    out_dir / "rollback_history.jsonl",
                    {
                        "clean": clean,
                        "con_mode_after": 0 if clean else 4,
                        "recovery_elapsed_sec": 2.0,
                    },
                )
            write_json_atomic(
                out_dir / "latest_probe.json",
                {"status": STATE_LIVE_MONITOR, "peak_rss_mb": 360.0},
            )
            write_json_atomic(
                out_dir / "uplink_policy.json",
                {"policy": "scheduled_maintenance_window", "approved": True},
            )
            res = evaluate_all_gates(out_dir)
            self.assertFalse(res["graduation_ready"])
            self.assertEqual(res["gates"][1]["status"], "FAIL")
            self.assertEqual(res["gates"][2]["status"], "FAIL")
            self.assertEqual(res["gates"][4]["status"], "BLOCKED")


class TestStdlibOnlyCompliance(unittest.TestCase):
    def test_all_modules_import_only_python_stdlib(self) -> None:
        stdlib_names = set(sys.stdlib_module_names)
        local_modules = {p.stem for p in LAB_DIR.glob("*.py")}
        for py_file in sorted(LAB_DIR.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertIn(
                            top,
                            stdlib_names | local_modules,
                            f"{py_file.name} imports non-stdlib module {top!r}",
                        )
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        continue
                    assert node.module is not None
                    top = node.module.split(".")[0]
                    self.assertIn(
                        top,
                        stdlib_names | local_modules,
                        f"{py_file.name} imports non-stdlib module {top!r}",
                    )


if __name__ == "__main__":
    unittest.main()
