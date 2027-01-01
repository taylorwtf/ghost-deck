#!/usr/bin/env python3
"""Offline unit tests for deck/lab/modem_ctrl_probe/."""

from __future__ import annotations

import fcntl
import json
import os
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from deck.lab import modem_ctrl_probe as pkg  # noqa: E402
from deck.lab.modem_ctrl_probe import at_probe, inventory, probe, qmi_qmux  # noqa: E402


def _make_qmi_result_tlv(result: int = 0, error: int = 0) -> bytes:
    return struct.pack("<HH", result, error)


def _start_mock_qmux_server(
    sock_path: str,
    fail_after_dms_alloc: bool = False,
    send_unsolicited_indication: bool = False,
):
    """Run a local AF_UNIX server speaking Qualcomm QMUX CTL/DMS/NAS in a background thread."""
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    srv.listen(4)
    srv.settimeout(2.0)

    state = {
        "allocated": [],
        "released": [],
        "requests": [],
    }
    stop_flag = threading.Event()

    def _recv_exact(conn: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                return b""
            buf.extend(chunk)
        return bytes(buf)

    def _serve() -> None:
        next_cid = 10
        try:
            conn, _ = srv.accept()
        except OSError:
            srv.close()
            return
        conn.settimeout(1.5)
        try:
            while not stop_flag.is_set():
                prefix = _recv_exact(conn, 3)
                if len(prefix) < 3:
                    break
                if_type, qmux_len = struct.unpack("<BH", prefix)
                rest = _recv_exact(conn, qmux_len - 2)
                if len(rest) < qmux_len - 2:
                    break
                raw = prefix + rest
                req = qmi_qmux.decode_qmux_frame(raw)
                svc = int(req["service_type"])
                msg_id = int(req["msg_id"])
                txn_id = int(req["txn_id"])
                cid = int(req["client_id"])
                tlvs = req["tlvs"]
                state["requests"].append((svc, cid, msg_id))

                if svc == qmi_qmux.QMI_SVC_CTL and msg_id == qmi_qmux.QMI_CTL_GET_CLIENT_ID:
                    req_svc = tlvs[0x01][0]
                    alloc_cid = next_cid
                    next_cid += 1
                    state["allocated"].append((req_svc, alloc_cid))
                    resp = qmi_qmux.encode_qmux_frame(
                        service_type=qmi_qmux.QMI_SVC_CTL,
                        client_id=0x00,
                        txn_id=txn_id,
                        msg_id=msg_id,
                        tlvs={
                            0x02: _make_qmi_result_tlv(0, 0),
                            0x01: struct.pack("<BB", req_svc, alloc_cid),
                        },
                        qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                        sdu_flags=qmi_qmux.QMI_CTL_FLAG_RESPONSE,
                    )
                    conn.sendall(resp)
                    continue

                if svc == qmi_qmux.QMI_SVC_CTL and msg_id == qmi_qmux.QMI_CTL_RELEASE_CLIENT_ID:
                    rel_svc, rel_cid = struct.unpack_from("<BB", tlvs[0x01], 0)
                    state["released"].append((rel_svc, rel_cid))
                    resp = qmi_qmux.encode_qmux_frame(
                        service_type=qmi_qmux.QMI_SVC_CTL,
                        client_id=0x00,
                        txn_id=txn_id,
                        msg_id=msg_id,
                        tlvs={
                            0x02: _make_qmi_result_tlv(0, 0),
                            0x01: struct.pack("<BB", rel_svc, rel_cid),
                        },
                        qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                        sdu_flags=qmi_qmux.QMI_CTL_FLAG_RESPONSE,
                    )
                    conn.sendall(resp)
                    continue

                if fail_after_dms_alloc and svc == qmi_qmux.QMI_SVC_DMS:
                    # Drop DMS query without replying so client times out and releases CID.
                    continue

                if send_unsolicited_indication and svc == qmi_qmux.QMI_SVC_DMS and msg_id == qmi_qmux.QMI_DMS_GET_DEVICE_REV_ID:
                    ind = qmi_qmux.encode_qmux_frame(
                        service_type=qmi_qmux.QMI_SVC_DMS,
                        client_id=cid,
                        txn_id=0x9999,
                        msg_id=0x0001,
                        tlvs={},
                        qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                        sdu_flags=qmi_qmux.QMI_SVC_FLAG_INDICATION,
                    )
                    conn.sendall(ind)

                if svc == qmi_qmux.QMI_SVC_DMS and msg_id == qmi_qmux.QMI_DMS_GET_DEVICE_REV_ID:
                    resp_tlvs = {
                        0x02: _make_qmi_result_tlv(0, 0),
                        0x01: b"MPSS.TA.2.3.c1-00263-8953_GEN_PACK-1.114372.1.115582.1",
                    }
                elif svc == qmi_qmux.QMI_SVC_DMS and msg_id == qmi_qmux.QMI_DMS_GET_OPERATING_MODE:
                    resp_tlvs = {
                        0x02: _make_qmi_result_tlv(0, 0),
                        0x01: struct.pack("<B", 0),  # online
                    }
                elif svc == qmi_qmux.QMI_SVC_NAS and msg_id == qmi_qmux.QMI_NAS_GET_SERVING_SYSTEM:
                    # reg_state=1 (registered), cs=1, ps=1, sel_net=1, count=1, rat=0x08 (LTE)
                    resp_tlvs = {
                        0x02: _make_qmi_result_tlv(0, 0),
                        0x01: struct.pack("<BBBBBB", 1, 1, 1, 1, 1, 0x08),
                        0x12: struct.pack("<HHB", 310, 410, 0),
                    }
                elif svc == qmi_qmux.QMI_SVC_NAS and msg_id == qmi_qmux.QMI_NAS_GET_SIGNAL_STRENGTH:
                    resp_tlvs = {
                        0x02: _make_qmi_result_tlv(0, 0),
                        0x01: struct.pack("<bB", -75, 0x08),
                        0x14: struct.pack("<bB", -9, 0x08),
                        0x18: struct.pack("<h", -98),
                    }
                else:
                    resp_tlvs = {0x02: _make_qmi_result_tlv(1, 0x0047)}

                resp = qmi_qmux.encode_qmux_frame(
                    service_type=svc,
                    client_id=cid,
                    txn_id=txn_id,
                    msg_id=msg_id,
                    tlvs=resp_tlvs,
                    qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                    sdu_flags=qmi_qmux.QMI_SVC_FLAG_RESPONSE,
                )
                conn.sendall(resp)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass
            try:
                srv.close()
            except OSError:
                pass

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    return thread, stop_flag, state


class TestModemCtrlProbe(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_modem_probe_test_")
        self.dev_dir = os.path.join(self.tmpdir, "dev")
        self.qmux_dir = os.path.join(self.tmpdir, "qmux_radio")
        self.proc_root = os.path.join(self.tmpdir, "proc")
        self.lockfile = os.path.join(self.tmpdir, "modem_ctrl_lab.lock")
        self.report_path = os.path.join(self.tmpdir, "modem_ctrl_lab_report.json")
        os.makedirs(self.dev_dir, exist_ok=True)
        os.makedirs(self.qmux_dir, exist_ok=True)
        os.makedirs(self.proc_root, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _add_fake_proc(self, pid: int, comm: str, cmdline: list, fd_targets: list) -> None:
        pdir = os.path.join(self.proc_root, str(pid))
        fd_dir = os.path.join(pdir, "fd")
        os.makedirs(fd_dir, exist_ok=True)
        with open(os.path.join(pdir, "comm"), "w", encoding="utf-8") as fh:
            fh.write(comm + "\n")
        with open(os.path.join(pdir, "cmdline"), "wb") as fh:
            fh.write(b"\0".join(arg.encode("utf-8") for arg in cmdline) + b"\0")
        for idx, target in enumerate(fd_targets, start=3):
            os.symlink(target, os.path.join(fd_dir, str(idx)))

    def _write_proc_net_unix(self, entries: list) -> str:
        net_dir = os.path.join(self.proc_root, "net")
        os.makedirs(net_dir, exist_ok=True)
        unix_path = os.path.join(net_dir, "unix")
        lines = ["Num       RefCount Protocol Flags    Type St Inode Path\n"]
        for entry in entries:
            inode, sock_path = entry[0], entry[1]
            if sock_path:
                lines.append(
                    f"0000000000000000: 00000002 00000000 00010000 0001 01 {inode:>6} {sock_path}\n"
                )
            else:
                lines.append(
                    f"0000000000000000: 00000002 00000000 00000000 0001 03 {inode:>6}\n"
                )
        with open(unix_path, "w", encoding="utf-8") as fh:
            fh.writelines(lines)
        return unix_path

    def _base_config(self, **overrides) -> probe.ProbeConfig:
        kwargs = dict(
            lockfile=self.lockfile,
            report_path=self.report_path,
            smd_globs=(
                os.path.join(self.dev_dir, "smd*"),
                os.path.join(self.dev_dir, "smdcntl*"),
                os.path.join(self.dev_dir, "at_usb*"),
            ),
            qmux_socket_globs=(os.path.join(self.qmux_dir, "*"),),
            proc_root=self.proc_root,
            at_timeout=0.4,
            qmi_timeout=0.4,
        )
        kwargs.update(overrides)
        return probe.ProbeConfig(**kwargs)

    # 1. Stage 1 opt-in gating & zero writes
    def test_stage1_passive_inventory_and_opt_in_gating_zero_writes(self):
        smd7 = os.path.join(self.dev_dir, "smd7")
        smdcntl0 = os.path.join(self.dev_dir, "smdcntl0")
        at_usb0 = os.path.join(self.dev_dir, "at_usb0")
        for path in (smd7, smdcntl0, at_usb0):
            with open(path, "wb") as fh:
                fh.write(b"")

        # Make smd7 unreadable/unwritable (0o000) to guarantee Stage 1 uses stat/lstat only.
        os.chmod(smd7, 0o000)
        self._add_fake_proc(1001, "rild", ["/vendor/bin/hw/rild"], [smdcntl0])

        try:
            cfg = self._base_config()
            real_open = os.open
            report_dir = os.path.dirname(os.path.abspath(self.report_path))

            def _stage1_guard_open(path, flags, *args, **kwargs):
                abs_p = os.path.abspath(os.fspath(path))
                is_report_tmp = (
                    os.path.dirname(abs_p) == report_dir
                    and os.path.basename(abs_p).startswith(".tmp_lab_")
                    and abs_p.endswith(".tmp")
                    and bool(flags & os.O_CREAT)
                    and bool(flags & os.O_EXCL)
                )
                if not is_report_tmp:
                    raise AssertionError(
                        f"Stage 1 must never call os.open on non-report path: {path!r}"
                    )
                return real_open(path, flags, *args, **kwargs)

            for env in ({}, {pkg.ENV_OPT_IN: "0"}, {pkg.ENV_OPT_IN: "true"}):
                with mock.patch("os.open", side_effect=_stage1_guard_open):
                    runner = probe.ModemCtrlProbe(cfg, env=env)
                    code, report = runner.run()

                self.assertEqual(code, 0)
                self.assertEqual(report["status"], pkg.STANDBY_OPT_IN_REQUIRED)
                self.assertEqual(report["stage1_status"], "COMPLETED")
                self.assertEqual(report["stage2_status"], pkg.STANDBY_OPT_IN_REQUIRED)
                self.assertEqual(report["stage1_writes"], 0)
                self.assertEqual(report["synthetic_values"], 0)
                self.assertEqual(report["stage2_results"], [])
                self.assertEqual(report["verified_channels"], [])
                self.assertTrue(report["unverified_hardware_assumptions"])
                self.assertEqual(
                    report["graduation_criteria"]["min_periodic_polling_minutes"], 30
                )
                self.assertEqual(
                    report["graduation_criteria"]["max_rild_qmuxd_restarts"], 0
                )
                self.assertTrue(
                    report["graduation_criteria"]["require_cold_reboot_soak_test"]
                )

                # Confirm deduplication and classification (smdcntl0 must not be duplicated).
                inv_by_path = {entry["path"]: entry for entry in report["inventory"]}
                self.assertEqual(len(report["inventory"]), 3)
                self.assertEqual(inv_by_path[smd7]["kind"], "smd_at")
                self.assertEqual(inv_by_path[smdcntl0]["kind"], "qmi_smdcntl")
                self.assertEqual(inv_by_path[at_usb0]["kind"], "at_usb")
                self.assertTrue(inv_by_path[smdcntl0]["busy"])
                self.assertEqual(inv_by_path[smdcntl0]["holders"][0]["comm"], "rild")
                self.assertTrue(inv_by_path[smdcntl0]["holders"][0]["protected"])
                self.assertFalse(inv_by_path[smd7]["busy"])

                # Confirm atomic JSON report was written to disk.
                self.assertTrue(os.path.isfile(self.report_path))
                with open(self.report_path, "r", encoding="utf-8") as fh:
                    persisted = json.load(fh)
                self.assertEqual(persisted["status"], pkg.STANDBY_OPT_IN_REQUIRED)
        finally:
            os.chmod(smd7, 0o600)

    # 2. Lockfile contention & symlink refusal
    def test_lockfile_contention_and_symlink_refusal(self):
        seeded_report = {
            "status": "PASS",
            "stage1_status": "COMPLETED",
            "stage2_status": "VERIFIED",
            "verified_channels": ["/dev/smd7"],
            "stage2_results": [{"path": "/dev/smd7", "status": "VERIFIED"}],
        }
        with open(self.report_path, "w", encoding="utf-8") as fh:
            json.dump(seeded_report, fh, indent=2, sort_keys=True)
        with open(self.report_path, "r", encoding="utf-8") as fh:
            seeded_text = fh.read()

        with open(self.lockfile, "wb") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                cfg = self._base_config()
                runner = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
                code, report = runner.run()
            finally:
                fcntl.flock(held.fileno(), fcntl.LOCK_UN)

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], pkg.STANDBY_LOCK_CONTENDED)
        self.assertEqual(report["stage2_status"], pkg.STANDBY_LOCK_CONTENDED)
        self.assertEqual(report["synthetic_values"], 0)

        # Contended Stage 2 run must leave pre-existing report file untouched.
        with open(self.report_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), seeded_text)

        # Symlink lockfile must be refused via O_NOFOLLOW / islink.
        real_target = os.path.join(self.tmpdir, "real_lock")
        with open(real_target, "wb") as fh:
            fh.write(b"")
        sym_lock = os.path.join(self.tmpdir, "sym_lock")
        os.symlink(real_target, sym_lock)
        self.assertIsNone(probe.acquire_exclusive_lock(sym_lock))

    def test_stage1_preserves_existing_report_without_os_open(self):
        seeded_report = {
            "status": "PASS",
            "stage1_status": "COMPLETED",
            "stage2_status": "VERIFIED",
            "verified_channels": ["/dev/smd7"],
            "stage2_results": [{"path": "/dev/smd7", "status": "VERIFIED"}],
        }
        with open(self.report_path, "w", encoding="utf-8") as fh:
            json.dump(seeded_report, fh, indent=2, sort_keys=True)
        with open(self.report_path, "r", encoding="utf-8") as fh:
            seeded_text = fh.read()

        cfg = self._base_config()
        with mock.patch("os.open", side_effect=AssertionError("Stage 1 must not call os.open when report exists")):
            runner = probe.ModemCtrlProbe(cfg, env={})
            code, report = runner.run()

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], pkg.STANDBY_OPT_IN_REQUIRED)
        self.assertEqual(report["stage2_status"], pkg.STANDBY_OPT_IN_REQUIRED)
        with open(self.report_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), seeded_text)

    def test_stage1_skips_report_write_when_lockfile_is_held(self):
        self.assertFalse(os.path.lexists(self.report_path))
        with open(self.lockfile, "wb") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                cfg = self._base_config()
                runner = probe.ModemCtrlProbe(cfg, env={})
                code, report = runner.run()
            finally:
                fcntl.flock(held.fileno(), fcntl.LOCK_UN)

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], pkg.STANDBY_OPT_IN_REQUIRED)
        self.assertEqual(report["stage2_status"], pkg.STANDBY_OPT_IN_REQUIRED)
        self.assertFalse(os.path.lexists(self.report_path))

    # 3. /proc holder guard skips busy nodes in Stage 2
    def test_proc_holder_guard_skips_rild_qmuxd_and_lte_watch_nodes(self):
        smd0 = os.path.join(self.dev_dir, "smd0")
        smdcntl0 = os.path.join(self.dev_dir, "smdcntl0")
        at_usb0 = os.path.join(self.dev_dir, "at_usb0")
        for p in (smd0, smdcntl0, at_usb0):
            with open(p, "wb") as fh:
                fh.write(b"")

        self._add_fake_proc(2001, "rild", ["/vendor/bin/hw/rild"], [smd0])
        self._add_fake_proc(2002, "qmuxd", ["/vendor/bin/qmuxd"], [smdcntl0])
        self._add_fake_proc(
            2003,
            "python3",
            ["/usr/bin/python3", "/root/deck/lte/lte_watch.py"],
            [at_usb0],
        )

        cfg = self._base_config()
        runner = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
        code, report = runner.run()

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], pkg.STANDBY_NODE_BUSY)
        self.assertEqual(report["stage2_status"], pkg.STANDBY_NODE_BUSY)
        self.assertEqual(report["verified_channels"], [])
        self.assertEqual(report["synthetic_values"], 0)
        self.assertEqual(len(report["stage2_results"]), 3)
        for res in report["stage2_results"]:
            self.assertEqual(res["status"], pkg.STANDBY_NODE_BUSY)
            self.assertTrue(res["holders"])
            self.assertTrue(res["holders"][0]["protected"])

    # 4. Strict read-only AT allowlist enforcement
    def test_at_allowlist_enforcement_rejects_mutating_commands(self):
        validated = at_probe.validate_at_commands(
            ["at", " ATI ", "AT+CGMR", "AT+CSQ", "AT+CFUN?"]
        )
        self.assertEqual(validated, ["AT", "ATI", "AT+CGMR", "AT+CSQ", "AT+CFUN?"])

        forbidden = [
            "AT+CFUN=0",
            "AT+CFUN=1,1",
            "AT+COPS=2",
            "AT$QCNV=1,2",
            "ATZ",
            "AT&F",
            "AT;AT+CFUN=0",
            "AT\r\nAT+CFUN=0",
            "AT+GMR",
            "",
        ]
        for bad in forbidden:
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                at_probe.validate_at_command(bad)

        # Runner must also reject forbidden AT commands up front with ValueError.
        cfg = self._base_config(at_commands=("AT", "AT+CFUN=0"))
        runner = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
        with self.assertRaises(ValueError):
            runner.run()

    # 5. AT serial probing over PTY: live response, CSQ=99 zero-mock, and timeout
    def test_at_serial_probe_pty_verified_response_and_timeout(self):
        master_fd, slave_fd = os.openpty()
        slave_path = os.ttyname(slave_fd)
        stop_srv = threading.Event()

        def _fake_modem() -> None:
            buf = b""
            while not stop_srv.is_set():
                try:
                    data = os.read(master_fd, 256)
                except OSError:
                    break
                if not data:
                    break
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    cmd = line.strip().decode("ascii", "replace").upper()
                    if cmd == "AT":
                        os.write(master_fd, b"\r\nOK\r\n")
                    elif cmd == "ATI":
                        os.write(master_fd, b"\r\nManufacturer: QUALCOMM MSM8953\r\nOK\r\n")
                    elif cmd == "AT+CGMR":
                        os.write(master_fd, b"\r\nMPSS.TA.2.3.c1-00263-8953_GEN_PACK\r\nOK\r\n")
                    elif cmd == "AT+CSQ":
                        os.write(master_fd, b"\r\n+CSQ: 20,0\r\nOK\r\n")
                    elif cmd == "AT+CFUN?":
                        os.write(master_fd, b"\r\n+CFUN: 1\r\nOK\r\n")

        t = threading.Thread(target=_fake_modem, daemon=True)
        t.start()
        try:
            res = at_probe.probe_at_serial_node(slave_path, timeout=1.0)
        finally:
            stop_srv.set()
            os.close(master_fd)
            os.close(slave_fd)
            t.join(timeout=1.0)

        self.assertEqual(res["status"], "VERIFIED")
        tel = res["parsed_telemetry"]
        self.assertTrue(tel["verified"])
        self.assertTrue(tel["at_ok"])
        self.assertTrue(tel["msm8953_present"])
        self.assertTrue(tel["mpss_present"])
        self.assertEqual(tel["csq_rssi_raw"], 20)
        self.assertEqual(tel["csq_rssi_dbm"], -73)
        self.assertEqual(tel["cfun_mode"], 1)

        # CSQ=99 must map to None (ZERO-MOCK: never fabricate RSSI).
        parsed_unknown = at_probe.parse_at_responses({"AT": "OK", "AT+CSQ": "+CSQ: 99,99\r\nOK"})
        self.assertEqual(parsed_unknown["csq_rssi_raw"], 99)
        self.assertIsNone(parsed_unknown["csq_rssi_dbm"])

        # Silent peer must time out cleanly within bound and return STANDBY_UNSUPPORTED.
        m2, s2 = os.openpty()
        s2_path = os.ttyname(s2)
        try:
            start = time.monotonic()
            timeout_res = at_probe.probe_at_serial_node(
                s2_path, commands=("AT",), timeout=0.2
            )
            elapsed = time.monotonic() - start
        finally:
            os.close(m2)
            os.close(s2)

        self.assertEqual(timeout_res["status"], pkg.STANDBY_UNSUPPORTED)
        self.assertEqual(timeout_res["timed_out_commands"], ["AT"])
        self.assertFalse(timeout_res["parsed_telemetry"]["verified"])
        self.assertLess(elapsed, 1.5)

    def test_at_response_parser_filters_cme_and_cms_errors(self):
        # Reproduction case: AT=OK, ATI/AT+CGMR return +CME ERROR:, CSQ=99, CFUN=ERROR
        parsed_cme = at_probe.parse_at_responses(
            {
                "AT": "OK",
                "ATI": "ATI\r\n+CME ERROR: 4",
                "AT+CGMR": "AT+CGMR\r\n+CME ERROR: 10",
                "AT+CSQ": "+CSQ: 99,99\r\nOK",
                "AT+CFUN?": "ERROR",
            }
        )
        self.assertFalse(parsed_cme["verified"])
        self.assertTrue(parsed_cme["at_ok"])
        self.assertEqual(parsed_cme["firmware_lines"], [])
        self.assertFalse(parsed_cme["msm8953_present"])
        self.assertFalse(parsed_cme["mpss_present"])
        self.assertIsNone(parsed_cme["csq_rssi_dbm"])
        self.assertIsNone(parsed_cme["cfun_mode"])

        # +CMS ERROR:, bare +CME/+CMS ERROR, mixed-case prefixes, and keywords inside error lines
        parsed_variants = at_probe.parse_at_responses(
            {
                "AT": "OK",
                "ATI": (
                    "+cms error: 500\r\n"
                    "+CME ERROR\r\n"
                    "+cme error: MSM8953 operation not supported\r\n"
                ),
                "AT+CGMR": (
                    "+Cms Error: 302\r\n"
                    "+cms error\r\n"
                    "+CMS ERROR: MPSS unknown failure\r\n"
                ),
            }
        )
        self.assertFalse(parsed_variants["verified"])
        self.assertEqual(parsed_variants["firmware_lines"], [])
        self.assertFalse(parsed_variants["msm8953_present"])
        self.assertFalse(parsed_variants["mpss_present"])

        # Trailing error line after valid firmware text keeps valid line and drops error line
        parsed_trailing = at_probe.parse_at_responses(
            {
                "AT": "OK",
                "ATI": "Manufacturer: QUALCOMM MSM8953\r\n+CME ERROR: 4\r\n",
                "AT+CGMR": "MPSS.TA.2.3\r\n+CMS ERROR: 500\r\n",
            }
        )
        self.assertTrue(parsed_trailing["verified"])
        self.assertTrue(parsed_trailing["msm8953_present"])
        self.assertTrue(parsed_trailing["mpss_present"])
        self.assertEqual(
            parsed_trailing["firmware_lines"],
            ["Manufacturer: QUALCOMM MSM8953", "MPSS.TA.2.3"],
        )

        # ATI/AT+CGMR error with valid AT+CSQ or AT+CFUN? telemetry still verifies
        parsed_csq_valid = at_probe.parse_at_responses(
            {
                "AT": "OK",
                "ATI": "+CME ERROR: 4",
                "AT+CGMR": "+CMS ERROR: 500",
                "AT+CSQ": "+CSQ: 20,0\r\nOK",
            }
        )
        self.assertTrue(parsed_csq_valid["verified"])
        self.assertEqual(parsed_csq_valid["firmware_lines"], [])
        self.assertEqual(parsed_csq_valid["csq_rssi_dbm"], -73)

        parsed_cfun_valid = at_probe.parse_at_responses(
            {
                "AT": "OK",
                "ATI": "+CME ERROR: 4",
                "AT+CFUN?": "+CFUN: 1\r\nOK",
            }
        )
        self.assertTrue(parsed_cfun_valid["verified"])
        self.assertEqual(parsed_cfun_valid["firmware_lines"], [])
        self.assertEqual(parsed_cfun_valid["cfun_mode"], 1)

        # Terminal detector also recognizes mixed-case and bare +CME/+CMS ERROR
        self.assertTrue(at_probe._is_terminal_at_response(b"\r\n+cme error: 4\r\n"))
        self.assertTrue(at_probe._is_terminal_at_response(b"\r\n+Cms Error: 302\r\n"))
        self.assertTrue(at_probe._is_terminal_at_response(b"\r\n+CME ERROR\r\n"))
        self.assertTrue(at_probe._is_terminal_at_response(b"\r\n+CMS ERROR\r\n"))

        # End-to-end PTY probe: only AT returns OK; ATI/AT+CGMR return +CME/+CMS ERROR
        master_fd, slave_fd = os.openpty()
        slave_path = os.ttyname(slave_fd)
        stop_srv = threading.Event()

        def _error_modem() -> None:
            buf = b""
            while not stop_srv.is_set():
                try:
                    data = os.read(master_fd, 256)
                except OSError:
                    break
                if not data:
                    break
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    cmd = line.strip().decode("ascii", "replace").upper()
                    if cmd == "AT":
                        os.write(master_fd, b"\r\nOK\r\n")
                    elif cmd == "ATI":
                        os.write(master_fd, b"\r\n+CME ERROR: 4\r\n")
                    elif cmd == "AT+CGMR":
                        os.write(master_fd, b"\r\n+CMS ERROR: 500\r\n")
                    elif cmd == "AT+CSQ":
                        os.write(master_fd, b"\r\n+CSQ: 99,99\r\nOK\r\n")
                    elif cmd == "AT+CFUN?":
                        os.write(master_fd, b"\r\nERROR\r\n")

        t = threading.Thread(target=_error_modem, daemon=True)
        t.start()
        try:
            res = at_probe.probe_at_serial_node(slave_path, timeout=1.0)
        finally:
            stop_srv.set()
            os.close(master_fd)
            os.close(slave_fd)
            t.join(timeout=1.0)

        self.assertEqual(res["status"], pkg.STANDBY_UNSUPPORTED)
        self.assertFalse(res["parsed_telemetry"]["verified"])
        self.assertEqual(res["parsed_telemetry"]["firmware_lines"], [])
        self.assertIn("+CME ERROR: 4", res["raw_excerpts"]["ATI"])
        self.assertIn("+CMS ERROR: 500", res["raw_excerpts"]["AT+CGMR"])

    # 6. QMUX frame encode/decode unit tests
    def test_qmux_frame_encode_decode_ctl_dms_nas_and_errors(self):
        # CTL allocate request
        ctl_frame = qmi_qmux.encode_qmux_frame(
            service_type=qmi_qmux.QMI_SVC_CTL,
            client_id=0x00,
            txn_id=7,
            msg_id=qmi_qmux.QMI_CTL_GET_CLIENT_ID,
            tlvs={0x01: struct.pack("<B", qmi_qmux.QMI_SVC_DMS)},
        )
        decoded_ctl = qmi_qmux.decode_qmux_frame(ctl_frame)
        self.assertEqual(decoded_ctl["if_type"], qmi_qmux.QMUX_IF_TYPE)
        self.assertEqual(decoded_ctl["service_type"], qmi_qmux.QMI_SVC_CTL)
        self.assertEqual(decoded_ctl["txn_id"], 7)
        self.assertEqual(decoded_ctl["msg_id"], qmi_qmux.QMI_CTL_GET_CLIENT_ID)
        self.assertEqual(decoded_ctl["tlvs"][0x01], b"\x02")

        # DMS rev response
        dms_frame = qmi_qmux.encode_qmux_frame(
            service_type=qmi_qmux.QMI_SVC_DMS,
            client_id=12,
            txn_id=0x0102,
            msg_id=qmi_qmux.QMI_DMS_GET_DEVICE_REV_ID,
            tlvs={
                0x02: _make_qmi_result_tlv(0, 0),
                0x01: b"MSM8953 MPSS.TA.2.3",
            },
            qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
            sdu_flags=qmi_qmux.QMI_SVC_FLAG_RESPONSE,
        )
        parsed_rev = qmi_qmux.parse_dms_device_rev(qmi_qmux.decode_qmux_frame(dms_frame))
        self.assertTrue(parsed_rev["ok"])
        self.assertTrue(parsed_rev["msm8953_present"])
        self.assertTrue(parsed_rev["mpss_present"])

        # NAS signal strength response
        nas_frame = qmi_qmux.encode_qmux_frame(
            service_type=qmi_qmux.QMI_SVC_NAS,
            client_id=13,
            txn_id=0x0005,
            msg_id=qmi_qmux.QMI_NAS_GET_SIGNAL_STRENGTH,
            tlvs={
                0x02: _make_qmi_result_tlv(0, 0),
                0x01: struct.pack("<bB", -82, 0x08),
                0x14: struct.pack("<bB", -11, 0x08),
                0x18: struct.pack("<h", -104),
            },
            qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
            sdu_flags=qmi_qmux.QMI_SVC_FLAG_RESPONSE,
        )
        parsed_sig = qmi_qmux.parse_nas_signal_strength(qmi_qmux.decode_qmux_frame(nas_frame))
        self.assertTrue(parsed_sig["ok"])
        self.assertEqual(parsed_sig["rssi_dbm"], -82)
        self.assertEqual(parsed_sig["radio_interface"], "LTE")
        self.assertEqual(parsed_sig["rsrq_db"], -11)
        self.assertEqual(parsed_sig["rsrp_dbm"], -104)

        # Truncated / bad if_type frames must raise ValueError.
        with self.assertRaises(ValueError):
            qmi_qmux.decode_qmux_frame(b"\x01\x05\x00")
        with self.assertRaises(ValueError):
            qmi_qmux.decode_qmux_frame(b"\x02" + ctl_frame[1:])
        with self.assertRaises(ValueError):
            qmi_qmux.decode_qmux_frame(ctl_frame[:-1])

    # 7. End-to-end QMI probe over AF_UNIX socket + CID release guarantee
    def test_qmi_unix_socket_end_to_end_and_cid_release_on_success_and_timeout(self):
        sock_path = os.path.join(self.qmux_dir, "qmux_client_socket")
        srv_thread, stop_flag, state = _start_mock_qmux_server(
            sock_path, send_unsolicited_indication=True
        )
        self._write_proc_net_unix([(19775, sock_path)])
        self._add_fake_proc(2050, "qmuxd", ["/vendor/bin/qmuxd"], ["socket:[19775]"])
        try:
            cfg = self._base_config()
            runner = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
            code, report = runner.run()
        finally:
            stop_flag.set()
            srv_thread.join(timeout=2.0)

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["stage2_status"], "VERIFIED")
        self.assertEqual(report["verified_channels"], [sock_path])
        self.assertEqual(report["synthetic_values"], 0)

        res = report["stage2_results"][0]
        self.assertEqual(res["protocol"], "QMI_QMUX")
        tel = res["parsed_telemetry"]
        self.assertTrue(tel["dms_device_rev"]["ok"])
        self.assertTrue(tel["dms_device_rev"]["mpss_present"])
        self.assertEqual(tel["dms_operating_mode"]["operating_mode"], "online")
        self.assertEqual(tel["nas_serving_system"]["registration_state"], "registered")
        self.assertEqual(tel["nas_serving_system"]["radio_interfaces"], ["LTE"])
        self.assertEqual(tel["nas_serving_system"]["mcc"], 310)
        self.assertEqual(tel["nas_signal_strength"]["rssi_dbm"], -75)
        self.assertEqual(tel["nas_signal_strength"]["rsrp_dbm"], -98)
        self.assertEqual(tel["nas_signal_strength"]["rsrq_db"], -9)

        # Every allocated client ID must have been released on exit.
        self.assertEqual(len(state["allocated"]), 2)
        self.assertEqual(set(state["allocated"]), set(state["released"]))
        self.assertEqual(len(res["client_ids_released"]), 2)

        # Now verify CID release even when a DMS query times out.
        sock_path2 = os.path.join(self.qmux_dir, "qmux_timeout_socket")
        t2, stop2, state2 = _start_mock_qmux_server(
            sock_path2, fail_after_dms_alloc=True
        )
        try:
            res2 = qmi_qmux.probe_qmi_endpoint(
                sock_path2, is_unix_socket=True, timeout=0.15
            )
        finally:
            stop2.set()
            t2.join(timeout=2.0)

        self.assertTrue(state2["allocated"])
        self.assertEqual(set(state2["allocated"]), set(state2["released"]))
        self.assertTrue(res2["client_ids_released"])

    # 8. STANDBY degradation: absent & permission denied
    def test_standby_node_absent_and_permission_denied(self):
        # Empty dev & qmux dirs -> STANDBY_NODE_ABSENT
        cfg = self._base_config()
        runner = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
        code, report = runner.run()
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], pkg.STANDBY_NODE_ABSENT)
        self.assertEqual(report["stage2_status"], pkg.STANDBY_NODE_ABSENT)
        self.assertEqual(report["synthetic_values"], 0)

        # Non-existent serial path -> STANDBY_NODE_ABSENT
        missing_res = at_probe.probe_at_serial_node(
            os.path.join(self.dev_dir, "does_not_exist")
        )
        self.assertEqual(missing_res["status"], pkg.STANDBY_NODE_ABSENT)
        self.assertFalse(missing_res["parsed_telemetry"]["verified"])

        # Permission denied on uncontested node -> STANDBY_PERMISSION_DENIED
        denied_node = os.path.join(self.dev_dir, "smd9")
        with open(denied_node, "wb") as fh:
            fh.write(b"")
        with mock.patch(
            "os.open", side_effect=PermissionError(13, "Permission denied")
        ):
            denied_res = at_probe.probe_at_serial_node(denied_node)
        self.assertEqual(denied_res["status"], pkg.STANDBY_PERMISSION_DENIED)
        self.assertFalse(denied_res["parsed_telemetry"]["verified"])

        # Permission denied on QMI socket -> STANDBY_PERMISSION_DENIED
        with mock.patch.object(
            socket.socket, "connect", side_effect=PermissionError(13, "Permission denied")
        ):
            qmi_denied = qmi_qmux.probe_qmi_endpoint(
                os.path.join(self.qmux_dir, "denied_sock"), is_unix_socket=True
            )
        self.assertEqual(qmi_denied["status"], pkg.STANDBY_PERMISSION_DENIED)
        self.assertFalse(qmi_denied["parsed_telemetry"]["verified"])

    # 9. qmuxd-held qmux_socket (via /proc/net/unix + socket:[<inode>]) is connectable while rild-held smdcntl0 stays STANDBY_NODE_BUSY
    def test_qmuxd_held_qmux_socket_connectable_while_rild_smdcntl_is_busy(self):
        sock_path = os.path.join(self.qmux_dir, "qmux_client_socket")
        smdcntl0 = os.path.join(self.dev_dir, "smdcntl0")
        with open(smdcntl0, "wb") as fh:
            fh.write(b"")

        srv_thread, stop_flag, state = _start_mock_qmux_server(sock_path)
        self._write_proc_net_unix([(21001, sock_path)])
        self._add_fake_proc(2101, "qmuxd", ["/vendor/bin/qmuxd"], ["socket:[21001]"])
        self._add_fake_proc(2102, "rild", ["/vendor/bin/hw/rild"], [smdcntl0])

        try:
            cfg = self._base_config()
            with mock.patch.object(
                probe,
                "probe_qmi_endpoint",
                wraps=probe.probe_qmi_endpoint,
            ) as spy_probe_qmi:
                runner = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
                code, report = runner.run()
        finally:
            stop_flag.set()
            srv_thread.join(timeout=2.0)

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["stage2_status"], "VERIFIED")
        self.assertEqual(report["verified_channels"], [sock_path])
        self.assertEqual(report["synthetic_values"], 0)

        inv_by_path = {entry["path"]: entry for entry in report["inventory"]}
        self.assertTrue(inv_by_path[sock_path]["shared_socket"])
        self.assertTrue(inv_by_path[sock_path]["listener_present"])
        self.assertFalse(inv_by_path[sock_path]["busy"])
        self.assertEqual(inv_by_path[sock_path]["holder_resolution_status"], "verified_qmuxd")
        self.assertIsNone(inv_by_path[sock_path]["holder_resolution_error"])
        self.assertEqual(inv_by_path[sock_path]["socket_inodes"], [21001])
        self.assertEqual(inv_by_path[sock_path]["unresolved_socket_inodes"], [])
        self.assertEqual(inv_by_path[sock_path]["holders"][0]["comm"], "qmuxd")

        self.assertFalse(inv_by_path[smdcntl0]["shared_socket"])
        self.assertTrue(inv_by_path[smdcntl0]["busy"])
        self.assertEqual(inv_by_path[smdcntl0]["holders"][0]["comm"], "rild")

        spy_probe_qmi.assert_called_once()
        call_kwargs = spy_probe_qmi.call_args.kwargs
        self.assertEqual(call_kwargs["path"], sock_path)
        self.assertTrue(call_kwargs["is_unix_socket"])

        res_by_path = {res["path"]: res for res in report["stage2_results"]}
        self.assertEqual(res_by_path[sock_path]["status"], "VERIFIED")
        self.assertEqual(res_by_path[sock_path]["protocol"], "QMI_QMUX")
        self.assertEqual(res_by_path[smdcntl0]["status"], pkg.STANDBY_NODE_BUSY)
        self.assertEqual(set(state["allocated"]), set(state["released"]))
        self.assertEqual(len(state["allocated"]), 2)

    # 10. Non-qmuxd / mixed socket holders are busy; stale socket with readable /proc/net/unix -> STANDBY_NO_LISTENER
    def test_qmux_socket_non_qmuxd_holder_busy_and_stale_socket_no_listener(self):
        # A. Non-qmuxd holder on a qmux_socket via /proc/net/unix + socket:[<inode>] must be busy.
        busy_sock = os.path.join(self.qmux_dir, "qmux_busy_socket")
        s_busy = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s_busy.bind(busy_sock)
        s_busy.close()
        self._write_proc_net_unix([(22001, busy_sock)])
        self._add_fake_proc(2201, "rild", ["/vendor/bin/hw/rild"], ["socket:[22001]"])

        cfg = self._base_config()
        with mock.patch.object(
            probe, "probe_qmi_endpoint", side_effect=AssertionError("Busy socket must not be probed")
        ):
            runner = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
            code, report = runner.run()

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], pkg.STANDBY_NODE_BUSY)
        self.assertEqual(report["stage2_status"], pkg.STANDBY_NODE_BUSY)
        self.assertTrue(report["inventory"][0]["shared_socket"])
        self.assertTrue(report["inventory"][0]["listener_present"])
        self.assertTrue(report["inventory"][0]["busy"])
        self.assertEqual(
            report["inventory"][0]["holder_resolution_status"], "verified_non_qmuxd"
        )
        self.assertEqual(report["stage2_results"][0]["status"], pkg.STANDBY_NODE_BUSY)

        # B. Mixed qmuxd + rild holders on the same socket must also be treated as busy.
        self._write_proc_net_unix([(22001, busy_sock), (22002, busy_sock)])
        self._add_fake_proc(2202, "qmuxd", ["/vendor/bin/qmuxd"], ["socket:[22002]"])
        with mock.patch.object(
            probe, "probe_qmi_endpoint", side_effect=AssertionError("Mixed-holder socket must not be probed")
        ):
            runner_mixed = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
            code_mixed, report_mixed = runner_mixed.run()

        self.assertEqual(code_mixed, 0)
        self.assertEqual(report_mixed["status"], pkg.STANDBY_NODE_BUSY)
        self.assertTrue(report_mixed["inventory"][0]["listener_present"])
        self.assertTrue(report_mixed["inventory"][0]["busy"])
        self.assertEqual(
            report_mixed["inventory"][0]["holder_resolution_status"], "verified_non_qmuxd"
        )
        self.assertEqual(
            {h["comm"] for h in report_mixed["inventory"][0]["holders"]},
            {"rild", "qmuxd"},
        )
        self.assertEqual(report_mixed["stage2_results"][0]["status"], pkg.STANDBY_NODE_BUSY)

        # Clean up busy_sock and proc entries before testing stale socket with no listener.
        os.unlink(busy_sock)
        shutil.rmtree(os.path.join(self.proc_root, "2201"))
        shutil.rmtree(os.path.join(self.proc_root, "2202"))

        # C. Stale socket with readable /proc/net/unix and zero matching entries -> STANDBY_NO_LISTENER.
        stale_sock = os.path.join(self.qmux_dir, "qmux_stale_socket")
        s_stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s_stale.bind(stale_sock)
        s_stale.close()
        self._write_proc_net_unix(
            [(22999, "@abstract_qmux_ignore"), (22998, "/run/unrelated.sock"), (22997, "")]
        )

        runner2 = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
        code2, report2 = runner2.run()

        self.assertEqual(code2, 0)
        self.assertEqual(report2["status"], pkg.STANDBY_NO_LISTENER)
        self.assertEqual(report2["stage2_status"], pkg.STANDBY_NO_LISTENER)
        self.assertEqual(report2["synthetic_values"], 0)
        self.assertTrue(report2["inventory"][0]["shared_socket"])
        self.assertFalse(report2["inventory"][0]["listener_present"])
        self.assertFalse(report2["inventory"][0]["busy"])
        self.assertEqual(report2["inventory"][0]["holder_resolution_status"], "no_listener")
        self.assertEqual(report2["inventory"][0]["socket_inodes"], [])
        self.assertEqual(report2["stage2_results"][0]["status"], pkg.STANDBY_NO_LISTENER)
        self.assertFalse(report2["stage2_results"][0]["parsed_telemetry"]["verified"])

    # 11. Non-AT /dev/smd* nodes classify as smd_other, skip in Stage 2 with zero opens, and honor allowlist overrides
    def test_non_at_smd_nodes_classified_as_smd_other_and_never_opened_in_stage2(self):
        self.assertEqual(inventory.classify_node_kind("/dev/smd0"), "smd_at")
        self.assertEqual(inventory.classify_node_kind("/dev/smd7"), "smd_at")
        for non_at in ("/dev/smd2", "/dev/smd3", "/dev/smdpkt0", "/dev/smd_cxm_qmi"):
            self.assertEqual(inventory.classify_node_kind(non_at), "smd_other")
        self.assertEqual(inventory.classify_node_kind("/dev/smdcntl0"), "qmi_smdcntl")
        self.assertEqual(inventory.classify_node_kind("/dev/at_usb0"), "at_usb")

        # Explicit allowlist override allows operator-selected port and excludes others.
        self.assertEqual(
            inventory.classify_node_kind("/dev/smd11", smd_at_ports=("smd11",)),
            "smd_at",
        )
        self.assertEqual(
            inventory.classify_node_kind("/dev/smd0", smd_at_ports=("smd11",)),
            "smd_other",
        )

        # CLI parser supports repeatable --smd-at-port override.
        parsed_args = probe.build_arg_parser().parse_args(
            ["--smd-at-port", "smd11", "--smd-at-port", "smd7"]
        )
        self.assertEqual(parsed_args.smd_at_ports, ["smd11", "smd7"])

        non_at_paths = []
        for name in ("smd2", "smd3", "smdpkt0", "smd_cxm_qmi"):
            p = os.path.join(self.dev_dir, name)
            with open(p, "wb") as fh:
                fh.write(b"")
            non_at_paths.append(p)

        opened_paths = []
        real_open = os.open

        def _tracking_open(path, flags, *args, **kwargs):
            opened_paths.append(os.fspath(path))
            return real_open(path, flags, *args, **kwargs)

        cfg = self._base_config()
        with mock.patch("os.open", side_effect=_tracking_open):
            runner = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
            code, report = runner.run()

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], pkg.STANDBY_UNSUPPORTED)
        self.assertEqual(report["stage2_status"], pkg.STANDBY_UNSUPPORTED)
        self.assertEqual(len(report["inventory"]), 4)
        for entry in report["inventory"]:
            self.assertEqual(entry["kind"], "smd_other")
        self.assertEqual(len(report["stage2_results"]), 4)
        for res in report["stage2_results"]:
            self.assertEqual(res["kind"], "smd_other")
            self.assertEqual(res["status"], pkg.STANDBY_UNSUPPORTED)
        for p in non_at_paths:
            self.assertNotIn(p, opened_paths)

        # Verify operator-supplied smd_at_ports override probes smd11 over a PTY.
        master_fd, slave_fd = os.openpty()
        slave_path = os.ttyname(slave_fd)
        smd11_link = os.path.join(self.dev_dir, "smd11")
        os.symlink(slave_path, smd11_link)
        stop_srv = threading.Event()

        def _fake_modem_smd11() -> None:
            buf = b""
            while not stop_srv.is_set():
                r, _, _ = select.select([master_fd], [], [], 0.05)
                if not r:
                    continue
                try:
                    data = os.read(master_fd, 256)
                except OSError:
                    break
                if not data:
                    break
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    cmd = line.strip().decode("ascii", "replace").upper()
                    if cmd == "AT":
                        os.write(master_fd, b"\r\nOK\r\n")
                    elif cmd == "ATI":
                        os.write(master_fd, b"\r\nQUALCOMM MSM8953\r\nOK\r\n")
                    else:
                        os.write(master_fd, b"\r\nOK\r\n")

        t = threading.Thread(target=_fake_modem_smd11, daemon=True)
        t.start()
        try:
            override_cfg = self._base_config(smd_at_ports=("smd11",))
            runner2 = probe.ModemCtrlProbe(override_cfg, env={pkg.ENV_OPT_IN: "1"})
            code2, report2 = runner2.run()
        finally:
            stop_srv.set()
            os.close(master_fd)
            os.close(slave_fd)
            t.join(timeout=1.0)

        self.assertEqual(code2, 0)
        self.assertEqual(report2["status"], "PASS")
        self.assertEqual(report2["verified_channels"], [smd11_link])

    # 12. Mid-run /proc holder claim after Stage 1 skips node with STANDBY_NODE_BUSY and zero writes
    def test_mid_run_proc_holder_claim_skips_node_with_zero_writes(self):
        smd0 = os.path.join(self.dev_dir, "smd0")
        with open(smd0, "wb") as fh:
            fh.write(b"")

        master_fd, slave_fd = os.openpty()
        slave_path = os.ttyname(slave_fd)
        smd7 = os.path.join(self.dev_dir, "smd7")
        os.symlink(slave_path, smd7)

        real_probe_at = probe.probe_at_serial_node
        probed_paths = []

        def _claim_smd7_during_smd0(path, *args, **kwargs):
            probed_paths.append(path)
            if path == smd0:
                # Simulate rild claiming smd7 after Stage 1 and before Stage 2 opens smd7.
                self._add_fake_proc(3001, "rild", ["/vendor/bin/hw/rild"], [smd7])
            return real_probe_at(path, *args, **kwargs)

        try:
            cfg = self._base_config(at_timeout=0.1)
            with mock.patch.object(
                probe, "probe_at_serial_node", side_effect=_claim_smd7_during_smd0
            ):
                runner = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
                code, report = runner.run()

            # Confirm zero bytes were written to the rild-claimed smd7 PTY.
            readable, _, _ = select.select([master_fd], [], [], 0.05)
            written_to_smd7 = os.read(master_fd, 256) if readable else b""
        finally:
            os.close(master_fd)
            os.close(slave_fd)

        self.assertEqual(code, 0)
        self.assertEqual(written_to_smd7, b"")
        self.assertNotIn(smd7, probed_paths)

        # Stage 1 saw smd7 as uncontested, but Stage 2 caught the mid-run rild claim.
        inv_by_path = {e["path"]: e for e in report["inventory"]}
        self.assertFalse(inv_by_path[smd7]["busy"])

        res_by_path = {r["path"]: r for r in report["stage2_results"]}
        self.assertEqual(res_by_path[smd7]["status"], pkg.STANDBY_NODE_BUSY)
        self.assertTrue(res_by_path[smd7]["holders"])
        self.assertEqual(res_by_path[smd7]["holders"][0]["comm"], "rild")
        self.assertEqual(res_by_path[smd7]["holders"][0]["pid"], 3001)

    # 13. TTY termios attributes are restored on both successful probe and timeout exit paths
    def test_at_probe_restores_tty_termios_on_success_and_timeout(self):
        # A. Successful probe path
        master_fd, slave_fd = os.openpty()
        slave_path = os.ttyname(slave_fd)
        orig_attrs = termios.tcgetattr(slave_fd)
        stop_srv = threading.Event()

        def _fake_modem() -> None:
            buf = b""
            while not stop_srv.is_set():
                r, _, _ = select.select([master_fd], [], [], 0.05)
                if not r:
                    continue
                try:
                    data = os.read(master_fd, 256)
                except OSError:
                    break
                if not data:
                    break
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    cmd = line.strip().decode("ascii", "replace").upper()
                    if cmd == "ATI":
                        os.write(master_fd, b"\r\nQUALCOMM MSM8953\r\nOK\r\n")
                    else:
                        os.write(master_fd, b"\r\nOK\r\n")

        t = threading.Thread(target=_fake_modem, daemon=True)
        t.start()
        try:
            res = at_probe.probe_at_serial_node(
                slave_path, commands=("AT", "ATI"), timeout=1.0
            )
            after_attrs = termios.tcgetattr(slave_fd)
        finally:
            stop_srv.set()
            os.close(master_fd)
            os.close(slave_fd)
            t.join(timeout=1.0)

        self.assertEqual(res["status"], "VERIFIED")
        self.assertEqual(after_attrs, orig_attrs)

        # B. Timeout path on silent PTY
        m2, s2 = os.openpty()
        s2_path = os.ttyname(s2)
        orig_attrs2 = termios.tcgetattr(s2)
        try:
            res2 = at_probe.probe_at_serial_node(
                s2_path, commands=("AT",), timeout=0.15
            )
            after_attrs2 = termios.tcgetattr(s2)
        finally:
            os.close(m2)
            os.close(s2)

        self.assertEqual(res2["status"], pkg.STANDBY_UNSUPPORTED)
        self.assertEqual(after_attrs2, orig_attrs2)

    # 14. Unread RX bytes are flushed before sending AT commands (TTY TCIFLUSH and non-TTY drain)
    def test_send_at_command_flushes_unread_rx_bytes_tty_and_non_tty(self):
        # A. TTY path using termios.TCIFLUSH
        master_fd, slave_fd = os.openpty()
        tty.setraw(slave_fd)
        os.set_blocking(slave_fd, False)
        os.write(master_fd, b"STALE_NOISE\r\nOK\r\n")
        # Wait briefly so bytes land in slave RX queue before send_at_command_fd flushes.
        select.select([slave_fd], [], [], 0.2)

        stop_srv = threading.Event()

        def _respond_csq() -> None:
            buf = b""
            while not stop_srv.is_set():
                r, _, _ = select.select([master_fd], [], [], 0.05)
                if not r:
                    continue
                try:
                    data = os.read(master_fd, 256)
                except OSError:
                    break
                if not data:
                    break
                buf += data
                if b"AT+CSQ\r\n" in buf:
                    os.write(master_fd, b"\r\n+CSQ: 22,0\r\nOK\r\n")
                    break

        t = threading.Thread(target=_respond_csq, daemon=True)
        t.start()
        try:
            raw, timed_out = at_probe.send_at_command_fd(slave_fd, "AT+CSQ", timeout=1.0)
        finally:
            stop_srv.set()
            os.close(master_fd)
            os.close(slave_fd)
            t.join(timeout=1.0)

        self.assertFalse(timed_out)
        self.assertNotIn(b"STALE_NOISE", raw)
        self.assertIn(b"+CSQ: 22,0", raw)

        # B. Non-TTY path using bounded read drain fallback (AF_UNIX socketpair)
        sock_a, sock_b = socket.socketpair()
        sock_a.setblocking(False)
        sock_b.sendall(b"STALE_SOCKET_BYTES\r\nOK\r\n")
        select.select([sock_a], [], [], 0.2)

        def _respond_socket() -> None:
            sock_b.settimeout(1.0)
            try:
                data = sock_b.recv(256)
                if b"AT\r\n" in data:
                    sock_b.sendall(b"\r\n+CFUN: 1\r\nOK\r\n")
            except OSError:
                pass

        t2 = threading.Thread(target=_respond_socket, daemon=True)
        t2.start()
        try:
            raw2, timed_out2 = at_probe.send_at_command_fd(
                sock_a.fileno(), "AT", timeout=1.0
            )
        finally:
            sock_a.close()
            sock_b.close()
            t2.join(timeout=1.0)

        self.assertFalse(timed_out2)
        self.assertNotIn(b"STALE_SOCKET_BYTES", raw2)
        self.assertIn(b"+CFUN: 1", raw2)

    # 15. URC arriving after OK/ERROR in the same response buffer does not cause a false timeout
    def test_at_response_with_trailing_urc_after_ok_does_not_time_out(self):
        self.assertTrue(at_probe._is_terminal_at_response(b"\r\nOK\r\n+CREG: 1\r\n"))
        self.assertTrue(at_probe._is_terminal_at_response(b"\r\nERROR\r\n+CREG: 0\r\n"))
        self.assertTrue(
            at_probe._is_terminal_at_response(b"\r\n+CME ERROR: 10\r\n+CREG: 1\r\n")
        )
        self.assertTrue(
            at_probe._is_terminal_at_response(b"\r\n+CMS ERROR: 500\r\n+CREG: 1\r\n")
        )
        self.assertFalse(at_probe._is_terminal_at_response(b"\r\n+CREG: 1\r\n"))

        master_fd, slave_fd = os.openpty()
        tty.setraw(slave_fd)
        os.set_blocking(slave_fd, False)
        stop_srv = threading.Event()

        def _urc_modem() -> None:
            buf = b""
            while not stop_srv.is_set():
                r, _, _ = select.select([master_fd], [], [], 0.05)
                if not r:
                    continue
                try:
                    data = os.read(master_fd, 256)
                except OSError:
                    break
                if not data:
                    break
                buf += data
                if b"AT\r\n" in buf:
                    os.write(master_fd, b"\r\nOK\r\n+CREG: 1\r\n")
                    break

        t = threading.Thread(target=_urc_modem, daemon=True)
        t.start()
        try:
            start = time.monotonic()
            raw, timed_out = at_probe.send_at_command_fd(slave_fd, "AT", timeout=0.8)
            elapsed = time.monotonic() - start
        finally:
            stop_srv.set()
            os.close(master_fd)
            os.close(slave_fd)
            t.join(timeout=1.0)

        self.assertFalse(timed_out)
        self.assertIn(b"OK", raw)
        self.assertIn(b"+CREG: 1", raw)
        self.assertLess(elapsed, 0.6)

    # 16. Silent PTY fails fast after initial AT timeout instead of sending remaining 4 commands
    def test_at_probe_fail_fast_when_initial_at_times_out(self):
        master_fd, slave_fd = os.openpty()
        os.set_blocking(slave_fd, False)
        os.set_blocking(master_fd, False)
        try:
            start = time.monotonic()
            res = at_probe.probe_at_fd(
                slave_fd,
                commands=pkg.READONLY_AT_COMMANDS,
                timeout=0.15,
            )
            elapsed = time.monotonic() - start

            received = bytearray()
            while True:
                r, _, _ = select.select([master_fd], [], [], 0.02)
                if not r:
                    break
                try:
                    chunk = os.read(master_fd, 256)
                except BlockingIOError:
                    break
                if not chunk:
                    break
                received.extend(chunk)
        finally:
            os.close(master_fd)
            os.close(slave_fd)

        self.assertEqual(res["status"], pkg.STANDBY_UNSUPPORTED)
        self.assertEqual(res["commands_attempted"], ["AT"])
        self.assertEqual(res["timed_out_commands"], ["AT"])
        self.assertEqual(bytes(received), b"AT\r\n")
        self.assertLess(elapsed, 0.5)

    # 17. QmiClientSession._transact validates SDU response/indication flags and client_id
    def test_qmi_transact_filters_colliding_indications_foreign_clients_and_echoed_requests(self):
        class _QueuedTransport:
            def __init__(self, rx_frames):
                self.sent = []
                self._rx = list(rx_frames)

            def send_frame(self, frame, timeout=0.0, stop_event=None):
                self.sent.append(frame)

            def recv_frame(self, timeout=0.0, stop_event=None):
                if not self._rx:
                    raise TimeoutError("No more queued frames")
                return self._rx.pop(0)

        active_cid = 0x0A
        foreign_cid = 0x09

        # 1) DMS operating mode query: ignore colliding DMS indication (0x04),
        #    echoed request (0x00), and foreign-client response (client_id=0x09 -> offline),
        #    then accept active client's response (client_id=0x0A -> online).
        dms_frames = [
            # Colliding DMS indication with same service, client_id, txn_id=1, msg_id=0x002D.
            qmi_qmux.encode_qmux_frame(
                service_type=qmi_qmux.QMI_SVC_DMS,
                client_id=active_cid,
                txn_id=1,
                msg_id=qmi_qmux.QMI_DMS_GET_OPERATING_MODE,
                tlvs={},
                qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                sdu_flags=qmi_qmux.QMI_SVC_FLAG_INDICATION,
            ),
            # Echoed DMS request frame (sdu_flags=0x00).
            qmi_qmux.encode_qmux_frame(
                service_type=qmi_qmux.QMI_SVC_DMS,
                client_id=active_cid,
                txn_id=1,
                msg_id=qmi_qmux.QMI_DMS_GET_OPERATING_MODE,
                tlvs={},
                qmux_flags=qmi_qmux.QMUX_FLAG_CONTROL_POINT,
                sdu_flags=qmi_qmux.QMI_SVC_FLAG_REQUEST,
            ),
            # Foreign-client DMS response claiming operating_mode=offline (3).
            qmi_qmux.encode_qmux_frame(
                service_type=qmi_qmux.QMI_SVC_DMS,
                client_id=foreign_cid,
                txn_id=1,
                msg_id=qmi_qmux.QMI_DMS_GET_OPERATING_MODE,
                tlvs={
                    0x02: _make_qmi_result_tlv(0, 0),
                    0x01: struct.pack("<B", 3),  # offline
                },
                qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                sdu_flags=qmi_qmux.QMI_SVC_FLAG_RESPONSE,
            ),
            # Valid active-client DMS response claiming operating_mode=online (0).
            qmi_qmux.encode_qmux_frame(
                service_type=qmi_qmux.QMI_SVC_DMS,
                client_id=active_cid,
                txn_id=1,
                msg_id=qmi_qmux.QMI_DMS_GET_OPERATING_MODE,
                tlvs={
                    0x02: _make_qmi_result_tlv(0, 0),
                    0x01: struct.pack("<B", 0),  # online
                },
                qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                sdu_flags=qmi_qmux.QMI_SVC_FLAG_RESPONSE,
            ),
        ]
        session = qmi_qmux.QmiClientSession(_QueuedTransport(dms_frames), timeout=0.2)
        _, opmode = session.query_dms_operating_mode(active_cid)
        self.assertTrue(opmode["ok"])
        self.assertEqual(opmode["operating_mode"], "online")

        # 2) CTL release_client_id: ignore colliding CTL indication (sdu_flags=0x02)
        #    and echoed CTL request (sdu_flags=0x00), then accept CTL response (sdu_flags=0x01).
        ctl_frames = [
            qmi_qmux.encode_qmux_frame(
                service_type=qmi_qmux.QMI_SVC_CTL,
                client_id=0x00,
                txn_id=1,
                msg_id=qmi_qmux.QMI_CTL_RELEASE_CLIENT_ID,
                tlvs={},
                qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                sdu_flags=qmi_qmux.QMI_CTL_FLAG_INDICATION,
            ),
            qmi_qmux.encode_qmux_frame(
                service_type=qmi_qmux.QMI_SVC_CTL,
                client_id=0x00,
                txn_id=1,
                msg_id=qmi_qmux.QMI_CTL_RELEASE_CLIENT_ID,
                tlvs={0x01: struct.pack("<BB", qmi_qmux.QMI_SVC_DMS, active_cid)},
                qmux_flags=qmi_qmux.QMUX_FLAG_CONTROL_POINT,
                sdu_flags=qmi_qmux.QMI_CTL_FLAG_REQUEST,
            ),
            qmi_qmux.encode_qmux_frame(
                service_type=qmi_qmux.QMI_SVC_CTL,
                client_id=0x00,
                txn_id=1,
                msg_id=qmi_qmux.QMI_CTL_RELEASE_CLIENT_ID,
                tlvs={
                    0x02: _make_qmi_result_tlv(0, 0),
                    0x01: struct.pack("<BB", qmi_qmux.QMI_SVC_DMS, active_cid),
                },
                qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                sdu_flags=qmi_qmux.QMI_CTL_FLAG_RESPONSE,
            ),
        ]
        ctl_session = qmi_qmux.QmiClientSession(_QueuedTransport(ctl_frames), timeout=0.2)
        self.assertTrue(ctl_session.release_client_id(qmi_qmux.QMI_SVC_DMS, active_cid))
        self.assertEqual(ctl_session.released_cids, [(qmi_qmux.QMI_SVC_DMS, active_cid)])

        # 3) Service response with compound bit (0x01) + response bit (0x02) = 0x03 is accepted.
        compound_resp = [
            qmi_qmux.encode_qmux_frame(
                service_type=qmi_qmux.QMI_SVC_DMS,
                client_id=active_cid,
                txn_id=1,
                msg_id=qmi_qmux.QMI_DMS_GET_OPERATING_MODE,
                tlvs={
                    0x02: _make_qmi_result_tlv(0, 0),
                    0x01: struct.pack("<B", 0),
                },
                qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                sdu_flags=qmi_qmux.QMI_SVC_FLAG_RESPONSE | 0x01,
            ),
        ]
        compound_session = qmi_qmux.QmiClientSession(_QueuedTransport(compound_resp), timeout=0.2)
        _, compound_opmode = compound_session.query_dms_operating_mode(active_cid)
        self.assertTrue(compound_opmode["ok"])
        self.assertEqual(compound_opmode["operating_mode"], "online")

        # 4) Peer sending only colliding indications / foreign frames times out cleanly.
        only_invalid_frames = [
            qmi_qmux.encode_qmux_frame(
                service_type=qmi_qmux.QMI_SVC_DMS,
                client_id=active_cid,
                txn_id=1,
                msg_id=qmi_qmux.QMI_DMS_GET_OPERATING_MODE,
                tlvs={},
                qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                sdu_flags=qmi_qmux.QMI_SVC_FLAG_INDICATION,
            ),
            qmi_qmux.encode_qmux_frame(
                service_type=qmi_qmux.QMI_SVC_DMS,
                client_id=foreign_cid,
                txn_id=1,
                msg_id=qmi_qmux.QMI_DMS_GET_OPERATING_MODE,
                tlvs={
                    0x02: _make_qmi_result_tlv(0, 0),
                    0x01: struct.pack("<B", 3),
                },
                qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                sdu_flags=qmi_qmux.QMI_SVC_FLAG_RESPONSE,
            ),
        ]
        timeout_session = qmi_qmux.QmiClientSession(
            _QueuedTransport(only_invalid_frames), timeout=0.1
        )
        with self.assertRaises(TimeoutError):
            timeout_session.query_dms_operating_mode(active_cid)

    # 18. Fail-closed gating when /proc/net/unix is unreadable or active socket inode cannot be resolved
    def test_qmux_socket_fail_closed_when_proc_net_unix_unreadable_or_inode_unresolved(self):
        sock_path = os.path.join(self.qmux_dir, "qmux_unverified_socket")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(sock_path)
        s.close()

        # A. Missing / unreadable <proc_root>/net/unix -> busy=True, STANDBY_NODE_BUSY.
        cfg = self._base_config()
        with mock.patch.object(
            probe,
            "probe_qmi_endpoint",
            side_effect=AssertionError("Unverified socket must not be probed"),
        ):
            runner = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
            code, report = runner.run()

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], pkg.STANDBY_NODE_BUSY)
        self.assertEqual(report["stage2_status"], pkg.STANDBY_NODE_BUSY)
        entry = report["inventory"][0]
        self.assertTrue(entry["shared_socket"])
        self.assertTrue(entry["busy"])
        self.assertEqual(entry["holder_resolution_status"], "proc_net_unix_unreadable")
        self.assertTrue(entry["holder_resolution_error"])
        self.assertEqual(report["stage2_results"][0]["status"], pkg.STANDBY_NODE_BUSY)
        self.assertEqual(
            report["stage2_results"][0]["holder_resolution_status"],
            "proc_net_unix_unreadable",
        )

        # B. Active inode in /proc/net/unix whose owning PID has unreadable /proc/<pid>/fd.
        self._write_proc_net_unix([(31001, sock_path)])
        self._add_fake_proc(3101, "rild", ["/vendor/bin/hw/rild"], ["socket:[31001]"])
        fd_dir = os.path.join(self.proc_root, "3101", "fd")
        os.chmod(fd_dir, 0o000)
        try:
            with mock.patch.object(
                probe,
                "probe_qmi_endpoint",
                side_effect=AssertionError("Unresolved inode socket must not be probed"),
            ):
                runner2 = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
                code2, report2 = runner2.run()
        finally:
            os.chmod(fd_dir, 0o700)

        self.assertEqual(code2, 0)
        self.assertEqual(report2["status"], pkg.STANDBY_NODE_BUSY)
        entry2 = report2["inventory"][0]
        self.assertTrue(entry2["listener_present"])
        self.assertTrue(entry2["busy"])
        self.assertEqual(entry2["holder_resolution_status"], "unresolved_socket_inode")
        self.assertEqual(entry2["socket_inodes"], [31001])
        self.assertEqual(entry2["unresolved_socket_inodes"], [31001])
        self.assertTrue(entry2["holder_resolution_error"])
        self.assertEqual(report2["stage2_results"][0]["status"], pkg.STANDBY_NODE_BUSY)

        # C. Mixed qmuxd + unresolved second inode must also fail closed.
        self._write_proc_net_unix([(31002, sock_path), (31003, sock_path)])
        self._add_fake_proc(3102, "qmuxd", ["/vendor/bin/qmuxd"], ["socket:[31002]"])
        with mock.patch.object(
            probe,
            "probe_qmi_endpoint",
            side_effect=AssertionError("Partially unresolved socket must not be probed"),
        ):
            runner3 = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
            code3, report3 = runner3.run()

        self.assertEqual(code3, 0)
        self.assertEqual(report3["status"], pkg.STANDBY_NODE_BUSY)
        entry3 = report3["inventory"][0]
        self.assertTrue(entry3["listener_present"])
        self.assertTrue(entry3["busy"])
        self.assertEqual(entry3["holder_resolution_status"], "unresolved_socket_inode")
        self.assertEqual(entry3["socket_inodes"], [31002, 31003])
        self.assertEqual(entry3["unresolved_socket_inodes"], [31003])
        self.assertEqual(report3["stage2_results"][0]["status"], pkg.STANDBY_NODE_BUSY)

    # 19. Live Linux AF_UNIX socket integration test against real /proc/net/unix and /proc/<pid>/fd
    def test_real_linux_af_unix_socket_inode_resolution(self):
        if not sys.platform.startswith("linux") or not os.path.isfile("/proc/net/unix"):
            self.skipTest("Linux /proc/net/unix is required for real AF_UNIX integration test")

        sock_path = os.path.join(self.qmux_dir, "live_af_unix_sock")
        listener_code = (
            "import socket, sys, time\n"
            "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
            "s.bind(sys.argv[1])\n"
            "s.listen(1)\n"
            "print('READY', flush=True)\n"
            "time.sleep(30)\n"
        )
        with subprocess.Popen(
            [sys.executable, "-c", listener_code, sock_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:
            try:
                assert proc.stdout is not None
                ready_line = proc.stdout.readline().strip()
                self.assertEqual(ready_line, "READY")

                # Verify both direct path and symlinked alias resolve via realpath + /proc/net/unix.
                sock_alias = os.path.join(self.tmpdir, "live_af_unix_alias")
                os.symlink(sock_path, sock_alias)

                holders_map = inventory.find_node_holders(
                    [sock_path, sock_alias], proc_root="/proc"
                )
                for candidate in (sock_path, sock_alias):
                    holders = holders_map[candidate]
                    self.assertTrue(holders, f"Expected real AF_UNIX listener holder for {candidate}")
                    pids = [h["pid"] for h in holders]
                    self.assertIn(proc.pid, pids)
                    matched = [h for h in holders if h["pid"] == proc.pid][0]
                    self.assertTrue(matched["comm"])
                    self.assertTrue(matched["cmdline"])
                    self.assertIn(sock_path, matched["cmdline"])

                inv, _ = inventory.run_stage1_inventory(
                    smd_globs=(),
                    qmux_socket_globs=(sock_path,),
                    proc_root="/proc",
                )
                self.assertEqual(len(inv), 1)
                entry = inv[0]
                self.assertTrue(entry["shared_socket"])
                self.assertTrue(entry["listener_present"])
                self.assertTrue(entry["busy"])
                self.assertEqual(entry["holder_resolution_status"], "verified_non_qmuxd")
                self.assertTrue(entry["socket_inodes"])
                self.assertEqual(entry["unresolved_socket_inodes"], [])

                cfg = self._base_config(
                    smd_globs=(),
                    qmux_socket_globs=(sock_path,),
                    proc_root="/proc",
                )
                with mock.patch.object(
                    probe,
                    "probe_qmi_endpoint",
                    side_effect=AssertionError("Live non-qmuxd AF_UNIX socket must not be probed"),
                ):
                    runner = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
                    code, report = runner.run()

                self.assertEqual(code, 0)
                self.assertEqual(report["status"], pkg.STANDBY_NODE_BUSY)
                self.assertEqual(report["stage2_results"][0]["status"], pkg.STANDBY_NODE_BUSY)
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3.0)


if __name__ == "__main__":
    unittest.main()
