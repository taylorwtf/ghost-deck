#!/usr/bin/env python3
"""Offline unit tests for deck/lab/modem_ctrl_probe/."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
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

    def _write_fake_proc_net_unix(self, entries: list) -> str:
        """Write a Linux /proc/net/unix table into ``self.proc_root/net/unix``.

        Each item in ``entries`` is ``(inode, path)``.
        """
        net_dir = os.path.join(self.proc_root, "net")
        os.makedirs(net_dir, exist_ok=True)
        unix_path = os.path.join(net_dir, "unix")
        lines = ["Num       RefCount Protocol Flags    Type St Inode Path\n"]
        for inode, path in entries:
            lines.append(
                f"0000000000000000: 00000002 00000000 00010000 0001 01 {inode:>6d} {path}\n"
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
            for env in ({}, {pkg.ENV_OPT_IN: "0"}, {pkg.ENV_OPT_IN: "true"}):
                with mock.patch("os.open", side_effect=AssertionError("Stage 1 must never call os.open")):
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

        # Symlink lockfile must be refused via O_NOFOLLOW / islink.
        real_target = os.path.join(self.tmpdir, "real_lock")
        with open(real_target, "wb") as fh:
            fh.write(b"")
        sym_lock = os.path.join(self.tmpdir, "sym_lock")
        os.symlink(real_target, sym_lock)
        self.assertIsNone(probe.acquire_exclusive_lock(sym_lock))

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
        self._write_fake_proc_net_unix([])
        srv_thread, stop_flag, state = _start_mock_qmux_server(
            sock_path, send_unsolicited_indication=True
        )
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

    # 9. Real bound Linux AF_UNIX socket holder detection via /proc/net/unix
    def test_real_bound_af_unix_socket_holder_detection_and_stage2_skip(self):
        if not os.path.isfile("/proc/net/unix"):
            self.skipTest("/proc/net/unix is not available on this platform")

        sock_path = os.path.join(self.qmux_dir, "live_bound_qmux_sock")
        child_script = (
            "import socket, sys\n"
            "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
            "s.bind(sys.argv[1])\n"
            "s.listen(1)\n"
            "print('READY', flush=True)\n"
            "sys.stdin.read()\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", child_script, sock_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            ready = proc.stdout.readline().strip() if proc.stdout else ""
            self.assertEqual(ready, "READY")

            holders_by_path = inventory.find_node_holders([sock_path], proc_root="/proc")
            holders = holders_by_path[sock_path]
            self.assertTrue(holders, "Expected find_node_holders to resolve bound AF_UNIX owner")
            holder_pids = [int(h["pid"]) for h in holders]
            self.assertIn(proc.pid, holder_pids)
            matched = [h for h in holders if int(h["pid"]) == proc.pid][0]
            self.assertTrue(matched["comm"])
            self.assertIn(sock_path, matched["cmdline"])

            # Stage 2 against real /proc must skip the live bound socket with zero connect() calls.
            cfg = self._base_config(proc_root="/proc")
            with mock.patch.object(
                socket.socket,
                "connect",
                side_effect=AssertionError("Stage 2 must not connect to held Unix socket"),
            ):
                runner = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
                code, report = runner.run()

            self.assertEqual(code, 0)
            self.assertEqual(report["status"], pkg.STANDBY_NODE_BUSY)
            self.assertEqual(report["stage2_status"], pkg.STANDBY_NODE_BUSY)
            self.assertEqual(len(report["stage2_results"]), 1)
            res = report["stage2_results"][0]
            self.assertEqual(res["path"], sock_path)
            self.assertEqual(res["status"], pkg.STANDBY_NODE_BUSY)
            self.assertIn(proc.pid, [int(h["pid"]) for h in res["holders"]])
        finally:
            if proc.stdin:
                proc.stdin.close()
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3.0)

    # 10. Fake /proc/net/unix with socket:[<inode>] symlinks for qmuxd & rild (including realpath)
    def test_fake_proc_net_unix_socket_inode_resolution_for_qmuxd_and_rild(self):
        real_sock_dir = os.path.join(self.tmpdir, "real_sockets")
        os.makedirs(real_sock_dir, exist_ok=True)
        qmux_sock = os.path.join(self.qmux_dir, "qmux_rild_socket")
        real_target_sock = os.path.join(real_sock_dir, "qmux_client_real")
        symlink_sock = os.path.join(self.qmux_dir, "qmux_client_link")

        s1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s1.bind(qmux_sock)
            s2.bind(real_target_sock)
            os.symlink(real_target_sock, symlink_sock)

            self._write_fake_proc_net_unix(
                [
                    (19775, qmux_sock),
                    (19776, real_target_sock),
                ]
            )
            self._add_fake_proc(3001, "qmuxd", ["/vendor/bin/qmuxd"], ["socket:[19775]"])
            self._add_fake_proc(3002, "rild", ["/vendor/bin/hw/rild"], ["socket:[19776]"])

            cfg = self._base_config()
            # Stage 1 must perform zero os.open calls while resolving socket:[<inode>] holders.
            with mock.patch(
                "os.open", side_effect=AssertionError("Stage 1 must never call os.open")
            ):
                stage1_code, stage1_report = probe.ModemCtrlProbe(cfg, env={}).run()

            self.assertEqual(stage1_code, 0)
            self.assertEqual(stage1_report["status"], pkg.STANDBY_OPT_IN_REQUIRED)
            inv_by_path = {entry["path"]: entry for entry in stage1_report["inventory"]}
            self.assertTrue(inv_by_path[qmux_sock]["busy"])
            self.assertEqual(inv_by_path[qmux_sock]["socket_inodes"], [19775])
            self.assertEqual(inv_by_path[qmux_sock]["holders"][0]["comm"], "qmuxd")
            self.assertTrue(inv_by_path[qmux_sock]["holders"][0]["protected"])
            self.assertEqual(inv_by_path[qmux_sock]["holders"][0]["matched_protected"], "qmuxd")

            self.assertTrue(inv_by_path[symlink_sock]["busy"])
            self.assertEqual(inv_by_path[symlink_sock]["socket_inodes"], [19776])
            self.assertEqual(inv_by_path[symlink_sock]["holders"][0]["comm"], "rild")
            self.assertTrue(inv_by_path[symlink_sock]["holders"][0]["protected"])
            self.assertEqual(inv_by_path[symlink_sock]["holders"][0]["matched_protected"], "rild")

            # Stage 2 must skip both sockets with STANDBY_NODE_BUSY and zero connect() calls.
            with mock.patch.object(
                socket.socket,
                "connect",
                side_effect=AssertionError("Stage 2 must not connect to qmuxd/rild sockets"),
            ):
                code, report = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"}).run()

            self.assertEqual(code, 0)
            self.assertEqual(report["status"], pkg.STANDBY_NODE_BUSY)
            self.assertEqual(report["stage2_status"], pkg.STANDBY_NODE_BUSY)
            self.assertEqual(len(report["stage2_results"]), 2)
            for res in report["stage2_results"]:
                self.assertEqual(res["status"], pkg.STANDBY_NODE_BUSY)
                self.assertTrue(res["holders"])
                self.assertTrue(res["holders"][0]["protected"])
        finally:
            s1.close()
            s2.close()

    # 11. Fail-closed gating when /proc/net/unix is missing or unreadable
    def test_fail_closed_when_proc_net_unix_missing_or_unreadable(self):
        sock_path = os.path.join(self.qmux_dir, "qmux_unverifiable_socket")
        smd7 = os.path.join(self.dev_dir, "smd7")
        with open(smd7, "wb") as fh:
            fh.write(b"")

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(sock_path)
            cfg = self._base_config()

            # Case A: <proc_root>/net/unix is missing.
            with mock.patch.object(
                socket.socket,
                "connect",
                side_effect=AssertionError("Stage 2 must fail closed without connect()"),
            ):
                code, report = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"}).run()

            self.assertEqual(code, 0)
            inv_by_path = {entry["path"]: entry for entry in report["inventory"]}
            self.assertTrue(inv_by_path[sock_path]["busy"])
            self.assertEqual(inv_by_path[sock_path]["holders"], [])
            self.assertIn("proc_net_unix_unreadable", str(inv_by_path[sock_path]["contention_reason"]))
            self.assertTrue(inv_by_path[sock_path]["visibility_warnings"])
            # Non-socket character/serial node must NOT be falsely marked busy.
            self.assertFalse(inv_by_path[smd7]["busy"])

            res_by_path = {r["path"]: r for r in report["stage2_results"]}
            self.assertEqual(res_by_path[sock_path]["status"], pkg.STANDBY_NODE_BUSY)
            self.assertEqual(res_by_path[sock_path]["holders"], [])

            # Case B: <proc_root>/net/unix exists but is unreadable (0o000).
            unix_path = self._write_fake_proc_net_unix([(20001, sock_path)])
            os.chmod(unix_path, 0o000)
            try:
                with mock.patch.object(
                    socket.socket,
                    "connect",
                    side_effect=AssertionError("Stage 2 must fail closed when /proc/net/unix is unreadable"),
                ):
                    code2, report2 = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"}).run()
            finally:
                os.chmod(unix_path, 0o600)

            self.assertEqual(code2, 0)
            inv2 = {entry["path"]: entry for entry in report2["inventory"]}
            self.assertTrue(inv2[sock_path]["busy"])
            self.assertEqual(inv2[sock_path]["holders"], [])
            self.assertIn("proc_net_unix_unreadable", str(inv2[sock_path]["contention_reason"]))
            res2 = {r["path"]: r for r in report2["stage2_results"]}
            self.assertEqual(res2[sock_path]["status"], pkg.STANDBY_NODE_BUSY)
        finally:
            srv.close()

    # 12. Fail-closed gating for unresolved active socket inode (hidepid) and /proc/<pid>/fd denials
    def test_fail_closed_on_unresolved_socket_inode_and_proc_fd_permission_denied(self):
        sock_path = os.path.join(self.qmux_dir, "qmux_hidden_owner_socket")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(sock_path)
            cfg = self._base_config()

            # Case A: Active socket inode in /proc/net/unix, but no PID owns it (hidepid).
            self._write_fake_proc_net_unix([(24680, sock_path)])
            with mock.patch.object(
                socket.socket,
                "connect",
                side_effect=AssertionError("Stage 2 must fail closed on unresolved active inode"),
            ):
                code, report = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"}).run()

            self.assertEqual(code, 0)
            self.assertEqual(report["status"], pkg.STANDBY_NODE_BUSY)
            inv = report["inventory"][0]
            self.assertTrue(inv["busy"])
            self.assertEqual(inv["holders"], [])
            self.assertEqual(inv["socket_inodes"], [24680])
            self.assertIn("unix_socket_inode_owner_unresolved", str(inv["contention_reason"]))
            self.assertEqual(report["stage2_results"][0]["status"], pkg.STANDBY_NODE_BUSY)

            # Case B: Readable /proc/net/unix (no active inode listed), but /proc/<pid>/fd raises PermissionError.
            self._write_fake_proc_net_unix([])
            hidden_fd_dir = os.path.join(self.proc_root, "9999", "fd")
            os.makedirs(hidden_fd_dir, exist_ok=True)
            os.chmod(hidden_fd_dir, 0o000)
            try:
                with mock.patch.object(
                    socket.socket,
                    "connect",
                    side_effect=AssertionError("Stage 2 must fail closed on /proc/<pid>/fd denial"),
                ):
                    code2, report2 = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"}).run()
            finally:
                os.chmod(hidden_fd_dir, 0o700)

            self.assertEqual(code2, 0)
            self.assertEqual(report2["status"], pkg.STANDBY_NODE_BUSY)
            inv2 = report2["inventory"][0]
            self.assertTrue(inv2["busy"])
            self.assertEqual(inv2["holders"], [])
            self.assertIn("proc_fd_permission_denied", str(inv2["contention_reason"]))
            self.assertEqual(report2["stage2_results"][0]["status"], pkg.STANDBY_NODE_BUSY)
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
