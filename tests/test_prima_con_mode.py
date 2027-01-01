"""Unit tests for deck.lab.prima_con_mode wireless ADB detection and serial matching."""

from __future__ import annotations

import errno
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from typing import Sequence
from unittest import mock

from deck.lab import kernel_tier1, prima_con_mode
from deck.lab import runtime as lab_runtime
from deck.lab import wifi_monitor_probe as wmp
from deck.lab.kernel_tier1 import prima_monitor_probe


def _adb_runner(adb_stdout: str, *, returncode: int = 0, timed_out: bool = False):
    """Build a mock command_runner returning ``adb_stdout`` for ``adb devices -l``."""

    def runner(cmd: Sequence[str], timeout_s: float = 5.0) -> prima_con_mode.CommandResult:
        cmd_list = list(cmd)
        if cmd_list == ["adb", "devices", "-l"]:
            return prima_con_mode.CommandResult(
                returncode=returncode,
                stdout=adb_stdout,
                timed_out=timed_out,
            )
        return prima_con_mode.CommandResult(returncode=1)

    return runner


class TestIsWirelessAdbSerial(unittest.TestCase):
    def test_matches_mdns_tls_and_adb_prefix_serials(self) -> None:
        wireless_serials = [
            "adb-HA0ABCDE-1a2b3c._adb-tls-connect._tcp",
            "adb-HA0ABCDE-1a2b3c._adb-tls-connect._tcp.",
            "adb-HA0ABCDE-1a2b3c._adb-tls-connect._tcp.local",
            "adb-HA0ABCDE-1a2b3c._adb-tls-connect._tcp.local.",
            "adb-HA0ABCDE-1a2b3c._adb-tls-pairing._tcp",
            "adb-HA0ABCDE-1a2b3c._adb-tls-pairing._tcp.local.",
            "device._adb._tcp",
            "device._adb._tcp.",
            "device._adb._tcp.local",
            "device._adb._tcp.local.",
            "custom-instance._adb-tls-connect._tcp",
            "adb-HA0ABCDE-1a2b3c",
            "ADB-HA0ABCDE-1A2B3C._ADB-TLS-CONNECT._TCP",
        ]
        for serial in wireless_serials:
            with self.subTest(serial=serial):
                self.assertTrue(prima_con_mode.is_wireless_adb_serial(serial))

    def test_matches_hostname_ipv4_and_ipv6_port_serials(self) -> None:
        wireless_serials = [
            "192.168.1.50:5555",
            "10.0.0.2:37123",
            "tablet.local:5555",
            "tablet.local.:5555",
            "my-phone_01.lan:42421",
            "localhost:5555",
            "fe80::1:5555",
            "[fe80::1]:5555",
            "[fe80::1%wlan0]:5555",
            "[fe80::1%25wlan0]:37123",
            "[::1]:5555",
            "[::ffff:192.168.1.50]:5555",
        ]
        for serial in wireless_serials:
            with self.subTest(serial=serial):
                self.assertTrue(prima_con_mode.is_wireless_adb_serial(serial))

    def test_allows_valid_usb_and_local_hardware_serials(self) -> None:
        usb_serials = [
            "",
            "   ",
            "HA0ABCDE",
            "0123456789ABCDEF",
            "R58M123456A",
            "FA79A1A01234",
            "emulator-5554",
            "1-1.2",
            "adb_device_1",
        ]
        for serial in usb_serials:
            with self.subTest(serial=serial):
                self.assertFalse(prima_con_mode.is_wireless_adb_serial(serial))


class TestDetectWirelessTcpAdb(unittest.TestCase):
    def test_detects_mdns_hostname_and_bracketed_ipv6_android_serial(self) -> None:
        noop_runner = _adb_runner("")
        cases = [
            "adb-HA0ABCDE-1a2b3c._adb-tls-connect._tcp",
            "adb-HA0ABCDE-1a2b3c._adb-tls-connect._tcp.local.",
            "phone._adb-tls-pairing._tcp",
            "phone._adb._tcp.",
            "tablet.local:5555",
            "[fe80::1]:5555",
            "[fe80::1%wlan0]:5555",
            "192.168.1.50:5555",
        ]
        for serial in cases:
            with self.subTest(serial=serial):
                info = prima_con_mode.detect_wireless_tcp_adb(
                    {"ANDROID_SERIAL": serial},
                    command_runner=noop_runner,
                )
                self.assertIsNotNone(info)
                assert info is not None
                self.assertTrue(info["tcp_adb_detected"])
                self.assertEqual(info["tcp_adb_source"], "android_serial")
                self.assertEqual(info["android_serial"], serial)

    def test_returns_none_for_usb_hardware_serial_when_tcp_props_disabled(self) -> None:
        noop_runner = _adb_runner("")
        info = prima_con_mode.detect_wireless_tcp_adb(
            {"ANDROID_SERIAL": "HA0ABCDE"},
            command_runner=noop_runner,
        )
        self.assertIsNone(info)

    def test_detects_android_11_service_adb_tls_port(self) -> None:
        def runner(cmd: Sequence[str], timeout_s: float = 5.0) -> prima_con_mode.CommandResult:
            if list(cmd) == ["getprop", "service.adb.tls.port"]:
                return prima_con_mode.CommandResult(returncode=0, stdout="39421\n")
            return prima_con_mode.CommandResult(returncode=1)

        info = prima_con_mode.detect_wireless_tcp_adb({}, command_runner=runner)
        self.assertEqual(
            info,
            {
                "tcp_adb_detected": True,
                "tcp_adb_source": "service.adb.tls.port",
                "adb_tcp_port": 39421,
            },
        )

    def test_detects_android_11_persist_adb_tls_server_enable(self) -> None:
        for enabled_val in ("1\n", "true\n", "TRUE\n", " True \n"):
            with self.subTest(enabled_val=enabled_val):
                def runner(
                    cmd: Sequence[str],
                    timeout_s: float = 5.0,
                    val: str = enabled_val,
                ) -> prima_con_mode.CommandResult:
                    if list(cmd) == ["getprop", "persist.adb.tls_server.enable"]:
                        return prima_con_mode.CommandResult(returncode=0, stdout=val)
                    return prima_con_mode.CommandResult(returncode=1)

                info = prima_con_mode.detect_wireless_tcp_adb({}, command_runner=runner)
                self.assertEqual(
                    info,
                    {
                        "tcp_adb_detected": True,
                        "tcp_adb_source": "persist.adb.tls_server.enable",
                        "adb_tls_enabled": True,
                    },
                )

    def test_ignores_disabled_malformed_or_failed_tls_properties(self) -> None:
        inactive_cases = [
            ("service.adb.tls.port", "0\n", 0, False),
            ("service.adb.tls.port", "-1\n", 0, False),
            ("service.adb.tls.port", "", 0, False),
            ("service.adb.tls.port", "not-a-port\n", 0, False),
            ("service.adb.tls.port", "39421\n", 1, False),
            ("service.adb.tls.port", "39421\n", 0, True),
            ("persist.adb.tls_server.enable", "0\n", 0, False),
            ("persist.adb.tls_server.enable", "false\n", 0, False),
            ("persist.adb.tls_server.enable", "FALSE\n", 0, False),
            ("persist.adb.tls_server.enable", "", 0, False),
            ("persist.adb.tls_server.enable", "malformed\n", 0, False),
            ("persist.adb.tls_server.enable", "1\n", 1, False),
            ("persist.adb.tls_server.enable", "1\n", 0, True),
        ]
        for prop, stdout, rc, timed_out in inactive_cases:
            with self.subTest(prop=prop, stdout=stdout, rc=rc, timed_out=timed_out):
                def runner(
                    cmd: Sequence[str],
                    timeout_s: float = 5.0,
                    target_prop: str = prop,
                    out: str = stdout,
                    code: int = rc,
                    to: bool = timed_out,
                ) -> prima_con_mode.CommandResult:
                    if list(cmd) == ["getprop", target_prop]:
                        return prima_con_mode.CommandResult(
                            returncode=code,
                            stdout=out,
                            timed_out=to,
                        )
                    return prima_con_mode.CommandResult(returncode=1)

                self.assertIsNone(
                    prima_con_mode.detect_wireless_tcp_adb({}, command_runner=runner)
                )

    def test_check_transport_safety_refuses_tls_wireless_adb_even_when_usb_configured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            usb_state = tmpdir / "state"
            usb_functions = tmpdir / "functions"
            usb_state.write_text("CONFIGURED\n", encoding="utf-8")
            usb_functions.write_text("mtp,adb\n", encoding="utf-8")

            cases = [
                ("service.adb.tls.port", "39421\n", {"adb_tcp_port": 39421}),
                ("persist.adb.tls_server.enable", "1\n", {"adb_tls_enabled": True}),
            ]
            for prop, val, expected_extra in cases:
                with self.subTest(prop=prop, val=val):
                    def runner(
                        cmd: Sequence[str],
                        timeout_s: float = 5.0,
                        target_prop: str = prop,
                        out: str = val,
                    ) -> prima_con_mode.CommandResult:
                        if list(cmd) == ["getprop", target_prop]:
                            return prima_con_mode.CommandResult(returncode=0, stdout=out)
                        return prima_con_mode.CommandResult(returncode=1)

                    res = prima_con_mode.check_transport_safety(
                        env={},
                        usb_state_path=usb_state,
                        usb_functions_path=usb_functions,
                        command_runner=runner,
                    )
                    self.assertFalse(res["safe"])
                    self.assertFalse(res["usb_adb_verified"])
                    self.assertEqual(res["reason"], prima_con_mode.REASON_WIFI_TRANSPORT_REFUSED)
                    self.assertTrue(res.get("tcp_adb_detected"))
                    self.assertEqual(res.get("tcp_adb_source"), prop)
                    for key, expected in expected_extra.items():
                        self.assertEqual(res.get(key), expected)


class TestParseAdbDevices(unittest.TestCase):
    def test_parse_adb_usb_and_online_devices_filters_wireless_and_non_online(self) -> None:
        stdout = "\n".join(
            [
                "* daemon not running; starting now at tcp:5037",
                "* daemon started successfully",
                "List of devices attached",
                "HA0ABCDE               device usb:1-1 product:bullhead model:Nexus_5X device:bullhead transport_id:1",
                "adb-HA0ABCDE-1a2b3c._adb-tls-connect._tcp device usb:1-9 product:bullhead transport_id:2",
                "tablet.local:5555      device usb:1-8 product:tablet transport_id:3",
                "[fe80::1]:5555         device usb:1-7 product:ipv6dev transport_id:4",
                "[fe80::1%wlan0]:5555   device product:ipv6zone transport_id:5",
                "OFFLINE123             offline usb:1-2 transport_id:6",
                "UNAUTH456              unauthorized usb:1-3 transport_id:7",
                "NOUSB789               device product:generic transport_id:8",
                "",
            ]
        )
        usb_serials = prima_con_mode.parse_adb_usb_devices(stdout)
        online_serials = prima_con_mode.parse_adb_online_devices(stdout)

        self.assertEqual(usb_serials, ["HA0ABCDE"])
        self.assertEqual(
            online_serials,
            [
                "HA0ABCDE",
                "adb-HA0ABCDE-1a2b3c._adb-tls-connect._tcp",
                "tablet.local:5555",
                "[fe80::1]:5555",
                "[fe80::1%wlan0]:5555",
                "NOUSB789",
            ],
        )


class TestCheckTransportSafetyMethod2(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)
        self.missing_state = self.tmpdir / "missing_usb_state"
        self.missing_functions = self.tmpdir / "missing_usb_functions"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _check(self, env: dict[str, str], adb_stdout: str) -> dict:
        return prima_con_mode.check_transport_safety(
            env=env,
            usb_state_path=self.missing_state,
            usb_functions_path=self.missing_functions,
            command_runner=_adb_runner(adb_stdout),
        )

    def test_refuses_wireless_android_serial_even_with_usb_device_attached(self) -> None:
        adb_out = "List of devices attached\nHA0ABCDE\tdevice usb:1-1 product:p model:m\n"
        wireless_targets = [
            "adb-HA0ABCDE-1a2b3c._adb-tls-connect._tcp",
            "adb-HA0ABCDE-1a2b3c._adb-tls-connect._tcp.local.",
            "tablet.local:5555",
            "[fe80::1]:5555",
            "[fe80::1%wlan0]:5555",
        ]
        for serial in wireless_targets:
            with self.subTest(serial=serial):
                res = self._check({"ANDROID_SERIAL": serial}, adb_out)
                self.assertFalse(res["safe"])
                self.assertFalse(res["usb_adb_verified"])
                self.assertEqual(res["reason"], prima_con_mode.REASON_WIFI_TRANSPORT_REFUSED)
                self.assertTrue(res.get("tcp_adb_detected"))
                self.assertEqual(res.get("android_serial"), serial)

    def test_refuses_mismatched_android_serial_when_unrelated_usb_device_attached(self) -> None:
        adb_out = "List of devices attached\nHA0ABCDE\tdevice usb:1-1 product:p model:m\n"
        res = self._check({"ANDROID_SERIAL": "UNRELATED_TARGET_SERIAL"}, adb_out)
        self.assertFalse(res["safe"])
        self.assertFalse(res["usb_adb_verified"])
        self.assertIsNone(res["verification_method"])
        self.assertEqual(res["reason"], prima_con_mode.REASON_USB_ADB_UNVERIFIED)

    def test_accepts_matching_android_serial_even_with_other_devices_present(self) -> None:
        adb_out = "\n".join(
            [
                "List of devices attached",
                "HA0ABCDE\tdevice usb:1-1 product:p model:m",
                "OTHERUSB\tdevice usb:1-2 product:p model:m",
                "adb-HA0ABCDE-1a2b3c._adb-tls-connect._tcp\tdevice product:p model:m",
            ]
        )
        res = self._check({"ANDROID_SERIAL": "HA0ABCDE"}, adb_out)
        self.assertTrue(res["safe"])
        self.assertTrue(res["usb_adb_verified"])
        self.assertEqual(res["verification_method"], "adb_devices_usb")
        self.assertEqual(res["usb_adb_devices"], ["HA0ABCDE", "OTHERUSB"])
        self.assertEqual(res["reason"], "OK")

    def test_accepts_single_online_usb_device_when_android_serial_unset(self) -> None:
        adb_out = "\n".join(
            [
                "List of devices attached",
                "HA0ABCDE\tdevice usb:1-1 product:p model:m",
                "OFFLINE1\toffline usb:1-2",
                "UNAUTH02\tunauthorized usb:1-3",
            ]
        )
        res = self._check({}, adb_out)
        self.assertTrue(res["safe"])
        self.assertTrue(res["usb_adb_verified"])
        self.assertEqual(res["verification_method"], "adb_devices_usb")
        self.assertEqual(res["usb_adb_devices"], ["HA0ABCDE"])
        self.assertEqual(res["reason"], "OK")

    def test_refuses_mixed_usb_and_wireless_devices_when_android_serial_unset(self) -> None:
        adb_out = "\n".join(
            [
                "List of devices attached",
                "HA0ABCDE\tdevice usb:1-1 product:p model:m",
                "adb-HA0ABCDE-1a2b3c._adb-tls-connect._tcp\tdevice product:p model:m",
            ]
        )
        res = self._check({}, adb_out)
        self.assertFalse(res["safe"])
        self.assertFalse(res["usb_adb_verified"])
        self.assertEqual(res["reason"], prima_con_mode.REASON_USB_ADB_UNVERIFIED)

    def test_refuses_multiple_online_usb_devices_when_android_serial_unset(self) -> None:
        adb_out = "\n".join(
            [
                "List of devices attached",
                "HA0ABCDE\tdevice usb:1-1 product:p model:m",
                "SECOND99\tdevice usb:1-2 product:p model:m",
            ]
        )
        res = self._check({}, adb_out)
        self.assertFalse(res["safe"])
        self.assertFalse(res["usb_adb_verified"])
        self.assertEqual(res["reason"], prima_con_mode.REASON_USB_ADB_UNVERIFIED)

    def test_refuses_single_wireless_device_even_with_spoofed_usb_token(self) -> None:
        adb_out = "List of devices attached\nadb-HA0ABCDE-1a2b3c._adb-tls-connect._tcp\tdevice usb:1-1\n"
        res = self._check({}, adb_out)
        self.assertFalse(res["safe"])
        self.assertFalse(res["usb_adb_verified"])
        self.assertEqual(res["reason"], prima_con_mode.REASON_USB_ADB_UNVERIFIED)


class TestCallersRefuseWirelessAndAmbiguousTransport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)
        self.con_mode = self.tmpdir / "con_mode"
        self.con_mode.write_text("0\n", encoding="utf-8")
        self.missing_state = self.tmpdir / "missing_usb_state"
        self.missing_functions = self.tmpdir / "missing_usb_functions"
        self.lockfile = self.tmpdir / "prima_con_mode.lock"
        self.state_file = self.tmpdir / "state.json"
        self.jsonl_file = self.tmpdir / "events.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_wifi_monitor_probe_refuses_mdns_and_mismatched_serial(self) -> None:
        adb_out = "List of devices attached\nHA0ABCDE\tdevice usb:1-1 product:p\n"
        runner = _adb_runner(adb_out)

        res_mdns = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=1.0,
            con_mode_path=str(self.con_mode),
            lockfile=str(self.lockfile),
            state_file=str(self.state_file),
            jsonl_path=str(self.jsonl_file),
            env={"ANDROID_SERIAL": "adb-HA0ABCDE-1a2b3c._adb-tls-connect._tcp"},
            usb_state_path=str(self.missing_state),
            usb_functions_path=str(self.missing_functions),
            command_runner=runner,
        )
        self.assertEqual(res_mdns["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res_mdns["reason"], prima_con_mode.REASON_WIFI_TRANSPORT_REFUSED)
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

        res_mismatch = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=1.0,
            con_mode_path=str(self.con_mode),
            lockfile=str(self.lockfile),
            state_file=str(self.state_file),
            jsonl_path=str(self.jsonl_file),
            env={"ANDROID_SERIAL": "UNRELATED_TARGET_SERIAL"},
            usb_state_path=str(self.missing_state),
            usb_functions_path=str(self.missing_functions),
            command_runner=runner,
        )
        self.assertEqual(res_mismatch["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res_mismatch["reason"], prima_con_mode.REASON_USB_ADB_UNVERIFIED)
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

    def test_kernel_tier1_prima_monitor_probe_refuses_ipv6_and_ambiguous_multi_device(self) -> None:
        adb_out = "\n".join(
            [
                "List of devices attached",
                "HA0ABCDE\tdevice usb:1-1 product:p",
                "tablet.local:5555\tdevice product:p",
            ]
        )
        runner = _adb_runner(adb_out)
        report_path = self.tmpdir / "tier1_report.json"
        history_path = self.tmpdir / "tier1_history.jsonl"

        rep_ipv6 = prima_monitor_probe.run_probe(
            execute=True,
            duration_s=1.0,
            con_mode_path=self.con_mode,
            usb_state_path=self.missing_state,
            usb_functions_path=self.missing_functions,
            report_path=report_path,
            history_path=history_path,
            lock_path=self.lockfile,
            env={
                kernel_tier1.ENV_OPT_IN: "1",
                "ANDROID_SERIAL": "[fe80::1%wlan0]:5555",
            },
            command_runner=runner,
        )
        self.assertEqual(rep_ipv6["reason"], prima_con_mode.REASON_WIFI_TRANSPORT_REFUSED)
        self.assertFalse(rep_ipv6["preflight"]["transport"]["safe"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")

        rep_multi = prima_monitor_probe.run_probe(
            execute=True,
            duration_s=1.0,
            con_mode_path=self.con_mode,
            usb_state_path=self.missing_state,
            usb_functions_path=self.missing_functions,
            report_path=report_path,
            history_path=history_path,
            lock_path=self.lockfile,
            env={kernel_tier1.ENV_OPT_IN: "1"},
            command_runner=runner,
        )
        self.assertEqual(rep_multi["reason"], prima_con_mode.REASON_USB_ADB_UNVERIFIED)
        self.assertFalse(rep_multi["preflight"]["transport"]["safe"])
        self.assertEqual(self.con_mode.read_text(encoding="utf-8").strip(), "0")


class TestRegularFileAndNonBlockingIo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_regular_file_missing_and_symlink_behavior_unchanged(self) -> None:
        reg_file = self.tmpdir / "con_mode"
        reg_file.write_text("0\n", encoding="utf-8")

        text, err = prima_con_mode.read_text_no_symlink(reg_file)
        self.assertIsNone(err)
        self.assertEqual(text, "0\n")

        write_err = prima_con_mode.write_text_no_symlink(reg_file, "4\n")
        self.assertIsNone(write_err)
        self.assertEqual(reg_file.read_text(encoding="utf-8"), "4\n")

        missing = self.tmpdir / "does_not_exist"
        text, err = prima_con_mode.read_text_no_symlink(missing)
        self.assertIsNone(text)
        self.assertEqual(err, f"MISSING_FILE:{missing}")
        self.assertEqual(
            prima_con_mode.write_text_no_symlink(missing, "0\n"),
            f"MISSING_FILE:{missing}",
        )

        symlink = self.tmpdir / "con_mode_link"
        os.symlink(reg_file, symlink)
        text, err = prima_con_mode.read_text_no_symlink(symlink)
        self.assertIsNone(text)
        self.assertEqual(err, f"UNSAFE_SYMLINK:{symlink}")
        self.assertEqual(
            prima_con_mode.write_text_no_symlink(symlink, "0\n"),
            f"UNSAFE_SYMLINK:{symlink}",
        )

        broken_link = self.tmpdir / "broken_link"
        os.symlink(missing, broken_link)
        text, err = prima_con_mode.read_text_no_symlink(broken_link)
        self.assertIsNone(text)
        self.assertEqual(err, f"UNSAFE_SYMLINK:{broken_link}")
        self.assertEqual(
            prima_con_mode.write_text_no_symlink(broken_link, "0\n"),
            f"UNSAFE_SYMLINK:{broken_link}",
        )

    def test_rejects_fifo_without_blocking(self) -> None:
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo not available on this platform")
        fifo_path = self.tmpdir / "con_mode_fifo"
        os.mkfifo(fifo_path)

        t0 = time.monotonic()
        text, read_err = prima_con_mode.read_text_no_symlink(fifo_path)
        read_elapsed = time.monotonic() - t0
        self.assertIsNone(text)
        self.assertEqual(read_err, f"NOT_REGULAR_FILE:{fifo_path}")
        self.assertLess(read_elapsed, 1.0)

        t1 = time.monotonic()
        write_err = prima_con_mode.write_text_no_symlink(fifo_path, "0\n")
        write_elapsed = time.monotonic() - t1
        self.assertEqual(write_err, f"NOT_REGULAR_FILE:{fifo_path}")
        self.assertLess(write_elapsed, 1.0)

    def test_rejects_directory_target(self) -> None:
        dir_path = self.tmpdir / "subdir"
        dir_path.mkdir()

        text, read_err = prima_con_mode.read_text_no_symlink(dir_path)
        self.assertIsNone(text)
        self.assertEqual(read_err, f"NOT_REGULAR_FILE:{dir_path}")

        write_err = prima_con_mode.write_text_no_symlink(dir_path, "0\n")
        self.assertEqual(write_err, f"NOT_REGULAR_FILE:{dir_path}")

    def test_post_open_fstat_and_nonblock_guard_toctou_fifo_swap_and_close_fd(self) -> None:
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo not available on this platform")
        fifo_path = self.tmpdir / "swapped_fifo"
        os.mkfifo(fifo_path)

        fake_reg_stat = os.stat_result((stat.S_IFREG | 0o600, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        opened_fds: list[int] = []
        closed_fds: list[int] = []
        real_open = os.open
        real_close = os.close

        def tracking_open(path: str, flags: int, *args, **kwargs) -> int:
            fd = real_open(path, flags, *args, **kwargs)
            opened_fds.append(fd)
            return fd

        def tracking_close(fd: int) -> None:
            closed_fds.append(fd)
            real_close(fd)

        # Simulate path swapped from regular file to FIFO between lstat() and open().
        with (
            mock.patch.object(os, "lstat", return_value=fake_reg_stat),
            mock.patch.object(os, "open", side_effect=tracking_open),
            mock.patch.object(os, "close", side_effect=tracking_close),
        ):
            t0 = time.monotonic()
            text, read_err = prima_con_mode.read_text_no_symlink(fifo_path)
            self.assertLess(time.monotonic() - t0, 1.0)
            self.assertIsNone(text)
            self.assertEqual(read_err, f"NOT_REGULAR_FILE:{fifo_path}")
            self.assertEqual(len(opened_fds), 1)
            self.assertEqual(closed_fds, opened_fds)

            # O_WRONLY | O_NONBLOCK on a FIFO with no reader raises ENXIO -> NOT_REGULAR_FILE.
            t1 = time.monotonic()
            write_err = prima_con_mode.write_text_no_symlink(fifo_path, "0\n")
            self.assertLess(time.monotonic() - t1, 1.0)
            self.assertEqual(write_err, f"NOT_REGULAR_FILE:{fifo_path}")

    def test_post_open_toctou_directory_and_enxio_mapping(self) -> None:
        dir_path = self.tmpdir / "swapped_dir"
        dir_path.mkdir()
        fake_reg_stat = os.stat_result((stat.S_IFREG | 0o600, 0, 0, 1, 0, 0, 0, 0, 0, 0))

        with mock.patch.object(os, "lstat", return_value=fake_reg_stat):
            text, read_err = prima_con_mode.read_text_no_symlink(dir_path)
            self.assertIsNone(text)
            self.assertEqual(read_err, f"NOT_REGULAR_FILE:{dir_path}")

            write_err = prima_con_mode.write_text_no_symlink(dir_path, "0\n")
            self.assertEqual(write_err, f"NOT_REGULAR_FILE:{dir_path}")

        with (
            mock.patch.object(os, "lstat", return_value=fake_reg_stat),
            mock.patch.object(os, "open", side_effect=OSError(errno.ENXIO, "no reader")),
        ):
            text, read_err = prima_con_mode.read_text_no_symlink(dir_path)
            self.assertIsNone(text)
            self.assertEqual(read_err, f"NOT_REGULAR_FILE:{dir_path}")

    def test_parent_symlink_loop_maps_eloop_to_unsafe_symlink(self) -> None:
        loop_a = self.tmpdir / "loop_a"
        loop_b = self.tmpdir / "loop_b"
        os.symlink(loop_b, loop_a)
        os.symlink(loop_a, loop_b)
        target = loop_a / "con_mode"

        text, read_err = prima_con_mode.read_text_no_symlink(target)
        self.assertIsNone(text)
        self.assertEqual(read_err, f"UNSAFE_SYMLINK:{target}")

        write_err = prima_con_mode.write_text_no_symlink(target, "0\n")
        self.assertEqual(write_err, f"UNSAFE_SYMLINK:{target}")

    def test_post_lstat_open_eloop_race_maps_to_unsafe_symlink(self) -> None:
        reg_file = self.tmpdir / "con_mode"
        reg_file.write_text("0\n", encoding="utf-8")
        fake_reg_stat = os.stat_result((stat.S_IFREG | 0o600, 0, 0, 1, 0, 0, 0, 0, 0, 0))

        with (
            mock.patch.object(os, "lstat", return_value=fake_reg_stat),
            mock.patch.object(
                os,
                "open",
                side_effect=OSError(errno.ELOOP, "Too many levels of symbolic links"),
            ),
        ):
            text, read_err = prima_con_mode.read_text_no_symlink(reg_file)
            self.assertIsNone(text)
            self.assertEqual(read_err, f"UNSAFE_SYMLINK:{reg_file}")

            write_err = prima_con_mode.write_text_no_symlink(reg_file, "4\n")
            self.assertEqual(write_err, f"UNSAFE_SYMLINK:{reg_file}")

    def test_non_eloop_lstat_and_open_errors_preserve_open_error_token(self) -> None:
        target = self.tmpdir / "restricted"
        target.write_text("0\n", encoding="utf-8")
        fake_reg_stat = os.stat_result((stat.S_IFREG | 0o600, 0, 0, 1, 0, 0, 0, 0, 0, 0))

        with mock.patch.object(
            os, "lstat", side_effect=OSError(errno.EACCES, "Permission denied")
        ):
            text, read_err = prima_con_mode.read_text_no_symlink(target)
            self.assertIsNone(text)
            self.assertEqual(read_err, f"OPEN_ERROR:{errno.EACCES}:{target}")
            self.assertEqual(
                prima_con_mode.write_text_no_symlink(target, "0\n"),
                f"OPEN_ERROR:{errno.EACCES}:{target}",
            )

        with (
            mock.patch.object(os, "lstat", return_value=fake_reg_stat),
            mock.patch.object(
                os, "open", side_effect=OSError(errno.EACCES, "Permission denied")
            ),
        ):
            text, read_err = prima_con_mode.read_text_no_symlink(target)
            self.assertIsNone(text)
            self.assertEqual(read_err, f"OPEN_ERROR:{errno.EACCES}:{target}")
            self.assertEqual(
                prima_con_mode.write_text_no_symlink(target, "0\n"),
                f"OPEN_ERROR:{errno.EACCES}:{target}",
            )

    def test_check_transport_safety_fails_closed_on_eloop_even_with_usb_adb_device(self) -> None:
        loop_a = self.tmpdir / "usb_loop_a"
        loop_b = self.tmpdir / "usb_loop_b"
        os.symlink(loop_b, loop_a)
        os.symlink(loop_a, loop_b)
        loop_state = loop_a / "state"
        loop_functions = loop_a / "functions"
        valid_state = self.tmpdir / "valid_state"
        valid_state.write_text("CONFIGURED\n", encoding="utf-8")
        valid_functions = self.tmpdir / "valid_functions"
        valid_functions.write_text("mtp,adb\n", encoding="utf-8")

        adb_out = "List of devices attached\nHA0ABCDE\tdevice usb:1-1 product:p model:m\n"
        seen_cmds: list[list[str]] = []

        def tracking_runner(
            cmd: Sequence[str], timeout_s: float = 5.0
        ) -> prima_con_mode.CommandResult:
            cmd_list = list(cmd)
            seen_cmds.append(cmd_list)
            if cmd_list == ["adb", "devices", "-l"]:
                return prima_con_mode.CommandResult(returncode=0, stdout=adb_out)
            return prima_con_mode.CommandResult(returncode=1)

        # Real parent symlink loop on usb_state_path must fail closed and never call adb devices -l.
        res_state = prima_con_mode.check_transport_safety(
            env={},
            usb_state_path=loop_state,
            usb_functions_path=valid_functions,
            command_runner=tracking_runner,
        )
        self.assertFalse(res_state["safe"])
        self.assertFalse(res_state["usb_adb_verified"])
        self.assertIsNone(res_state["verification_method"])
        self.assertEqual(res_state["reason"], prima_con_mode.REASON_UNSAFE_SYMLINK)
        self.assertEqual(res_state["symlink_error"], f"UNSAFE_SYMLINK:{loop_state}")
        self.assertNotIn(["adb", "devices", "-l"], seen_cmds)

        # Real parent symlink loop on usb_functions_path must also fail closed.
        seen_cmds.clear()
        res_func = prima_con_mode.check_transport_safety(
            env={},
            usb_state_path=valid_state,
            usb_functions_path=loop_functions,
            command_runner=tracking_runner,
        )
        self.assertFalse(res_func["safe"])
        self.assertFalse(res_func["usb_adb_verified"])
        self.assertIsNone(res_func["verification_method"])
        self.assertEqual(res_func["reason"], prima_con_mode.REASON_UNSAFE_SYMLINK)
        self.assertEqual(res_func["symlink_error"], f"UNSAFE_SYMLINK:{loop_functions}")
        self.assertNotIn(["adb", "devices", "-l"], seen_cmds)

        # Mocked O_NOFOLLOW os.open ELOOP race on usb_state_path must also fail closed.
        seen_cmds.clear()
        fake_reg_stat = os.stat_result((stat.S_IFREG | 0o600, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        with (
            mock.patch.object(os, "lstat", return_value=fake_reg_stat),
            mock.patch.object(
                os,
                "open",
                side_effect=OSError(errno.ELOOP, "Too many levels of symbolic links"),
            ),
        ):
            res_race = prima_con_mode.check_transport_safety(
                env={},
                usb_state_path=valid_state,
                usb_functions_path=valid_functions,
                command_runner=tracking_runner,
            )
        self.assertFalse(res_race["safe"])
        self.assertFalse(res_race["usb_adb_verified"])
        self.assertIsNone(res_race["verification_method"])
        self.assertEqual(res_race["reason"], prima_con_mode.REASON_UNSAFE_SYMLINK)
        self.assertEqual(res_race["symlink_error"], f"UNSAFE_SYMLINK:{valid_state}")
        self.assertNotIn(["adb", "devices", "-l"], seen_cmds)

    def test_translate_sysfs_error_maps_not_regular_file(self) -> None:
        self.assertEqual(
            wmp._translate_sysfs_error("NOT_REGULAR_FILE:/tmp/fifo"),
            "not_regular_file",
        )

    def test_watchdog_restore_recovers_stuck_con_mode_when_state_file_is_fifo(self) -> None:
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo not available on this platform")
        con_mode_file = self.tmpdir / "con_mode"
        con_mode_file.write_text("4\n", encoding="utf-8")
        state_fifo = self.tmpdir / "con_mode_state.json"
        os.mkfifo(state_fifo)
        lockfile = self.tmpdir / "prima_con_mode.lock"

        def ok_ip_runner(cmd: Sequence[str], timeout_s: float = 5.0) -> prima_con_mode.CommandResult:
            return prima_con_mode.CommandResult(returncode=0)

        ctrl = wmp.ConModeController(
            con_mode_path=str(con_mode_file),
            state_path=str(state_fifo),
            iface="wlan0",
            command_runner=ok_ip_runner,
            sys_net_dir=self.tmpdir / "missing_sys_net",
            sta_settle_timeout_s=0.0,
            sta_settle_poll_s=0.01,
        )

        lock = lab_runtime.LabInstanceLock(lockfile)
        lock_res = lock.try_acquire()
        self.assertTrue(lock_res.acquired)
        try:
            t0 = time.monotonic()
            res = ctrl.watchdog_restore()
            elapsed = time.monotonic() - t0
        finally:
            lock.release()

        self.assertLess(elapsed, 1.0)
        self.assertEqual(res["status"], wmp.STATUS_LIVE)
        self.assertEqual(res["reason"], wmp.REASON_WATCHDOG_RESTORED)
        self.assertTrue(res["restored"])
        self.assertEqual(con_mode_file.read_text(encoding="utf-8").strip(), "0")
        self.assertFalse(state_fifo.exists())


class TestInterfaceValidationAndSysfsPaths(unittest.TestCase):
    VALID_INTERFACES = (
        "wlan0",
        "wlan0.1",
        "p2p-dev-wlan0",
        "mon_0",
        "a" * 15,
    )
    INVALID_INTERFACES: tuple[object, ...] = (
        "",
        " ",
        "   ",
        " wlan0",
        "wlan0 ",
        "bad iface",
        "wlan0\t0",
        ".",
        "..",
        "../evil",
        "/tmp/evil",
        "a/b",
        "a\\b",
        "wlan0\x00x",
        "wlan0\n",
        "wlan0\r",
        "wlan0\x1b",
        "wlan0\x7f",
        "wlan0\x85",
        "-V",
        "-",
        "--help",
        "a" * 16,
        "é" * 8,  # 16 UTF-8 bytes
        None,
        123,
        b"wlan0",
    )

    def test_validate_interface_name_accepts_valid_and_rejects_invalid_inputs(self) -> None:
        for iface in self.VALID_INTERFACES:
            with self.subTest(valid=iface):
                self.assertEqual(prima_con_mode.validate_interface_name(iface), iface)
                self.assertEqual(prima_con_mode.argparse_interface_name(iface), iface)

        for bad in self.INVALID_INTERFACES:
            with self.subTest(invalid=bad):
                with self.assertRaises(ValueError):
                    prima_con_mode.validate_interface_name(bad)

    def test_sysfs_iface_type_path_stays_within_sys_net_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "sys_net"
            root.mkdir()
            for iface in self.VALID_INTERFACES:
                with self.subTest(valid=iface):
                    type_path = prima_con_mode.sysfs_iface_type_path(root, iface)
                    self.assertEqual(type_path, root / iface / "type")
                    self.assertEqual(type_path.relative_to(root).parts, (iface, "type"))

            for bad in self.INVALID_INTERFACES:
                with self.subTest(invalid=bad):
                    with self.assertRaises(ValueError):
                        prima_con_mode.sysfs_iface_type_path(root, bad)  # type: ignore[arg-type]

            with self.assertRaises(ValueError):
                prima_con_mode.sysfs_iface_type_path("", "wlan0")
            with self.assertRaises(ValueError):
                prima_con_mode.sysfs_iface_type_path("/sys/class/net\x00x", "wlan0")

    def test_bring_interface_up_rejects_unsafe_names_and_uses_dev_keyword(self) -> None:
        seen_cmds: list[list[str]] = []

        def recording_runner(cmd: Sequence[str], timeout_s: float = 5.0) -> prima_con_mode.CommandResult:
            seen_cmds.append(list(cmd))
            return prima_con_mode.CommandResult(returncode=0)

        for bad in ("-V", "../evil", "/tmp/evil", "a/b", "a\\b", "wlan0\x00x", "wlan0\n", "a" * 16, "", ".", ".."):
            with self.subTest(invalid=bad):
                ok, err = prima_con_mode.bring_interface_up(bad, command_runner=recording_runner)
                self.assertFalse(ok)
                self.assertEqual(err, f"invalid_interface:{bad!r}")
        self.assertEqual(seen_cmds, [])

        for iface in self.VALID_INTERFACES:
            with self.subTest(valid=iface):
                seen_cmds.clear()
                ok, err = prima_con_mode.bring_interface_up(iface, command_runner=recording_runner)
                self.assertTrue(ok)
                self.assertIsNone(err)
                self.assertEqual(seen_cmds, [["ip", "link", "set", "dev", iface, "up"]])


class TestSharedSettleAndRestoreOrchestration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)
        self.con_mode = self.tmpdir / "con_mode"
        self.con_mode.write_text("4\n", encoding="utf-8")
        self.sys_net = self.tmpdir / "sys_net"
        self.iface_dir = self.sys_net / "wlan0"
        self.iface_dir.mkdir(parents=True)
        self.type_file = self.iface_dir / "type"
        self.type_file.write_text("803\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_wait_for_iface_type_transitions_symlink_and_unobserved_missing(self) -> None:
        # 1. Delayed transition 803 -> missing -> 1 succeeds
        polls = {"n": 0}

        def fake_reader(path: prima_con_mode.PathLike) -> tuple[str | None, str | None]:
            polls["n"] += 1
            if polls["n"] == 1:
                return "803\n", None
            if polls["n"] == 2:
                return None, f"MISSING_FILE:{path}"
            return "1\n", None

        res = prima_con_mode.wait_for_iface_type(
            "wlan0",
            prima_con_mode.ARPHRD_ETHER,
            sys_net_root=self.sys_net,
            timeout_s=0.5,
            poll_s=0.005,
            read_text_fn=fake_reader,
        )
        self.assertTrue(res.settled)
        self.assertEqual(res.observed_type, 1)
        self.assertFalse(res.unobserved_missing)
        self.assertEqual(polls["n"], 3)

        # 2. Symlink fails closed immediately without sleeping
        real_type = self.tmpdir / "real_type"
        real_type.write_text("1\n", encoding="utf-8")
        self.type_file.unlink()
        os.symlink(real_type, self.type_file)
        with mock.patch.object(prima_con_mode.time, "sleep") as sleep_mock:
            sym_res = prima_con_mode.wait_for_iface_type(
                "wlan0",
                prima_con_mode.ARPHRD_ETHER,
                sys_net_root=self.sys_net,
                timeout_s=5.0,
                poll_s=0.05,
            )
        sleep_mock.assert_not_called()
        self.assertFalse(sym_res.settled)
        self.assertEqual(sym_res.error_kind, "unsafe_symlink")
        self.assertFalse(sym_res.timed_out)

        # 3. Unobserved missing allowed only when allow_unobserved_missing=True
        absent_root = self.tmpdir / "absent_sys_net"
        strict = prima_con_mode.wait_for_iface_type(
            "wlan0",
            prima_con_mode.ARPHRD_ETHER,
            sys_net_root=absent_root,
            timeout_s=0.01,
            poll_s=0.005,
            allow_unobserved_missing=False,
        )
        self.assertFalse(strict.settled)
        self.assertTrue(strict.timed_out)

        permissive = prima_con_mode.wait_for_iface_type(
            "wlan0",
            prima_con_mode.ARPHRD_ETHER,
            sys_net_root=absent_root,
            timeout_s=0.01,
            poll_s=0.005,
            allow_unobserved_missing=True,
        )
        self.assertTrue(permissive.settled)
        self.assertTrue(permissive.unobserved_missing)

        # 4. Invalid interface name fails immediately
        invalid = prima_con_mode.wait_for_iface_type(
            "../evil",
            prima_con_mode.ARPHRD_ETHER,
            sys_net_root=self.sys_net,
            timeout_s=5.0,
        )
        self.assertFalse(invalid.settled)
        self.assertEqual(invalid.error_kind, "invalid_interface")

    def test_restore_orchestrator_aborts_immediately_on_write_error_without_settle_or_ip_link(
        self,
    ) -> None:
        # Test real UNSAFE_SYMLINK, ENOENT, and mocked EACCES with type stuck at 803
        # and a 5.0s settle timeout to verify zero settle stall and zero ip link calls.
        ip_cmds: list[list[str]] = []

        def recording_runner(cmd: Sequence[str], timeout_s: float = 5.0) -> prima_con_mode.CommandResult:
            ip_cmds.append(list(cmd))
            return prima_con_mode.CommandResult(returncode=0)

        # Case 1: real symlink on con_mode
        real_target = self.tmpdir / "real_con_mode"
        real_target.write_text("4\n", encoding="utf-8")
        sym_con_mode = self.tmpdir / "sym_con_mode"
        os.symlink(real_target, sym_con_mode)

        with mock.patch.object(prima_con_mode.time, "sleep") as sleep_mock:
            res_sym = prima_con_mode.restore_con_mode_and_interface(
                sym_con_mode,
                "wlan0",
                target_con_mode=prima_con_mode.CON_MODE_STA,
                sys_net_root=self.sys_net,
                settle_timeout_s=5.0,
                settle_poll_s=0.05,
                command_runner=recording_runner,
            )
        sleep_mock.assert_not_called()
        self.assertFalse(res_sym.restored)
        self.assertFalse(res_sym.iface_up)
        self.assertEqual(res_sym.aborted_stage, "write")
        self.assertTrue((res_sym.write_error or "").startswith("UNSAFE_SYMLINK:"))
        self.assertIsNone(res_sym.settle_result)
        self.assertEqual(ip_cmds, [])

        # Case 2: missing con_mode (ENOENT)
        missing_con_mode = self.tmpdir / "missing_con_mode"
        with mock.patch.object(prima_con_mode.time, "sleep") as sleep_mock:
            res_missing = prima_con_mode.restore_con_mode_and_interface(
                missing_con_mode,
                "wlan0",
                target_con_mode=prima_con_mode.CON_MODE_STA,
                sys_net_root=self.sys_net,
                settle_timeout_s=5.0,
                settle_poll_s=0.05,
                command_runner=recording_runner,
            )
        sleep_mock.assert_not_called()
        self.assertFalse(res_missing.restored)
        self.assertFalse(res_missing.iface_up)
        self.assertEqual(res_missing.aborted_stage, "write")
        self.assertTrue((res_missing.write_error or "").startswith("MISSING_FILE:"))
        self.assertEqual(ip_cmds, [])

        # Case 3: EACCES write error
        with mock.patch.object(prima_con_mode.time, "sleep") as sleep_mock:
            res_eacces = prima_con_mode.restore_con_mode_and_interface(
                self.con_mode,
                "wlan0",
                target_con_mode=prima_con_mode.CON_MODE_STA,
                sys_net_root=self.sys_net,
                settle_timeout_s=5.0,
                settle_poll_s=0.05,
                command_runner=recording_runner,
                write_con_mode_fn=lambda p, _m: f"OPEN_ERROR:{errno.EACCES}:{p}",
            )
        sleep_mock.assert_not_called()
        self.assertFalse(res_eacces.restored)
        self.assertFalse(res_eacces.iface_up)
        self.assertEqual(res_eacces.aborted_stage, "write")
        self.assertIn(f"OPEN_ERROR:{errno.EACCES}:", res_eacces.write_error or "")
        self.assertEqual(ip_cmds, [])

    def test_restore_orchestrator_aborts_immediately_on_readback_failure_or_mismatch(self) -> None:
        ip_cmds: list[list[str]] = []

        def recording_runner(cmd: Sequence[str], timeout_s: float = 5.0) -> prima_con_mode.CommandResult:
            ip_cmds.append(list(cmd))
            return prima_con_mode.CommandResult(returncode=0)

        # Case 1: write succeeds (no-op) but readback stays 4
        with mock.patch.object(prima_con_mode.time, "sleep") as sleep_mock:
            res_mismatch = prima_con_mode.restore_con_mode_and_interface(
                self.con_mode,
                "wlan0",
                target_con_mode=prima_con_mode.CON_MODE_STA,
                sys_net_root=self.sys_net,
                settle_timeout_s=5.0,
                settle_poll_s=0.05,
                command_runner=recording_runner,
                write_con_mode_fn=lambda _p, _m: None,
            )
        sleep_mock.assert_not_called()
        self.assertFalse(res_mismatch.restored)
        self.assertFalse(res_mismatch.iface_up)
        self.assertEqual(res_mismatch.aborted_stage, "readback")
        self.assertTrue(res_mismatch.readback_mismatch)
        self.assertEqual(res_mismatch.con_mode_after, 4)
        self.assertIsNone(res_mismatch.settle_result)
        self.assertEqual(ip_cmds, [])

        # Case 2: write succeeds but readback returns UNSAFE_SYMLINK
        with mock.patch.object(prima_con_mode.time, "sleep") as sleep_mock:
            res_read_err = prima_con_mode.restore_con_mode_and_interface(
                self.con_mode,
                "wlan0",
                target_con_mode=prima_con_mode.CON_MODE_STA,
                sys_net_root=self.sys_net,
                settle_timeout_s=5.0,
                settle_poll_s=0.05,
                command_runner=recording_runner,
                write_con_mode_fn=lambda _p, _m: None,
                read_con_mode_fn=lambda p: (None, f"UNSAFE_SYMLINK:{p}"),
            )
        sleep_mock.assert_not_called()
        self.assertFalse(res_read_err.restored)
        self.assertFalse(res_read_err.iface_up)
        self.assertEqual(res_read_err.aborted_stage, "readback")
        self.assertTrue((res_read_err.readback_error or "").startswith("UNSAFE_SYMLINK:"))
        self.assertEqual(ip_cmds, [])

    def test_restore_orchestrator_happy_path_and_monitor_target_refusal(self) -> None:
        self.type_file.write_text("1\n", encoding="utf-8")
        ip_cmds: list[list[str]] = []

        def recording_runner(cmd: Sequence[str], timeout_s: float = 5.0) -> prima_con_mode.CommandResult:
            ip_cmds.append(list(cmd))
            return prima_con_mode.CommandResult(returncode=0)

        res = prima_con_mode.restore_con_mode_and_interface(
            self.con_mode,
            "wlan0",
            target_con_mode=prima_con_mode.CON_MODE_STA,
            sys_net_root=self.sys_net,
            settle_timeout_s=1.0,
            settle_poll_s=0.01,
            command_runner=recording_runner,
        )
        self.assertTrue(res.restored)
        self.assertTrue(res.iface_up)
        self.assertEqual(res.con_mode_after, 0)
        self.assertIsNone(res.aborted_stage)
        self.assertEqual(ip_cmds, [["ip", "link", "set", "dev", "wlan0", "up"]])

        with self.assertRaises(ValueError):
            prima_con_mode.restore_con_mode_and_interface(
                self.con_mode,
                "wlan0",
                target_con_mode=prima_con_mode.CON_MODE_MONITOR,
                command_runner=recording_runner,
            )


if __name__ == "__main__":
    unittest.main()
