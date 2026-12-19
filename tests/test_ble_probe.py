"""Unit tests for the isolated multi-backend BLE capability probe and passive scanner."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import signal
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.ble_probe import (
    BACKEND_ANDROID_CLI,
    BACKEND_LINUX_HCI,
    BACKEND_PERMISSION_DENIED,
    BACKEND_UNAVAILABLE,
    BACKEND_USB_OTG,
    BACKEND_VERIFIED,
    BACKEND_WCNSS_SMD,
    ENV_OPT_IN,
    PROBE_FAIL,
    PROBE_PASS,
    PROBE_PERMISSION_DENIED,
    STANDBY_BACKEND_DISCONNECTED,
    STANDBY_LOCK_CONTENDED,
    STANDBY_NO_VERIFIED_BACKEND,
    STANDBY_OPT_IN_REQUIRED,
    STANDBY_SCAN_COMPLETE,
    STANDBY_SIGNAL_STOP,
    STANDBY_WIFI_DROPPED,
    STANDBY_WPA_UNRESPONSIVE,
    STATE_STANDBY,
)
from deck.lab.ble_probe.ad_parser import (
    BtmonTextParser,
    is_valid_real_signal_frame,
    parse_ad_structures,
    parse_dumpsys_bluetooth_state,
    parse_hci_le_adv_packet,
)
from deck.lab.ble_probe.coexistence import WifiCoexistenceMonitor
from deck.lab.ble_probe.discovery import (
    probe_android_cli,
    probe_linux_hci,
    probe_usb_otg,
    probe_wcnss_smd,
    run_capability_discovery,
)
from deck.lab.ble_probe.io_utils import (
    BoundedJsonlRing,
    acquire_exclusive_lock,
    release_exclusive_lock,
)
from deck.lab.ble_probe.probe import run_discovery_mode, run_passive_scan_mode
from deck.lab.ble_probe.scanner import (
    BackendDisconnectedError,
    BluetoothStateGuard,
    LE_SCAN_TYPE_PASSIVE,
    PassiveBleScanner,
    build_le_set_passive_scan_params_cmd,
    build_le_set_scan_enable_cmd,
)
from deck.lab.ble_probe.verify import evaluate_all_gates


def _build_hci_le_adv_report(
    mac_bytes_le: bytes,
    raw_ad: bytes,
    rssi: int,
    *,
    event_type: int = 0x00,
    addr_type: int = 0x01,
    include_h4: bool = True,
) -> bytes:
    """Construct a valid HCI LE Advertising Report (subevent 0x02) packet."""
    report = (
        struct.pack("<BB", event_type, addr_type)
        + mac_bytes_le
        + struct.pack("<B", len(raw_ad))
        + raw_ad
        + struct.pack("<b", rssi)
    )
    params = struct.pack("<BB", 0x02, 1) + report
    hdr = struct.pack("<BB", 0x3E, len(params))
    return (b"\x04" if include_h4 else b"") + hdr + params


def _build_hci_le_ext_adv_report(
    mac_bytes_le: bytes,
    raw_ad: bytes,
    rssi: int,
    *,
    event_type: int = 0x0013,
    addr_type: int = 0x01,
) -> bytes:
    """Construct a valid HCI LE Extended Advertising Report (subevent 0x0D) packet."""
    report = (
        struct.pack("<HB", event_type, addr_type)
        + mac_bytes_le
        + struct.pack("<BBBbbH", 1, 0, 0xFF, 0x7F, rssi, 0)
        + struct.pack("<B", 0)
        + (b"\x00" * 6)
        + struct.pack("<B", len(raw_ad))
        + raw_ad
    )
    params = struct.pack("<BB", 0x0D, 1) + report
    return b"\x04" + struct.pack("<BB", 0x3E, len(params)) + params


class _DummySocket:
    def close(self) -> None:
        pass


class _FakeScanner(PassiveBleScanner):
    def __init__(
        self,
        backend_name: str,
        batches: List[Any],
        on_stop: Optional[Any] = None,
    ) -> None:
        self.backend_name = backend_name
        self._batches = list(batches)
        self._on_stop = on_stop
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def poll(self, timeout: float = 0.5) -> List[Dict[str, Any]]:
        if not self._batches:
            time.sleep(min(timeout, 0.05))
            return []
        nxt = self._batches.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    def stop(self) -> None:
        self.stopped = True
        if self._on_stop:
            self._on_stop()


class TestAdAndHciParsers(unittest.TestCase):
    def test_parse_ad_structures_valid_ltv(self) -> None:
        # Flags (0x01: 0x06) + Complete Local Name ("BEACON") + Apple Mfg Data (0x004C)
        payload = bytes.fromhex("0201060709424541434f4e05ff4c001202")
        ads, valid = parse_ad_structures(payload)
        self.assertTrue(valid)
        self.assertEqual(len(ads), 3)
        self.assertEqual(ads[0]["type"], "0x01")
        self.assertEqual(ads[1]["local_name"], "BEACON")
        self.assertEqual(ads[2]["type"], "0xFF")
        self.assertEqual(ads[2]["company_id"], "0x004C")

    def test_parse_ad_structures_truncated_marks_invalid(self) -> None:
        payload = bytes.fromhex("05094142")  # claims length 5, only 3 bytes remain
        ads, valid = parse_ad_structures(payload)
        self.assertFalse(valid)
        self.assertEqual(ads, [])

    def test_parse_hci_le_adv_report_and_validate(self) -> None:
        raw_ad = bytes.fromhex("020106050954455354")
        pkt = _build_hci_le_adv_report(bytes([0x66, 0x55, 0x44, 0x33, 0x22, 0x11]), raw_ad, -62)
        records = parse_hci_le_adv_packet(pkt, backend=BACKEND_LINUX_HCI, ts=1700000000.0)
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["mac"], "11:22:33:44:55:66")
        self.assertEqual(rec["rssi"], -62)
        self.assertEqual(rec["addr_type"], "random")
        self.assertTrue(rec["ad_valid"])
        ok, reason = is_valid_real_signal_frame(rec)
        self.assertTrue(ok, reason)

    def test_parse_hci_le_ext_adv_report(self) -> None:
        raw_ad = bytes.fromhex("020106")
        pkt = _build_hci_le_ext_adv_report(bytes([0xEF, 0xCD, 0xAB, 0x89, 0x67, 0x45]), raw_ad, -75)
        records = parse_hci_le_adv_packet(pkt, backend=BACKEND_USB_OTG, ts=1700000001.0)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["mac"], "45:67:89:AB:CD:EF")
        self.assertEqual(records[0]["rssi"], -75)

    def test_btmon_text_parser(self) -> None:
        parser = BtmonTextParser(backend=BACKEND_LINUX_HCI)
        lines = [
            "> HCI Event: LE Meta Event (0x3e) plen 25",
            "      LE Advertising Report (0x02)",
            "        Num reports: 1",
            "        Address: AA:BB:CC:DD:EE:FF (Random)",
            "        Data: 02 01 06 04 09 42 4c 45",
            "        RSSI: -58 dBm (0xc6)",
        ]
        out = []
        for ln in lines:
            rec = parser.feed_line(ln, ts=1700000002.0)
            if rec:
                out.append(rec)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["mac"], "AA:BB:CC:DD:EE:FF")
        self.assertEqual(out[0]["rssi"], -58)
        self.assertEqual(out[0]["ad_types"][1]["local_name"], "BLE")

    def test_passive_scan_hci_command_strictly_passive(self) -> None:
        cmd = build_le_set_passive_scan_params_cmd()
        # Byte 0: 0x01 (HCI Command), Bytes 1-2: opcode 0x200B, Byte 3: param len 7, Byte 4: LE_Scan_Type
        self.assertEqual(cmd[0], 0x01)
        self.assertEqual(cmd[4], LE_SCAN_TYPE_PASSIVE)
        disable_cmd = build_le_set_scan_enable_cmd(False)
        self.assertEqual(disable_cmd[4], 0x00)

    def test_dumpsys_bluetooth_state_parser(self) -> None:
        sample = "Bluetooth Status\n  enabled: false\n  state: OFF\n  address: 12:34:56:78:9A:BC\n"
        parsed = parse_dumpsys_bluetooth_state(sample)
        self.assertIs(parsed["enabled"], False)
        self.assertEqual(parsed["state"], "OFF")
        self.assertEqual(parsed["address"], "12:34:56:78:9A:BC")


class TestReadOnlyDiscovery(unittest.TestCase):
    def test_android_cli_verified_read_only_never_mutates(self) -> None:
        invoked: List[Sequence[str]] = []

        def fake_run(argv: Sequence[str], timeout: float) -> Tuple[Optional[int], str, str, Optional[str]]:
            invoked.append(argv)
            if "dumpsys" in argv[0]:
                return 0, "Bluetooth Status\n  enabled: false\n  state: OFF\n", "", None
            return 0, "Bluetooth manager commands:\n  enable\n  disable\n", "", None

        res = probe_android_cli(
            run_cmd=fake_run,
            which_fn=lambda name: f"/fake/{name}",
        )
        self.assertEqual(res["status"], BACKEND_VERIFIED)
        self.assertEqual(res["probe_result"], PROBE_PASS)
        self.assertIs(res["details"]["prior_bt_state"]["enabled"], False)
        # Ensure discovery never ran enable/disable
        for argv in invoked:
            self.assertNotIn("enable", argv)
            self.assertNotIn("disable", argv)

    def test_android_cli_permission_denied(self) -> None:
        def fake_run(argv: Sequence[str], timeout: float) -> Tuple[Optional[int], str, str, Optional[str]]:
            return 1, "", "SecurityException: Permission Denial", None

        res = probe_android_cli(run_cmd=fake_run, which_fn=lambda name: f"/fake/{name}")
        self.assertEqual(res["status"], BACKEND_PERMISSION_DENIED)
        self.assertEqual(res["probe_result"], PROBE_PERMISSION_DENIED)

    def test_linux_hci_statuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "hci0"))
            # 1. Verified
            res_ok = probe_linux_hci(
                sys_bt_dir=tmp,
                socket_factory=lambda *a: _DummySocket(),
                which_fn=lambda n: "/usr/bin/btmon" if n == "btmon" else None,
            )
            self.assertEqual(res_ok["status"], BACKEND_VERIFIED)
            self.assertTrue(res_ok["details"]["hci0_present"])

            # 2. Permission denied
            def raise_eperm(*a: Any) -> Any:
                raise PermissionError(errno.EPERM, "Operation not permitted")

            res_perm = probe_linux_hci(sys_bt_dir=tmp, socket_factory=raise_eperm, which_fn=lambda n: None)
            self.assertEqual(res_perm["status"], BACKEND_PERMISSION_DENIED)

            # 3. Kernel unsupported (EAFNOSUPPORT)
            def raise_eaf(*a: Any) -> Any:
                raise OSError(errno.EAFNOSUPPORT, "Address family not supported")

            res_unavail = probe_linux_hci(sys_bt_dir=tmp, socket_factory=raise_eaf, which_fn=lambda n: None)
            self.assertEqual(res_unavail["status"], BACKEND_UNAVAILABLE)
            self.assertEqual(res_unavail["probe_result"], PROBE_FAIL)

    def test_wcnss_smd_absent_and_permission_denied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = [os.path.join(tmp, "smd2"), os.path.join(tmp, "smd3")]
            res_missing = probe_wcnss_smd(smd_nodes=missing, proc_root=tmp)
            self.assertEqual(res_missing["status"], BACKEND_UNAVAILABLE)

            # Existing file with denied access
            node = os.path.join(tmp, "smd2")
            Path(node).write_bytes(b"")
            res_perm = probe_wcnss_smd(
                smd_nodes=[node],
                proc_root=tmp,
                access_fn=lambda p, m: False,
            )
            self.assertEqual(res_perm["status"], BACKEND_PERMISSION_DENIED)

    def test_usb_otg_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            usb_dir = os.path.join(tmp, "usb")
            bt_dir = os.path.join(tmp, "bt")
            os.makedirs(os.path.join(usb_dir, "1-1"))
            os.makedirs(os.path.join(usb_dir, "1-1:1.0"))
            Path(usb_dir, "1-1", "idVendor").write_text("0a12\n")
            Path(usb_dir, "1-1", "idProduct").write_text("0001\n")
            Path(usb_dir, "1-1", "bDeviceClass").write_text("e0\n")

            # Present without hci driver -> unavailable
            res_nodrv = probe_usb_otg(
                sys_usb_dir=usb_dir,
                sys_bt_dir=bt_dir,
                socket_factory=lambda *a: _DummySocket(),
            )
            self.assertEqual(res_nodrv["status"], BACKEND_UNAVAILABLE)
            self.assertEqual(res_nodrv["reason"], "usb_bt_present_no_hci_driver")

            # Add USB-backed hci0 symlink -> verified
            os.makedirs(bt_dir)
            usb_hci_real = os.path.join(tmp, "devices", "usb1", "1-1", "bluetooth", "hci0")
            os.makedirs(usb_hci_real)
            os.symlink(usb_hci_real, os.path.join(bt_dir, "hci0"))

            res_ok = probe_usb_otg(
                sys_usb_dir=usb_dir,
                sys_bt_dir=bt_dir,
                socket_factory=lambda *a: _DummySocket(),
            )
            self.assertEqual(res_ok["status"], BACKEND_VERIFIED)
            self.assertEqual(res_ok["details"]["usb_hci_interfaces"], ["hci0"])

    def test_discovery_matrix_covers_all_four_backends(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            matrix = run_capability_discovery(
                run_cmd=lambda argv, timeout: (None, "", "", "not_found"),
                which_fn=lambda name: None,
                socket_factory=lambda *a: (_ for _ in ()).throw(OSError(errno.EAFNOSUPPORT, "no bt")),
                sys_bt_dir=os.path.join(tmp, "bt"),
                sys_usb_dir=os.path.join(tmp, "usb"),
                smd_nodes=(os.path.join(tmp, "smd2"), os.path.join(tmp, "smd3")),
                proc_root=tmp,
            )
            self.assertEqual(set(matrix["backends"].keys()), {
                BACKEND_ANDROID_CLI,
                BACKEND_LINUX_HCI,
                BACKEND_WCNSS_SMD,
                BACKEND_USB_OTG,
            })
            self.assertFalse(matrix["radio_state_modified"])
            self.assertFalse(matrix["wlan0_disturbed"])
            self.assertEqual(matrix["verified_backends"], [])


class TestLockfileAndBoundedRing(unittest.TestCase):
    def test_lockfile_contention_and_symlink_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = os.path.join(tmp, "ble_lab.lock")
            fd1, reason1 = acquire_exclusive_lock(lock_path)
            self.assertIsNotNone(fd1)
            self.assertEqual(reason1, "acquired")
            try:
                fd2, reason2 = acquire_exclusive_lock(lock_path)
                self.assertIsNone(fd2)
                self.assertEqual(reason2, "contended")
            finally:
                release_exclusive_lock(fd1)

            # Symlink refusal
            real_target = os.path.join(tmp, "real_target")
            Path(real_target).write_text("x")
            symlink_lock = os.path.join(tmp, "link.lock")
            os.symlink(real_target, symlink_lock)
            fd3, reason3 = acquire_exclusive_lock(symlink_lock)
            self.assertIsNone(fd3)
            self.assertEqual(reason3, "symlink_refused")

    def test_bounded_jsonl_ring_trims_oldest_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ring_path = Path(tmp) / "ble_ads.jsonl"
            ring = BoundedJsonlRing(ring_path, max_bytes=200)
            for i in range(20):
                ring.append({"seq": i, "mac": "AA:BB:CC:DD:EE:FF", "rssi": -60})
            self.assertLessEqual(ring_path.stat().st_size, 200)
            lines = ring_path.read_text(encoding="utf-8").splitlines()
            seqs = [json.loads(ln)["seq"] for ln in lines]
            self.assertEqual(seqs[-1], 19)
            self.assertGreater(seqs[0], 0)


class TestCoexistenceAndScanGuardrails(unittest.TestCase):
    def _write_deck_state(self, path: str, wifi: str = "LIVE", mtime_offset: float = 0.0) -> None:
        Path(path).write_text(json.dumps({"wifi": wifi, "ts": "2026-12-18T00:00:00Z"}), encoding="utf-8")
        if mtime_offset != 0.0:
            t = time.time() + mtime_offset
            os.utime(path, (t, t))

    def test_coexistence_monitor_healthy_and_fault_transitions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ds = os.path.join(tmp, "deck_state.json")
            self._write_deck_state(ds, wifi="LIVE")

            def healthy_wpa(cmd: str, sock: str, timeout: float) -> Tuple[bool, str]:
                return (True, "PONG") if cmd == "PING" else (True, "wpa_state=COMPLETED")

            mon = WifiCoexistenceMonitor(deck_state_path=ds, wpa_query_fn=healthy_wpa)
            s1 = mon.sample()
            self.assertTrue(s1.healthy)
            self.assertIsNone(s1.standby_reason)

            # Stale deck_state.json -> STANDBY_WIFI_DROPPED
            self._write_deck_state(ds, wifi="LIVE", mtime_offset=-120.0)
            s2 = mon.sample()
            self.assertFalse(s2.healthy)
            self.assertEqual(s2.standby_reason, STANDBY_WIFI_DROPPED)

            # Unresponsive wpa_supplicant -> STANDBY_WPA_UNRESPONSIVE
            self._write_deck_state(ds, wifi="LIVE")
            mon_bad = WifiCoexistenceMonitor(
                deck_state_path=ds,
                wpa_query_fn=lambda cmd, sock, timeout: (False, "timeout"),
            )
            s3 = mon_bad.sample()
            self.assertFalse(s3.healthy)
            self.assertEqual(s3.standby_reason, STANDBY_WPA_UNRESPONSIVE)

    def test_scan_without_opt_in_emits_zero_frames_and_standby(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            res = run_passive_scan_mode(
                out_dir=out_dir,
                lockfile=os.path.join(tmp, "ble_lab.lock"),
                env={},
                install_signal_handlers=False,
            )
            self.assertEqual(res["state"], STATE_STANDBY)
            self.assertEqual(res["reason"], STANDBY_OPT_IN_REQUIRED)
            self.assertEqual(res["synthetic_frames"], 0)
            self.assertEqual(res["frames_captured"], 0)
            self.assertFalse((out_dir / "ble_ads.jsonl").exists())

    def test_scan_without_hardware_emits_zero_synthetic_frames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            empty_matrix = {
                "backends": {
                    BACKEND_ANDROID_CLI: {"status": BACKEND_UNAVAILABLE, "can_passive_scan": False},
                    BACKEND_LINUX_HCI: {"status": BACKEND_UNAVAILABLE, "can_passive_scan": False},
                    BACKEND_WCNSS_SMD: {"status": BACKEND_UNAVAILABLE, "can_passive_scan": False},
                    BACKEND_USB_OTG: {"status": BACKEND_UNAVAILABLE, "can_passive_scan": False},
                }
            }
            res = run_passive_scan_mode(
                out_dir=out_dir,
                lockfile=os.path.join(tmp, "ble_lab.lock"),
                env={ENV_OPT_IN: "1"},
                discovery_fn=lambda: empty_matrix,
                install_signal_handlers=False,
            )
            self.assertEqual(res["state"], STATE_STANDBY)
            self.assertEqual(res["reason"], STANDBY_NO_VERIFIED_BACKEND)
            self.assertEqual(res["synthetic_frames"], 0)
            self.assertEqual(res["frames_captured"], 0)

    def test_scan_lockfile_contention_exits_standby(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = os.path.join(tmp, "ble_lab.lock")
            fd, _ = acquire_exclusive_lock(lock_path)
            self.assertIsNotNone(fd)
            try:
                res = run_passive_scan_mode(
                    out_dir=Path(tmp) / "out",
                    lockfile=lock_path,
                    env={ENV_OPT_IN: "1"},
                    install_signal_handlers=False,
                )
                self.assertEqual(res["state"], STATE_STANDBY)
                self.assertEqual(res["reason"], STANDBY_LOCK_CONTENDED)
                self.assertEqual(res["synthetic_frames"], 0)
            finally:
                release_exclusive_lock(fd)

    def test_scan_aborts_immediately_on_wifi_drop_and_restores_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ds = os.path.join(tmp, "deck_state.json")
            self._write_deck_state(ds, wifi="LIVE")
            calls = {"n": 0}

            def flapping_wpa(cmd: str, sock: str, timeout: float) -> Tuple[bool, str]:
                if cmd == "PING":
                    calls["n"] += 1
                    # Healthy on pre-scan check, fails on first in-scan coexistence check
                    return (True, "PONG") if calls["n"] == 1 else (False, "timeout")
                return True, "wpa_state=COMPLETED"

            mon = WifiCoexistenceMonitor(deck_state_path=ds, wpa_query_fn=flapping_wpa)
            verified_matrix = {
                "backends": {
                    BACKEND_USB_OTG: {"status": BACKEND_VERIFIED, "can_passive_scan": True, "details": {"usb_hci_interfaces": ["hci0"]}},
                    BACKEND_LINUX_HCI: {"status": BACKEND_UNAVAILABLE, "can_passive_scan": False},
                    BACKEND_ANDROID_CLI: {"status": BACKEND_UNAVAILABLE, "can_passive_scan": False, "details": {"prior_bt_state": {"enabled": False}}},
                    BACKEND_WCNSS_SMD: {"status": BACKEND_UNAVAILABLE, "can_passive_scan": False},
                }
            }
            frame = parse_hci_le_adv_packet(
                _build_hci_le_adv_report(bytes([1, 2, 3, 4, 5, 6]), bytes.fromhex("020106"), -65),
                backend=BACKEND_USB_OTG,
            )
            fake_scanner = _FakeScanner(BACKEND_USB_OTG, [frame])

            res = run_passive_scan_mode(
                duration_sec=5.0,
                coex_poll_sec=0.05,
                out_dir=Path(tmp) / "out",
                lockfile=os.path.join(tmp, "ble_lab.lock"),
                env={ENV_OPT_IN: "1"},
                discovery_fn=lambda: verified_matrix,
                scanner_factory=lambda name, m: fake_scanner,
                coex_monitor=mon,
                install_signal_handlers=False,
            )
            self.assertEqual(res["state"], STATE_STANDBY)
            self.assertEqual(res["reason"], STANDBY_WPA_UNRESPONSIVE)
            self.assertTrue(fake_scanner.stopped)
            self.assertEqual(res["frames_captured"], 1)
            self.assertTrue(res["bt_state_restore"]["restored"])

    def test_scan_aborts_cleanly_on_usb_unplug_disconnect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ds = os.path.join(tmp, "deck_state.json")
            self._write_deck_state(ds, wifi="LIVE")
            mon = WifiCoexistenceMonitor(
                deck_state_path=ds,
                wpa_query_fn=lambda cmd, sock, timeout: (True, "PONG" if cmd == "PING" else "wpa_state=COMPLETED"),
            )
            verified_matrix = {
                "backends": {
                    BACKEND_USB_OTG: {"status": BACKEND_VERIFIED, "can_passive_scan": True},
                }
            }
            fake_scanner = _FakeScanner(BACKEND_USB_OTG, [BackendDisconnectedError("errno_19")])

            res = run_passive_scan_mode(
                duration_sec=5.0,
                out_dir=Path(tmp) / "out",
                lockfile=os.path.join(tmp, "ble_lab.lock"),
                env={ENV_OPT_IN: "1"},
                discovery_fn=lambda: verified_matrix,
                scanner_factory=lambda name, m: fake_scanner,
                coex_monitor=mon,
                install_signal_handlers=False,
            )
            self.assertEqual(res["state"], STATE_STANDBY)
            self.assertEqual(res["reason"], STANDBY_BACKEND_DISCONNECTED)
            self.assertTrue(fake_scanner.stopped)

    def test_bt_state_guard_restores_prior_state_when_modified(self) -> None:
        cmds: List[Sequence[str]] = []
        guard = BluetoothStateGuard(
            prior_enabled=False,
            cmd_bin="/system/bin/cmd",
            run_cmd=lambda argv, timeout: cmds.append(argv),
        )
        guard.mark_modified()
        out = guard.restore()
        self.assertTrue(out["restored"])
        self.assertEqual(out["detail"], "restored_bt_disable")
        self.assertEqual(cmds, [["/system/bin/cmd", "bluetooth_manager", "disable"]])


class TestGraduationVerifier(unittest.TestCase):
    def test_verify_gates_pass_and_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            # Pending when empty
            pending = evaluate_all_gates(out_dir)
            self.assertFalse(pending["graduation_ready"])
            self.assertEqual(pending["production_promotion"], "BLOCKED")

            # Write valid real-signal frame + passing 30-min soak report
            rec = parse_hci_le_adv_packet(
                _build_hci_le_adv_report(bytes([0x66, 0x55, 0x44, 0x33, 0x22, 0x11]), bytes.fromhex("020106"), -55),
                backend=BACKEND_USB_OTG,
            )[0]
            (out_dir / "ble_ads.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
            soak = {
                "status": "PASS",
                "elapsed_sec": 1805.0,
                "peak_total_rss_mb": 190.4,
                "synthetic_frames": 0,
                "coexistence": {
                    "samples_total": 900,
                    "samples_healthy": 900,
                    "wifi_disconnects": 0,
                    "wpa_failures": 0,
                    "continuous_wifi_live": True,
                },
            }
            (out_dir / "latest_soak.json").write_text(json.dumps(soak), encoding="utf-8")

            passed = evaluate_all_gates(out_dir, known_beacon_mac="11:22:33:44:55:66")
            self.assertTrue(passed["graduation_ready"])
            self.assertEqual(passed["production_promotion"], "ELIGIBLE")

            # Fail if RSS exceeds 350 MB
            soak["peak_total_rss_mb"] = 360.0
            (out_dir / "latest_soak.json").write_text(json.dumps(soak), encoding="utf-8")
            failed_rss = evaluate_all_gates(out_dir, known_beacon_mac="11:22:33:44:55:66")
            self.assertFalse(failed_rss["graduation_ready"])


if __name__ == "__main__":
    unittest.main()
