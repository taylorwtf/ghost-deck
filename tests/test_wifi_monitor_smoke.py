#!/usr/bin/env python3
"""Offline unit tests for deck/lab/wifi_monitor_smoke.py and gates integration."""

from __future__ import annotations

import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab import (
    gates as lab_gates,
    prima_con_mode,
    runtime as lab_runtime,
    wifi_monitor_probe as wmp,
    wifi_monitor_smoke as wms,
)


def _mac_bytes(mac: str) -> bytes:
    return bytes(int(part, 16) for part in mac.split(":"))


def _build_radiotap(
    *,
    present_words: List[int],
    fields: bytes,
    version: int = 0,
    pad: int = 0,
    override_len: Optional[int] = None,
) -> bytes:
    header_len = 4 + 4 * len(present_words) + len(fields)
    it_len = header_len if override_len is None else override_len
    out = bytearray(struct.pack("<BBH", version, pad, it_len))
    for word in present_words:
        out.extend(struct.pack("<I", word))
    out.extend(fields)
    return bytes(out)


def _build_beacon_frame(
    *,
    ta: str = "aa:bb:cc:dd:ee:01",
    bssid: str = "aa:bb:cc:dd:ee:01",
    tsft_us: int = 123456789,
    flags: Optional[int] = 0x00,
    rate_mbps: float = 1.0,
    freq_mhz: int = 2437,
    signal_dbm: int = -54,
    noise_dbm: Optional[int] = -92,
) -> bytes:
    present = (1 << 0) | (1 << 2) | (1 << 3) | (1 << 5)
    if flags is not None:
        present |= 1 << 1
    if noise_dbm is not None:
        present |= 1 << 6
    fields = bytearray()
    fields.extend(struct.pack("<Q", tsft_us))
    if flags is not None:
        fields.extend(struct.pack("<B", flags))
    fields.extend(struct.pack("<B", int(rate_mbps * 2)))
    if len(fields) % 2 != 0:
        fields.append(0)
    fields.extend(struct.pack("<HH", freq_mhz, 0x00A0))
    fields.extend(struct.pack("<b", signal_dbm))
    if noise_dbm is not None:
        fields.extend(struct.pack("<b", noise_dbm))
    rt = _build_radiotap(present_words=[present], fields=bytes(fields))

    fc = (0 << 0) | (0 << 2) | (8 << 4)  # mgmt beacon
    dot11 = (
        struct.pack("<HH", fc, 0)
        + _mac_bytes("ff:ff:ff:ff:ff:ff")
        + _mac_bytes(ta)
        + _mac_bytes(bssid)
        + struct.pack("<H", 0x0010)
    )
    return rt + dot11


def _build_ack_control_frame(*, signal_dbm: int = -65) -> bytes:
    rt = _build_radiotap(present_words=[1 << 5], fields=struct.pack("<b", signal_dbm))
    fc = (1 << 2) | (13 << 4)  # ctrl ACK (10 bytes)
    return rt + struct.pack("<HH", fc, 0) + _mac_bytes("aa:aa:aa:aa:aa:aa")


class _FakePacketSource:
    """Deterministic in-memory AF_PACKET capture stub for offline smoke tests."""

    def __init__(
        self,
        packets: Sequence[Any],
        *,
        raise_on_open: Optional[Exception] = None,
        raise_on_recv: Optional[Exception] = None,
        raise_after_n: int = 0,
    ) -> None:
        self._packets = list(packets)
        self._idx = 0
        self._raise_on_open = raise_on_open
        self._raise_on_recv = raise_on_recv
        self._raise_after_n = raise_after_n
        self.opened = False
        self.closed = False

    def open(self) -> None:
        if self._raise_on_open is not None:
            raise self._raise_on_open
        self.opened = True

    def recv(self, timeout_s: float = 0.05) -> Any:
        if self._raise_on_recv is not None and self._idx >= self._raise_after_n:
            raise self._raise_on_recv
        if self._idx < len(self._packets):
            item = self._packets[self._idx]
            self._idx += 1
            return item
        time.sleep(min(timeout_s, 0.01))
        return None

    def close(self) -> None:
        self.closed = True


class _SmokeFixtureMixin:
    def _init_fixture(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wifi_monitor_smoke_test_")
        self.tmpdir = Path(self._tmp.name)
        self.con_mode = self.tmpdir / "con_mode"
        self.con_mode.write_text("0\n", encoding="utf-8")
        self.usb_state = self.tmpdir / "usb_state"
        self.usb_state.write_text("CONFIGURED\n", encoding="utf-8")
        self.usb_functions = self.tmpdir / "usb_functions"
        self.usb_functions.write_text("mtp,adb\n", encoding="utf-8")
        self.sys_net_root = self.tmpdir / "sys_net"
        (self.sys_net_root / "wlan0").mkdir(parents=True)
        (self.sys_net_root / "wlan0" / "type").write_text(
            f"{wmp.ARPHRD_ETHER}\n", encoding="utf-8"
        )
        self.out_dir = self.tmpdir / "wifi_monitor_smoke"
        self.lock_path = self.tmpdir / "prima_con_mode.lock"
        self.commands_seen: List[List[str]] = []
        self.timers_spawned: List[wms.RollbackTimerHandle] = []

    def _cleanup_fixture(self) -> None:
        self._tmp.cleanup()

    def _ok_command_runner(
        self, cmd: Sequence[str], timeout_s: float = 5.0
    ) -> prima_con_mode.CommandResult:
        cmd_list = list(cmd)
        self.commands_seen.append(cmd_list)
        if cmd_list[:2] == ["getprop", "service.adb.tcp.port"]:
            return prima_con_mode.CommandResult(returncode=0, stdout="-1\n")
        if cmd_list[:1] == ["getprop"]:
            return prima_con_mode.CommandResult(returncode=1, stdout="")
        if cmd_list[:4] == ["ip", "link", "set", "dev"]:
            return prima_con_mode.CommandResult(returncode=0, stdout="")
        return prima_con_mode.CommandResult(returncode=1, stdout="")

    def _fake_timer_spawner(self, cmd: Sequence[str]) -> wms.RollbackTimerHandle:
        cmd_list = list(cmd)
        handle = wms.RollbackTimerHandle(
            cmd=cmd_list,
            delay_s=int(cmd_list[4]),
            pid=99999,
            process=None,
        )
        self.timers_spawned.append(handle)
        return handle


class TestRadiotapBufferValidation(unittest.TestCase):
    def test_valid_beacon_and_control_buffers_pass(self) -> None:
        beacon = _build_beacon_frame(signal_dbm=-51, noise_dbm=-93, freq_mhz=5180)
        res = wms.validate_radiotap_buffer(beacon)
        self.assertTrue(res.valid)
        self.assertFalse(res.badfcs)
        self.assertEqual(res.reason, wms.REASON_OK)
        self.assertIsNotNone(res.header)
        assert res.header is not None
        self.assertEqual(res.header.signal_dbm, -51)
        self.assertEqual(res.header.noise_dbm, -93)
        self.assertEqual(res.header.freq_mhz, 5180)
        self.assertIsNotNone(res.dot11)
        assert res.dot11 is not None
        self.assertEqual(res.dot11.frame_type_name, "mgmt")

        ack = _build_ack_control_frame(signal_dbm=-64)
        res_ack = wms.validate_radiotap_buffer(ack)
        self.assertTrue(res_ack.valid)
        self.assertIsNotNone(res_ack.dot11)
        assert res_ack.dot11 is not None
        self.assertEqual(res_ack.dot11.frame_type_name, "ctrl")

    def test_badfcs_buffer_is_rejected_and_flagged(self) -> None:
        badfcs_pkt = _build_beacon_frame(flags=wmp.RADIOTAP_FLAG_BADFCS)
        res = wms.validate_radiotap_buffer(badfcs_pkt)
        self.assertFalse(res.valid)
        self.assertTrue(res.badfcs)
        self.assertEqual(res.reason, "RADIOTAP_BADFCS")

    def test_malformed_and_truncated_buffers_rejected(self) -> None:
        cases = [
            (b"", "TRUNCATED_RADIOTAP_HEADER"),
            (b"\x00\x00\x08", "TRUNCATED_RADIOTAP_HEADER"),
            (struct.pack("<BBHI", 1, 0, 8, 0), "INVALID_RADIOTAP_HEADER"),
            (struct.pack("<BBHI", 0, 0, 4, 0), "INVALID_RADIOTAP_HEADER"),
            (struct.pack("<BBHI", 0, 0, 64, 0), "INVALID_RADIOTAP_HEADER"),
            (struct.pack("<BBHI", 0, 0, 8, 0x80000000), "INVALID_RADIOTAP_HEADER"),
            (struct.pack("<BBHI", 0, 0, 8, 0), "INVALID_DOT11_HEADER"),
            (
                struct.pack("<BBHI", 0, 0, 8, 0) + struct.pack("<H", 0x0003),
                "INVALID_DOT11_HEADER",
            ),
        ]
        for buf, expected_reason in cases:
            with self.subTest(expected_reason=expected_reason, size=len(buf)):
                res = wms.validate_radiotap_buffer(buf)
                self.assertFalse(res.valid)
                self.assertFalse(res.badfcs)
                self.assertEqual(res.reason, expected_reason)


class TestSafetyGuardsAndOptIn(unittest.TestCase, _SmokeFixtureMixin):
    def setUp(self) -> None:
        self._init_fixture()

    def tearDown(self) -> None:
        self._cleanup_fixture()

    def test_refuses_without_confirm_drop_wlan0_flag_api_and_cli(self) -> None:
        report = wms.run_smoke(
            confirm_drop_wlan0=False,
            duration_s=1.0,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            sys_net_root=self.sys_net_root,
            out_dir=self.out_dir,
            lock_path=self.lock_path,
            env={},
            command_runner=self._ok_command_runner,
            timer_spawner=self._fake_timer_spawner,
        )
        self.assertEqual(report["status"], wms.STATUS_STANDBY)
        self.assertFalse(report["passed"])
        self.assertEqual(report["reason"], wms.REASON_CONFIRM_DROP_REQUIRED)
        self.assertFalse(report["rollback_timer_armed"])
        self.assertEqual(self.timers_spawned, [])
        self.assertEqual(self.commands_seen, [])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

        # CLI without --confirm-drop-wlan0 exits 2
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = wms.main(
                [
                    "--duration-s",
                    "1.0",
                    "--con-mode-path",
                    str(self.con_mode),
                    "--usb-state-path",
                    str(self.usb_state),
                    "--usb-functions-path",
                    str(self.usb_functions),
                    "--out-dir",
                    str(self.out_dir),
                    "--lock-file",
                    str(self.lock_path),
                    "--compact",
                ]
            )
        self.assertEqual(rc, 2)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["reason"], wms.REASON_CONFIRM_DROP_REQUIRED)

    def test_refuses_wifi_ssh_and_unverified_usb_adb(self) -> None:
        # 1. Wi-Fi SSH session refused even with --confirm-drop-wlan0
        rep_ssh = wms.run_smoke(
            confirm_drop_wlan0=True,
            duration_s=1.0,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            sys_net_root=self.sys_net_root,
            out_dir=self.out_dir,
            lock_path=self.lock_path,
            env={"SSH_CONNECTION": "192.168.1.10 55555 192.168.1.20 22"},
            command_runner=self._ok_command_runner,
            timer_spawner=self._fake_timer_spawner,
        )
        self.assertEqual(rep_ssh["status"], wms.STATUS_FAIL)
        self.assertFalse(rep_ssh["passed"])
        self.assertEqual(rep_ssh["reason"], prima_con_mode.REASON_WIFI_TRANSPORT_REFUSED)
        self.assertEqual(self.timers_spawned, [])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

        # 2. Disconnected USB / missing ADB refused
        self.usb_state.write_text("DISCONNECTED\n", encoding="utf-8")
        rep_usb = wms.run_smoke(
            confirm_drop_wlan0=True,
            duration_s=1.0,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            sys_net_root=self.sys_net_root,
            out_dir=self.out_dir,
            lock_path=self.lock_path,
            env={},
            command_runner=self._ok_command_runner,
            timer_spawner=self._fake_timer_spawner,
        )
        self.assertEqual(rep_usb["status"], wms.STATUS_FAIL)
        self.assertFalse(rep_usb["passed"])
        self.assertEqual(rep_usb["reason"], prima_con_mode.REASON_USB_ADB_UNVERIFIED)
        self.assertEqual(self.timers_spawned, [])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

    def test_enforces_10_second_duration_cap_and_symlink_safety(self) -> None:
        with self.assertRaises(ValueError):
            wms.run_smoke(confirm_drop_wlan0=True, duration_s=10.5)
        with self.assertRaises(ValueError):
            wms.run_smoke(confirm_drop_wlan0=True, duration_s=0.0)
        with self.assertRaises(ValueError):
            wms.run_smoke(confirm_drop_wlan0=True, duration_s=float("nan"))

        sym_con = self.tmpdir / "con_mode_link"
        os.symlink(self.con_mode, sym_con)
        rep_sym = wms.run_smoke(
            confirm_drop_wlan0=True,
            duration_s=1.0,
            con_mode_path=sym_con,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            sys_net_root=self.sys_net_root,
            out_dir=self.out_dir,
            lock_path=self.lock_path,
            env={},
            command_runner=self._ok_command_runner,
            timer_spawner=self._fake_timer_spawner,
        )
        self.assertEqual(rep_sym["status"], wms.STATUS_STANDBY)
        self.assertEqual(rep_sym["reason"], prima_con_mode.REASON_UNSAFE_SYMLINK)
        self.assertEqual(self.timers_spawned, [])

    def test_respects_shared_prima_con_mode_lock_contention(self) -> None:
        holder = lab_runtime.LabInstanceLock(self.lock_path)
        self.assertTrue(holder.try_acquire().acquired)
        try:
            rep = wms.run_smoke(
                confirm_drop_wlan0=True,
                duration_s=1.0,
                con_mode_path=self.con_mode,
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                sys_net_root=self.sys_net_root,
                out_dir=self.out_dir,
                lock_path=self.lock_path,
                env={},
                command_runner=self._ok_command_runner,
                timer_spawner=self._fake_timer_spawner,
            )
            self.assertEqual(rep["status"], wms.STATUS_STANDBY)
            self.assertEqual(rep["reason"], lab_runtime.STANDBY_LOCK_CONTENDED)
            self.assertEqual(self.timers_spawned, [])
        finally:
            holder.release()


class TestSmokeExecutionAndRollback(unittest.TestCase, _SmokeFixtureMixin):
    def setUp(self) -> None:
        self._init_fixture()

    def tearDown(self) -> None:
        self._cleanup_fixture()

    def test_successful_capture_persists_pass_verdict_and_rolls_back(self) -> None:
        beacon = _build_beacon_frame(signal_dbm=-52, noise_dbm=-94, freq_mhz=2437)
        badfcs = _build_beacon_frame(flags=wmp.RADIOTAP_FLAG_BADFCS)
        malformed = b"\x00\x00\x08\x00"  # truncated
        non_rt_addr = ("wlan0", 0x0003, 0, wmp.ARPHRD_ETHER, b"")
        rt_addr = ("wlan0", 0x0003, 0, wmp.ARPHRD_IEEE80211_RADIOTAP, b"")

        source = _FakePacketSource(
            [
                (beacon, non_rt_addr),  # filtered out by ARPHRD check
                (malformed, rt_addr),   # malformed_frames += 1
                (badfcs, rt_addr),      # badfcs_frames += 1
                (beacon, rt_addr),      # valid_radiotap_frames += 1
                (_build_ack_control_frame(), rt_addr),  # valid_radiotap_frames += 2
            ]
        )

        report = wms.run_smoke(
            confirm_drop_wlan0=True,
            duration_s=1.0,
            max_frames=2,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            sys_net_root=self.sys_net_root,
            out_dir=self.out_dir,
            lock_path=self.lock_path,
            env={},
            command_runner=self._ok_command_runner,
            timer_spawner=self._fake_timer_spawner,
            packet_source=source,
            settle_timeout_s=0.1,
        )

        self.assertEqual(report["status"], wms.STATUS_PASS)
        self.assertTrue(report["passed"])
        self.assertEqual(report["reason"], wms.REASON_OK)
        self.assertEqual(report["con_mode_before"], 0)
        self.assertEqual(report["con_mode_during"], 4)
        self.assertEqual(report["con_mode_after"], 0)
        self.assertTrue(report["firmware_accepted_monitor"])
        self.assertEqual(report["raw_packets_received"], 5)
        self.assertEqual(report["valid_radiotap_frames"], 2)
        self.assertEqual(report["badfcs_frames"], 1)
        self.assertEqual(report["malformed_frames"], 1)
        self.assertEqual(report["non_radiotap_packets"], 1)
        self.assertTrue(report["rollback_attempted"])
        self.assertTrue(report["rollback_verified"])
        self.assertTrue(report["iface_up_after_rollback"])
        self.assertTrue(report["rollback_timer_armed"])
        self.assertTrue(report["rollback_timer_cancelled"])
        self.assertTrue(source.opened)
        self.assertTrue(source.closed)

        # con_mode restored to 0 on disk and timer cancelled
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")
        self.assertEqual(len(self.timers_spawned), 1)
        self.assertTrue(self.timers_spawned[0].cancelled)
        self.assertIn(["ip", "link", "set", "dev", "wlan0", "up"], self.commands_seen)

        # Persisted artifacts exist under out_dir and satisfy deck/lab/gates.py
        latest_path = self.out_dir / wms.LATEST_SMOKE_FILENAME
        history_path = self.out_dir / wms.HISTORY_JSONL_FILENAME
        self.assertTrue(latest_path.is_file())
        self.assertTrue(history_path.is_file())

        gate_res = lab_gates.evaluate_wifi_monitor_smoke_gate(self.out_dir)
        self.assertEqual(gate_res["status"], "PASS")
        self.assertEqual(gate_res["valid_radiotap_frames"], 2)
        self.assertTrue(gate_res["rollback_verified"])

    def test_exception_during_capture_invokes_mandatory_rollback(self) -> None:
        con_mode_writes: List[int] = []
        real_write = wms.write_con_mode

        def _spy_write(path: Any, mode: int) -> Optional[str]:
            con_mode_writes.append(mode)
            return real_write(path, mode)

        source = _FakePacketSource(
            [],
            raise_on_recv=RuntimeError("simulated_af_packet_crash"),
        )

        with mock.patch.object(wms, "write_con_mode", side_effect=_spy_write):
            report = wms.run_smoke(
                confirm_drop_wlan0=True,
                duration_s=1.0,
                con_mode_path=self.con_mode,
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                sys_net_root=self.sys_net_root,
                out_dir=self.out_dir,
                lock_path=self.lock_path,
                env={},
                command_runner=self._ok_command_runner,
                timer_spawner=self._fake_timer_spawner,
                packet_source=source,
                settle_timeout_s=0.1,
            )

        self.assertEqual(report["status"], wms.STATUS_FAIL)
        self.assertFalse(report["passed"])
        self.assertIn("CAPTURE_EXCEPTION:RuntimeError:simulated_af_packet_crash", report["failures"])
        self.assertEqual(con_mode_writes, [4, 0])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")
        self.assertTrue(report["rollback_attempted"])
        self.assertTrue(report["rollback_verified"])
        self.assertTrue(report["iface_up_after_rollback"])
        self.assertTrue(source.closed)
        self.assertEqual(len(self.timers_spawned), 1)
        self.assertTrue(self.timers_spawned[0].cancelled)

        # Gate must FAIL on failed smoke report
        gate_res = lab_gates.evaluate_wifi_monitor_smoke_gate(self.out_dir)
        self.assertEqual(gate_res["status"], "FAIL")

    def test_exception_on_socket_open_still_rolls_back(self) -> None:
        source = _FakePacketSource([], raise_on_open=PermissionError("EPERM"))
        report = wms.run_smoke(
            confirm_drop_wlan0=True,
            duration_s=1.0,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            sys_net_root=self.sys_net_root,
            out_dir=self.out_dir,
            lock_path=self.lock_path,
            env={},
            command_runner=self._ok_command_runner,
            timer_spawner=self._fake_timer_spawner,
            packet_source=source,
            settle_timeout_s=0.1,
        )
        self.assertEqual(report["status"], wms.STATUS_FAIL)
        self.assertFalse(report["passed"])
        self.assertTrue(report["rollback_verified"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

    def test_firmware_rejection_rolls_back_and_records_fail(self) -> None:
        # Simulate driver ignoring write of 4 (readback remains 0)
        with mock.patch.object(wms, "write_con_mode", return_value=None):
            report = wms.run_smoke(
                confirm_drop_wlan0=True,
                duration_s=1.0,
                con_mode_path=self.con_mode,
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                sys_net_root=self.sys_net_root,
                out_dir=self.out_dir,
                lock_path=self.lock_path,
                env={},
                command_runner=self._ok_command_runner,
                timer_spawner=self._fake_timer_spawner,
                packet_source=_FakePacketSource([]),
                settle_timeout_s=0.1,
            )
        self.assertEqual(report["status"], wms.STATUS_FAIL)
        self.assertFalse(report["passed"])
        self.assertFalse(report["firmware_accepted_monitor"])
        self.assertEqual(report["reason"], "FIRMWARE_REJECTED_MONITOR:got=0")
        self.assertTrue(report["rollback_verified"])

    def test_zero_valid_frames_fails_with_rollback(self) -> None:
        source = _FakePacketSource([b"\x00\x00\x04\x00"])  # malformed only
        report = wms.run_smoke(
            confirm_drop_wlan0=True,
            duration_s=0.15,
            con_mode_path=self.con_mode,
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            sys_net_root=self.sys_net_root,
            out_dir=self.out_dir,
            lock_path=self.lock_path,
            env={},
            command_runner=self._ok_command_runner,
            timer_spawner=self._fake_timer_spawner,
            packet_source=source,
            settle_timeout_s=0.1,
        )
        self.assertEqual(report["status"], wms.STATUS_FAIL)
        self.assertFalse(report["passed"])
        self.assertEqual(report["reason"], wms.REASON_NO_RADIOTAP_FRAMES)
        self.assertEqual(report["valid_radiotap_frames"], 0)
        self.assertEqual(report["malformed_frames"], 1)
        self.assertTrue(report["rollback_verified"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

    def test_real_background_shell_rollback_timer_restores_con_mode_if_uncancelled(self) -> None:
        self.con_mode.write_text("4\n", encoding="utf-8")
        handle, err = wms.arm_rollback_timer(
            delay_s=1,
            con_mode_path=self.con_mode,
            interface="wlan0",
        )
        self.assertIsNone(err)
        self.assertIsNotNone(handle)
        assert handle is not None
        assert handle.process is not None
        try:
            # Wait for the 1-second detached shell timer to fire and restore con_mode=0
            handle.process.wait(timeout=5.0)
        finally:
            handle.cancel()
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")


class TestGatesIntegrationAndDirectExec(unittest.TestCase):
    def test_evaluate_wifi_monitor_smoke_gate_pending_and_failure_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            pending = lab_gates.evaluate_wifi_monitor_smoke_gate(out_dir)
            self.assertEqual(pending["status"], "PENDING")

            # Corrupt JSON -> FAIL
            latest = out_dir / wms.LATEST_SMOKE_FILENAME
            latest.write_text("{not-json", encoding="utf-8")
            corrupt = lab_gates.evaluate_wifi_monitor_smoke_gate(out_dir)
            self.assertEqual(corrupt["status"], "FAIL")

            # Missing rollback verification -> FAIL
            latest.write_text(
                json.dumps(
                    {
                        "status": "PASS",
                        "passed": True,
                        "firmware_accepted_monitor": True,
                        "valid_radiotap_frames": 5,
                        "raw_packets_received": 5,
                        "rollback_verified": False,
                        "con_mode_after": 4,
                    }
                ),
                encoding="utf-8",
            )
            no_rb = lab_gates.evaluate_wifi_monitor_smoke_gate(out_dir)
            self.assertEqual(no_rb["status"], "FAIL")
            self.assertIn("rollback_verified", no_rb["reason"])
            self.assertIn("con_mode_after", no_rb["reason"])

            # Valid report -> PASS
            latest.write_text(
                json.dumps(
                    {
                        "status": "PASS",
                        "passed": True,
                        "firmware_accepted_monitor": True,
                        "valid_radiotap_frames": 12,
                        "raw_packets_received": 15,
                        "rollback_verified": True,
                        "con_mode_after": 0,
                    }
                ),
                encoding="utf-8",
            )
            ok = lab_gates.evaluate_wifi_monitor_smoke_gate(out_dir)
            self.assertEqual(ok["status"], "PASS")
            self.assertEqual(ok["valid_radiotap_frames"], 12)
            self.assertEqual(ok["con_mode_after"], 0)

    def test_direct_chroot_style_help_execution(self) -> None:
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "deck" / "lab" / "wifi_monitor_smoke.py"), "--help"],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--confirm-drop-wlan0", proc.stdout)


if __name__ == "__main__":
    unittest.main()
