"""Unit tests for deck.lab.prima_con_mode wireless ADB detection and serial matching."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Sequence

from deck.lab import kernel_tier1, prima_con_mode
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


class TestValidateRestoreConMode(unittest.TestCase):
    def test_preserves_valid_non_monitor_modes_and_rejects_invalid_values(self) -> None:
        self.assertIs(wmp._validate_restore_con_mode, prima_con_mode.validate_restore_con_mode)
        self.assertEqual(prima_con_mode.MIN_VALID_CON_MODE, 0)
        self.assertEqual(prima_con_mode.MAX_VALID_CON_MODE, 8)

        for valid_mode in (0, 1, 2, 3, 5, 6, 7, 8):
            with self.subTest(valid_mode=valid_mode):
                self.assertEqual(
                    prima_con_mode.validate_restore_con_mode(valid_mode),
                    valid_mode,
                )

        for invalid_mode in (4, True, False, -1, 9, 99, None, "2", 2.0):
            with self.subTest(invalid_mode=invalid_mode):
                self.assertEqual(
                    prima_con_mode.validate_restore_con_mode(invalid_mode),
                    prima_con_mode.CON_MODE_STA,
                )


if __name__ == "__main__":
    unittest.main()
