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
                        0x14: struct.pack("<B", 5),  # 1-byte EV-DO SINR
                        0x16: struct.pack("<bB", -9, 0x08),  # LTE RSRQ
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


def _start_mock_qmuxd_ipc_server(
    sock_path: str,
    fail_after_dms_alloc: bool = False,
    send_unsolicited_indication: bool = False,
    send_foreign_cid_frame: bool = False,
    malformed_mode: str = "",
):
    """Run a local AF_UNIX server speaking Android Qualcomm qmuxd IPC framing."""
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    srv.listen(4)
    srv.settimeout(2.0)

    state = {
        "peer_path": None,
        "registered": False,
        "unregistered": False,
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
        next_cid = 20
        try:
            conn, peer_addr = srv.accept()
        except OSError:
            srv.close()
            return
        state["peer_path"] = peer_addr
        conn.settimeout(1.5)
        try:
            while not stop_flag.is_set():
                hdr_bytes = _recv_exact(conn, qmi_qmux.QMUXD_HDR_SIZE)
                if len(hdr_bytes) < qmi_qmux.QMUXD_HDR_SIZE:
                    break
                (total_size,) = struct.unpack_from("<I", hdr_bytes, 0)
                payload = _recv_exact(conn, total_size - qmi_qmux.QMUXD_HDR_SIZE)
                if len(payload) < total_size - qmi_qmux.QMUXD_HDR_SIZE:
                    break
                msg = qmi_qmux.decode_qmuxd_message(hdr_bytes + payload)
                ipc_msg_id = int(msg["msg_id"])
                qmux_client_id = int(msg["qmux_client_id"])
                qmux_txn_id = int(msg["qmux_txn_id"])
                conn_id = int(msg["qmi_conn_id"])
                svc = int(msg["qmi_service_id"])
                cid = int(msg["qmi_client_id"])

                if ipc_msg_id == qmi_qmux.QMUXD_MSG_ADD_QMUX_CLIENT:
                    if malformed_mode == "bad_reg_size":
                        conn.sendall(struct.pack("<I", 8) + b"\x00" * 4)
                        continue
                    if malformed_mode == "reg_sys_err":
                        conn.sendall(
                            qmi_qmux.encode_qmuxd_message(
                                msg_id=qmi_qmux.QMUXD_MSG_ADD_QMUX_CLIENT,
                                qmux_client_id=qmux_client_id,
                                qmux_txn_id=qmux_txn_id,
                                sys_err_code=-1,
                                qmi_conn_id=conn_id,
                            )
                        )
                        continue
                    if malformed_mode == "unexpected_reg_msg":
                        conn.sendall(
                            qmi_qmux.encode_qmuxd_message(
                                msg_id=99,
                                qmux_client_id=qmux_client_id,
                                qmux_txn_id=qmux_txn_id,
                                qmi_conn_id=conn_id,
                            )
                        )
                        continue
                    state["registered"] = True
                    conn.sendall(
                        qmi_qmux.encode_qmuxd_message(
                            msg_id=qmi_qmux.QMUXD_MSG_ADD_QMUX_CLIENT,
                            qmux_client_id=qmux_client_id,
                            qmux_txn_id=qmux_txn_id,
                            qmi_conn_id=conn_id,
                        )
                    )
                    continue

                if ipc_msg_id == qmi_qmux.QMUXD_MSG_DEL_QMUX_CLIENT:
                    state["unregistered"] = True
                    break

                if ipc_msg_id == qmi_qmux.QMUXD_MSG_ALLOC_QMI_CLIENT_ID:
                    alloc_cid = next_cid
                    next_cid += 1
                    state["allocated"].append((svc, alloc_cid))
                    conn.sendall(
                        qmi_qmux.encode_qmuxd_message(
                            msg_id=qmi_qmux.QMUXD_MSG_ALLOC_QMI_CLIENT_ID,
                            qmux_client_id=qmux_client_id,
                            qmux_txn_id=qmux_txn_id,
                            qmi_conn_id=conn_id,
                            qmi_service_id=svc,
                            qmi_client_id=alloc_cid,
                        )
                    )
                    continue

                if ipc_msg_id == qmi_qmux.QMUXD_MSG_RELEASE_QMI_CLIENT_ID:
                    state["released"].append((svc, cid))
                    conn.sendall(
                        qmi_qmux.encode_qmuxd_message(
                            msg_id=qmi_qmux.QMUXD_MSG_RELEASE_QMI_CLIENT_ID,
                            qmux_client_id=qmux_client_id,
                            qmux_txn_id=qmux_txn_id,
                            qmi_conn_id=conn_id,
                            qmi_service_id=svc,
                            qmi_client_id=cid,
                        )
                    )
                    continue

                if ipc_msg_id == qmi_qmux.QMUXD_MSG_WRITE_QMI_SDU:
                    sdu_req = qmi_qmux.decode_qmi_sdu(svc, msg["payload"])
                    qmi_msg_id = int(sdu_req["msg_id"])
                    qmi_txn_id = int(sdu_req["txn_id"])
                    state["requests"].append((svc, cid, qmi_msg_id))

                    if fail_after_dms_alloc and svc == qmi_qmux.QMI_SVC_DMS:
                        continue

                    if malformed_mode == "bad_sdu_payload" and svc == qmi_qmux.QMI_SVC_DMS:
                        conn.sendall(
                            qmi_qmux.encode_qmuxd_message(
                                msg_id=qmi_qmux.QMUXD_MSG_WRITE_QMI_SDU,
                                qmux_client_id=qmux_client_id,
                                qmux_txn_id=qmux_txn_id,
                                qmi_conn_id=conn_id,
                                qmi_service_id=svc,
                                qmi_client_id=cid,
                                payload=b"\x02\x01",
                            )
                        )
                        continue

                    if (
                        send_unsolicited_indication
                        and svc == qmi_qmux.QMI_SVC_DMS
                        and qmi_msg_id == qmi_qmux.QMI_DMS_GET_DEVICE_REV_ID
                    ):
                        # Same svc, cid, txn_id, msg_id but INDICATION flag (0x04)
                        ind_sdu = qmi_qmux.encode_qmi_sdu(
                            service_type=svc,
                            txn_id=qmi_txn_id,
                            msg_id=qmi_msg_id,
                            tlvs={
                                0x02: _make_qmi_result_tlv(0, 0),
                                0x01: b"WRONG_INDICATION_REV",
                            },
                            sdu_flags=qmi_qmux.QMI_SVC_FLAG_INDICATION,
                        )
                        conn.sendall(
                            qmi_qmux.encode_qmuxd_message(
                                msg_id=qmi_qmux.QMUXD_MSG_WRITE_QMI_SDU,
                                qmux_client_id=qmux_client_id,
                                qmux_txn_id=qmux_txn_id,
                                qmi_conn_id=conn_id,
                                qmi_service_id=svc,
                                qmi_client_id=cid,
                                payload=ind_sdu,
                            )
                        )

                    if (
                        send_foreign_cid_frame
                        and svc == qmi_qmux.QMI_SVC_DMS
                        and qmi_msg_id == qmi_qmux.QMI_DMS_GET_DEVICE_REV_ID
                    ):
                        # Same svc, txn_id, msg_id, RESPONSE flag, but foreign client_id=99
                        foreign_sdu = qmi_qmux.encode_qmi_sdu(
                            service_type=svc,
                            txn_id=qmi_txn_id,
                            msg_id=qmi_msg_id,
                            tlvs={
                                0x02: _make_qmi_result_tlv(0, 0),
                                0x01: b"FOREIGN_CLIENT_REV",
                            },
                            sdu_flags=qmi_qmux.QMI_SVC_FLAG_RESPONSE,
                        )
                        conn.sendall(
                            qmi_qmux.encode_qmuxd_message(
                                msg_id=qmi_qmux.QMUXD_MSG_WRITE_QMI_SDU,
                                qmux_client_id=qmux_client_id,
                                qmux_txn_id=qmux_txn_id,
                                qmi_conn_id=conn_id,
                                qmi_service_id=svc,
                                qmi_client_id=99,
                                payload=foreign_sdu,
                            )
                        )

                    if svc == qmi_qmux.QMI_SVC_DMS and qmi_msg_id == qmi_qmux.QMI_DMS_GET_DEVICE_REV_ID:
                        resp_tlvs = {
                            0x02: _make_qmi_result_tlv(0, 0),
                            0x01: b"MPSS.TA.2.3.c1-00263-8953_GEN_PACK-1.114372.1.115582.1",
                        }
                    elif svc == qmi_qmux.QMI_SVC_DMS and qmi_msg_id == qmi_qmux.QMI_DMS_GET_OPERATING_MODE:
                        resp_tlvs = {
                            0x02: _make_qmi_result_tlv(0, 0),
                            0x01: struct.pack("<B", 0),
                        }
                    elif svc == qmi_qmux.QMI_SVC_NAS and qmi_msg_id == qmi_qmux.QMI_NAS_GET_SERVING_SYSTEM:
                        resp_tlvs = {
                            0x02: _make_qmi_result_tlv(0, 0),
                            0x01: struct.pack("<BBBBBB", 1, 1, 1, 1, 1, 0x08),
                            0x12: struct.pack("<HHB", 310, 410, 0),
                        }
                    elif svc == qmi_qmux.QMI_SVC_NAS and qmi_msg_id == qmi_qmux.QMI_NAS_GET_SIGNAL_STRENGTH:
                        resp_tlvs = {
                            0x02: _make_qmi_result_tlv(0, 0),
                            0x01: struct.pack("<bB", -75, 0x08),
                            0x14: struct.pack("<B", 5),  # 1-byte EV-DO SINR
                            0x16: struct.pack("<bB", -9, 0x08),  # LTE RSRQ
                            0x18: struct.pack("<h", -98),
                        }
                    else:
                        resp_tlvs = {0x02: _make_qmi_result_tlv(1, 0x0047)}

                    resp_sdu = qmi_qmux.encode_qmi_sdu(
                        service_type=svc,
                        txn_id=qmi_txn_id,
                        msg_id=qmi_msg_id,
                        tlvs=resp_tlvs,
                        sdu_flags=qmi_qmux.QMI_SVC_FLAG_RESPONSE,
                    )
                    conn.sendall(
                        qmi_qmux.encode_qmuxd_message(
                            msg_id=qmi_qmux.QMUXD_MSG_WRITE_QMI_SDU,
                            qmux_client_id=qmux_client_id,
                            qmux_txn_id=qmux_txn_id,
                            qmi_conn_id=conn_id,
                            qmi_service_id=svc,
                            qmi_client_id=cid,
                            payload=resp_sdu,
                        )
                    )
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

        # NAS signal strength response (TLV 0x16 LTE RSRQ + 1-byte TLV 0x14 EV-DO SINR)
        nas_frame = qmi_qmux.encode_qmux_frame(
            service_type=qmi_qmux.QMI_SVC_NAS,
            client_id=13,
            txn_id=0x0005,
            msg_id=qmi_qmux.QMI_NAS_GET_SIGNAL_STRENGTH,
            tlvs={
                0x02: _make_qmi_result_tlv(0, 0),
                0x01: struct.pack("<bB", -82, 0x08),
                0x14: struct.pack("<B", 7),  # 1-byte EV-DO SINR
                0x16: struct.pack("<bB", -11, 0x08),  # LTE RSRQ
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

        # When only 1-byte EV-DO SINR TLV 0x14 is present (no TLV 0x16), rsrq_db must be None.
        nas_no_rsrq = qmi_qmux.encode_qmux_frame(
            service_type=qmi_qmux.QMI_SVC_NAS,
            client_id=13,
            txn_id=0x0006,
            msg_id=qmi_qmux.QMI_NAS_GET_SIGNAL_STRENGTH,
            tlvs={
                0x02: _make_qmi_result_tlv(0, 0),
                0x01: struct.pack("<bB", -82, 0x08),
                0x14: struct.pack("<B", 7),
                0x18: struct.pack("<h", -104),
            },
            qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
            sdu_flags=qmi_qmux.QMI_SVC_FLAG_RESPONSE,
        )
        parsed_no_rsrq = qmi_qmux.parse_nas_signal_strength(
            qmi_qmux.decode_qmux_frame(nas_no_rsrq)
        )
        self.assertTrue(parsed_no_rsrq["ok"])
        self.assertEqual(parsed_no_rsrq["rssi_dbm"], -82)
        self.assertIsNone(parsed_no_rsrq["rsrq_db"])
        self.assertEqual(parsed_no_rsrq["rsrp_dbm"], -104)

        # Even if TLV 0x14 happens to be >= 2 bytes, it must NOT be read as LTE RSRQ.
        nas_wide_0x14 = qmi_qmux.encode_qmux_frame(
            service_type=qmi_qmux.QMI_SVC_NAS,
            client_id=13,
            txn_id=0x0007,
            msg_id=qmi_qmux.QMI_NAS_GET_SIGNAL_STRENGTH,
            tlvs={
                0x02: _make_qmi_result_tlv(0, 0),
                0x01: struct.pack("<bB", -82, 0x08),
                0x14: struct.pack("<bB", -11, 0x08),
            },
            qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
            sdu_flags=qmi_qmux.QMI_SVC_FLAG_RESPONSE,
        )
        parsed_wide_0x14 = qmi_qmux.parse_nas_signal_strength(
            qmi_qmux.decode_qmux_frame(nas_wide_0x14)
        )
        self.assertIsNone(parsed_wide_0x14["rsrq_db"])

        # qmuxd_msg_hdr_t encode/decode round-trip and error validation
        ipc_bytes = qmi_qmux.encode_qmuxd_message(
            msg_id=qmi_qmux.QMUXD_MSG_WRITE_QMI_SDU,
            qmux_client_id=1234,
            qmux_txn_id=9,
            qmi_conn_id=qmi_qmux.QMUXD_CONN_ID_RMNET_0,
            qmi_service_id=qmi_qmux.QMI_SVC_NAS,
            qmi_client_id=13,
            payload=b"\x01\x02\x03",
        )
        self.assertEqual(len(ipc_bytes), qmi_qmux.QMUXD_HDR_SIZE + 3)
        ipc_dec = qmi_qmux.decode_qmuxd_message(ipc_bytes)
        self.assertEqual(ipc_dec["qmux_client_id"], 1234)
        self.assertEqual(ipc_dec["qmux_txn_id"], 9)
        self.assertEqual(ipc_dec["qmi_service_id"], qmi_qmux.QMI_SVC_NAS)
        self.assertEqual(ipc_dec["qmi_client_id"], 13)
        self.assertEqual(ipc_dec["payload"], b"\x01\x02\x03")
        with self.assertRaises(ValueError):
            qmi_qmux.decode_qmuxd_message(b"\x00" * 10)
        with self.assertRaises(ValueError):
            qmi_qmux.decode_qmuxd_message(ipc_bytes[:-1])

        # Truncated / bad if_type frames must raise ValueError.
        with self.assertRaises(ValueError):
            qmi_qmux.decode_qmux_frame(b"\x01\x05\x00")
        with self.assertRaises(ValueError):
            qmi_qmux.decode_qmux_frame(b"\x02" + ctl_frame[1:])
        with self.assertRaises(ValueError):
            qmi_qmux.decode_qmux_frame(ctl_frame[:-1])

    # 7. Response correlation: reject indications and foreign client IDs
    def test_qmi_session_transact_rejects_indications_and_foreign_client_ids(self):
        client_sock, peer_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        client_sock.setblocking(False)
        peer_sock.settimeout(1.0)
        transport = qmi_qmux.QmuxTransport(sock=client_sock)
        session = qmi_qmux.QmiClientSession(transport, timeout=0.5)

        def _peer_respond() -> None:
            # Read request frame (txn_id will be 1 for first service txn)
            raw = peer_sock.recv(4096)
            req = qmi_qmux.decode_qmux_frame(raw)
            txn_id = int(req["txn_id"])
            svc = int(req["service_type"])
            cid = int(req["client_id"])
            msg_id = int(req["msg_id"])

            # 1. Foreign client_id=99 with QMI_SVC_FLAG_INDICATION (0x04) & matching svc/txn/msg
            peer_sock.sendall(
                qmi_qmux.encode_qmux_frame(
                    service_type=svc,
                    client_id=99,
                    txn_id=txn_id,
                    msg_id=msg_id,
                    tlvs={0x02: _make_qmi_result_tlv(0, 0), 0x01: b"BAD_IND_FOREIGN"},
                    qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                    sdu_flags=qmi_qmux.QMI_SVC_FLAG_INDICATION,
                )
            )
            # 2. Matching client_id=13 but QMI_SVC_FLAG_INDICATION (0x04)
            peer_sock.sendall(
                qmi_qmux.encode_qmux_frame(
                    service_type=svc,
                    client_id=cid,
                    txn_id=txn_id,
                    msg_id=msg_id,
                    tlvs={0x02: _make_qmi_result_tlv(0, 0), 0x01: b"BAD_IND_SAME_CID"},
                    qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                    sdu_flags=qmi_qmux.QMI_SVC_FLAG_INDICATION,
                )
            )
            # 3. Foreign client_id=99 with QMI_SVC_FLAG_RESPONSE (0x02) & matching svc/txn/msg
            peer_sock.sendall(
                qmi_qmux.encode_qmux_frame(
                    service_type=svc,
                    client_id=99,
                    txn_id=txn_id,
                    msg_id=msg_id,
                    tlvs={0x02: _make_qmi_result_tlv(0, 0), 0x01: b"BAD_RESP_FOREIGN"},
                    qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                    sdu_flags=qmi_qmux.QMI_SVC_FLAG_RESPONSE,
                )
            )
            # 4. Valid matching response: client_id=13, QMI_SVC_FLAG_RESPONSE (0x02)
            peer_sock.sendall(
                qmi_qmux.encode_qmux_frame(
                    service_type=svc,
                    client_id=cid,
                    txn_id=txn_id,
                    msg_id=msg_id,
                    tlvs={0x02: _make_qmi_result_tlv(0, 0), 0x01: b"MSM8953_VALID_REV"},
                    qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                    sdu_flags=qmi_qmux.QMI_SVC_FLAG_RESPONSE,
                )
            )

        t = threading.Thread(target=_peer_respond, daemon=True)
        t.start()
        try:
            _, parsed = session.query_dms_device_rev(client_id=13)
        finally:
            t.join(timeout=1.5)
            transport.close()
            peer_sock.close()

        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["device_rev_id"], "MSM8953_VALID_REV")

        # Also verify CTL transaction rejects QMI_CTL_FLAG_INDICATION (0x02) and non-zero client_id
        c2, p2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        c2.setblocking(False)
        p2.settimeout(1.0)
        t_ctl = qmi_qmux.QmuxTransport(sock=c2)
        s_ctl = qmi_qmux.QmiClientSession(t_ctl, timeout=0.5)

        def _peer_ctl() -> None:
            raw = p2.recv(4096)
            req = qmi_qmux.decode_qmux_frame(raw)
            txn_id = int(req["txn_id"])
            # Indication on CTL
            p2.sendall(
                qmi_qmux.encode_qmux_frame(
                    service_type=qmi_qmux.QMI_SVC_CTL,
                    client_id=0x00,
                    txn_id=txn_id,
                    msg_id=qmi_qmux.QMI_CTL_GET_CLIENT_ID,
                    tlvs={
                        0x02: _make_qmi_result_tlv(0, 0),
                        0x01: struct.pack("<BB", qmi_qmux.QMI_SVC_DMS, 99),
                    },
                    qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                    sdu_flags=qmi_qmux.QMI_CTL_FLAG_INDICATION,
                )
            )
            # Valid CTL response
            p2.sendall(
                qmi_qmux.encode_qmux_frame(
                    service_type=qmi_qmux.QMI_SVC_CTL,
                    client_id=0x00,
                    txn_id=txn_id,
                    msg_id=qmi_qmux.QMI_CTL_GET_CLIENT_ID,
                    tlvs={
                        0x02: _make_qmi_result_tlv(0, 0),
                        0x01: struct.pack("<BB", qmi_qmux.QMI_SVC_DMS, 17),
                    },
                    qmux_flags=qmi_qmux.QMUX_FLAG_SERVICE,
                    sdu_flags=qmi_qmux.QMI_CTL_FLAG_RESPONSE,
                )
            )

        t2 = threading.Thread(target=_peer_ctl, daemon=True)
        t2.start()
        try:
            cid = s_ctl.allocate_client_id(qmi_qmux.QMI_SVC_DMS)
        finally:
            t2.join(timeout=1.5)
            t_ctl.close()
            p2.close()

        self.assertEqual(cid, 17)

    # 8. End-to-end qmuxd IPC probe over AF_UNIX socket + CID release & socket cleanup
    def test_qmuxd_ipc_unix_socket_end_to_end_and_cid_release_on_success_timeout_and_stop(self):
        sock_path = os.path.join(self.qmux_dir, "qmux_connect_socket")
        srv_thread, stop_flag, state = _start_mock_qmuxd_ipc_server(
            sock_path,
            send_unsolicited_indication=True,
            send_foreign_cid_frame=True,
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
        self.assertTrue(state["registered"])
        self.assertTrue(state["unregistered"])
        # Client socket was bound to a temporary local path and cleaned up in finally.
        self.assertTrue(state["peer_path"])
        self.assertFalse(os.path.exists(state["peer_path"]))

        res = report["stage2_results"][0]
        self.assertEqual(res["protocol"], "QMI_QMUXD_IPC")
        tel = res["parsed_telemetry"]
        self.assertTrue(tel["dms_device_rev"]["ok"])
        self.assertTrue(tel["dms_device_rev"]["mpss_present"])
        self.assertNotEqual(tel["dms_device_rev"]["device_rev_id"], "WRONG_INDICATION_REV")
        self.assertNotEqual(tel["dms_device_rev"]["device_rev_id"], "FOREIGN_CLIENT_REV")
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

        # Verify CID release and socket cleanup even when DMS queries time out.
        sock_path2 = os.path.join(self.qmux_dir, "qmux_timeout_socket")
        t2, stop2, state2 = _start_mock_qmuxd_ipc_server(
            sock_path2, fail_after_dms_alloc=True
        )
        try:
            res2 = qmi_qmux.probe_qmuxd_socket_endpoint(
                sock_path2, timeout=0.15, client_socket_dir=self.tmpdir
            )
        finally:
            stop2.set()
            t2.join(timeout=2.0)

        self.assertTrue(state2["allocated"])
        self.assertEqual(set(state2["allocated"]), set(state2["released"]))
        self.assertTrue(res2["client_ids_released"])
        self.assertTrue(state2["peer_path"])
        self.assertFalse(os.path.exists(state2["peer_path"]))

        # Verify CID release when stop_event is triggered mid-session (SIGTERM / SIGINT).
        sock_path3 = os.path.join(self.qmux_dir, "qmux_stop_socket")
        t3, stop3, state3 = _start_mock_qmuxd_ipc_server(
            sock_path3, fail_after_dms_alloc=True
        )
        stop_ev = threading.Event()

        def _trigger_stop() -> None:
            time.sleep(0.06)
            stop_ev.set()

        stopper = threading.Thread(target=_trigger_stop, daemon=True)
        stopper.start()
        try:
            res3 = qmi_qmux.probe_qmuxd_socket_endpoint(
                sock_path3, timeout=0.6, stop_event=stop_ev, client_socket_dir=self.tmpdir
            )
        finally:
            stopper.join(timeout=1.0)
            stop3.set()
            t3.join(timeout=2.0)

        self.assertTrue(state3["allocated"])
        self.assertEqual(set(state3["allocated"]), set(state3["released"]))
        self.assertTrue(res3["client_ids_released"])
        self.assertFalse(os.path.exists(state3["peer_path"]))

    # 9. Malformed / unexpected qmuxd IPC responses fail cleanly within qmi_timeout
    def test_qmuxd_ipc_malformed_and_unexpected_responses_standby_cleanly(self):
        for mode in ("bad_reg_size", "reg_sys_err", "unexpected_reg_msg", "bad_sdu_payload"):
            sock_path = os.path.join(self.qmux_dir, f"qmux_{mode}.sock")
            t, stop, state = _start_mock_qmuxd_ipc_server(sock_path, malformed_mode=mode)
            start = time.monotonic()
            try:
                res = qmi_qmux.probe_qmuxd_socket_endpoint(
                    sock_path, timeout=0.2, client_socket_dir=self.tmpdir
                )
                elapsed = time.monotonic() - start
            finally:
                stop.set()
                t.join(timeout=2.0)

            self.assertLess(elapsed, 1.5, msg=f"mode={mode} exceeded timeout bound")
            self.assertEqual(res["protocol"], "QMI_QMUXD_IPC")
            if mode == "bad_sdu_payload":
                # NAS queries still succeed or DMS fails cleanly; all allocated CIDs released.
                self.assertEqual(set(state["allocated"]), set(state["released"]))
                self.assertTrue(any("dms_device_rev" in e for e in res["errors"]))
            else:
                self.assertEqual(res["status"], pkg.STANDBY_UNSUPPORTED, msg=f"mode={mode}")
                self.assertFalse(res["parsed_telemetry"]["verified"])
                self.assertTrue(res["errors"])
            if state["peer_path"]:
                self.assertFalse(os.path.exists(state["peer_path"]))

    # 10. Raw QMUX transport offline integration test (success + timeout CID release)
    def test_raw_qmux_transport_end_to_end_and_cid_release(self):
        # Test raw QMUX over a direct transport (modeling /dev/smdcntl* framing)
        sock_path = os.path.join(self.tmpdir, "raw_qmux_peer.sock")
        t, stop, state = _start_mock_qmux_server(
            sock_path, send_unsolicited_indication=True
        )
        try:
            client_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client_sock.settimeout(1.0)
            client_sock.connect(sock_path)
            client_sock.setblocking(False)
            transport = qmi_qmux.QmuxTransport(sock=client_sock)
            res = qmi_qmux.probe_qmi_transport(transport, timeout=0.4)
        finally:
            stop.set()
            t.join(timeout=2.0)

        self.assertEqual(res["protocol"], "QMI_QMUX")
        self.assertEqual(res["status"], "VERIFIED")
        tel = res["parsed_telemetry"]
        self.assertTrue(tel["dms_device_rev"]["ok"])
        self.assertEqual(tel["nas_signal_strength"]["rssi_dbm"], -75)
        self.assertEqual(tel["nas_signal_strength"]["rsrq_db"], -9)
        self.assertEqual(tel["nas_signal_strength"]["rsrp_dbm"], -98)
        self.assertEqual(len(state["allocated"]), 2)
        self.assertEqual(set(state["allocated"]), set(state["released"]))

        # Verify raw QMUX CID release on timeout
        sock_path2 = os.path.join(self.tmpdir, "raw_qmux_timeout.sock")
        t2, stop2, state2 = _start_mock_qmux_server(
            sock_path2, fail_after_dms_alloc=True
        )
        try:
            c2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c2.settimeout(1.0)
            c2.connect(sock_path2)
            c2.setblocking(False)
            res2 = qmi_qmux.probe_qmi_transport(
                qmi_qmux.QmuxTransport(sock=c2), timeout=0.15
            )
        finally:
            stop2.set()
            t2.join(timeout=2.0)

        self.assertTrue(state2["allocated"])
        self.assertEqual(set(state2["allocated"]), set(state2["released"]))
        self.assertTrue(res2["client_ids_released"])

        # Verify probe_qmi_smdcntl_endpoint maps missing char device to STANDBY_NODE_ABSENT
        missing = qmi_qmux.probe_qmi_smdcntl_endpoint(
            os.path.join(self.dev_dir, "smdcntl99"), timeout=0.2
        )
        self.assertEqual(missing["protocol"], "QMI_QMUX")
        self.assertEqual(missing["status"], pkg.STANDBY_NODE_ABSENT)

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

    # 9. qmuxd-held qmux_socket is connectable while rild-held smdcntl0 stays STANDBY_NODE_BUSY
    def test_qmuxd_held_qmux_socket_connectable_while_rild_smdcntl_is_busy(self):
        sock_path = os.path.join(self.qmux_dir, "qmux_client_socket")
        smdcntl0 = os.path.join(self.dev_dir, "smdcntl0")
        with open(smdcntl0, "wb") as fh:
            fh.write(b"")

        srv_thread, stop_flag, state = _start_mock_qmuxd_ipc_server(sock_path)
        self._add_fake_proc(2101, "qmuxd", ["/vendor/bin/qmuxd"], [sock_path])
        self._add_fake_proc(2102, "rild", ["/vendor/bin/hw/rild"], [smdcntl0])

        try:
            cfg = self._base_config()
            with mock.patch.object(
                probe,
                "probe_qmuxd_socket_endpoint",
                wraps=probe.probe_qmuxd_socket_endpoint,
            ) as spy_probe_qmuxd:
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
        self.assertEqual(inv_by_path[sock_path]["holders"][0]["comm"], "qmuxd")

        self.assertFalse(inv_by_path[smdcntl0]["shared_socket"])
        self.assertTrue(inv_by_path[smdcntl0]["busy"])
        self.assertEqual(inv_by_path[smdcntl0]["holders"][0]["comm"], "rild")

        spy_probe_qmuxd.assert_called_once()
        call_kwargs = spy_probe_qmuxd.call_args.kwargs
        self.assertEqual(call_kwargs["path"], sock_path)

        res_by_path = {res["path"]: res for res in report["stage2_results"]}
        self.assertEqual(res_by_path[sock_path]["status"], "VERIFIED")
        self.assertEqual(res_by_path[sock_path]["protocol"], "QMI_QMUXD_IPC")
        self.assertEqual(res_by_path[smdcntl0]["status"], pkg.STANDBY_NODE_BUSY)
        self.assertTrue(state["registered"])
        self.assertEqual(set(state["allocated"]), set(state["released"]))
        self.assertEqual(len(state["allocated"]), 2)

    # 10. Non-qmuxd socket holder is busy; stale socket with no listener -> STANDBY_NO_LISTENER
    def test_qmux_socket_non_qmuxd_holder_busy_and_stale_socket_no_listener(self):
        # A. Non-qmuxd holder on a qmux_socket must still be treated as busy.
        busy_sock = os.path.join(self.qmux_dir, "qmux_busy_socket")
        s_busy = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s_busy.bind(busy_sock)
        s_busy.close()
        self._add_fake_proc(2201, "rild", ["/vendor/bin/hw/rild"], [busy_sock])

        cfg = self._base_config()
        with mock.patch.object(
            probe,
            "probe_qmuxd_socket_endpoint",
            side_effect=AssertionError("Busy socket must not be probed"),
        ):
            runner = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
            code, report = runner.run()

        self.assertEqual(code, 0)
        self.assertEqual(report["status"], pkg.STANDBY_NODE_BUSY)
        self.assertEqual(report["stage2_status"], pkg.STANDBY_NODE_BUSY)
        self.assertTrue(report["inventory"][0]["shared_socket"])
        self.assertTrue(report["inventory"][0]["listener_present"])
        self.assertTrue(report["inventory"][0]["busy"])
        self.assertEqual(report["stage2_results"][0]["status"], pkg.STANDBY_NODE_BUSY)

        # Clean up busy_sock and proc entry before testing stale socket with no listener.
        os.unlink(busy_sock)
        shutil.rmtree(os.path.join(self.proc_root, "2201"))

        # B. Stale socket with exists=True and no listener -> ECONNREFUSED -> STANDBY_NO_LISTENER.
        stale_sock = os.path.join(self.qmux_dir, "qmux_stale_socket")
        s_stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s_stale.bind(stale_sock)
        s_stale.close()

        runner2 = probe.ModemCtrlProbe(cfg, env={pkg.ENV_OPT_IN: "1"})
        code2, report2 = runner2.run()

        self.assertEqual(code2, 0)
        self.assertEqual(report2["status"], pkg.STANDBY_NO_LISTENER)
        self.assertEqual(report2["stage2_status"], pkg.STANDBY_NO_LISTENER)
        self.assertEqual(report2["synthetic_values"], 0)
        self.assertTrue(report2["inventory"][0]["shared_socket"])
        self.assertFalse(report2["inventory"][0]["listener_present"])
        self.assertFalse(report2["inventory"][0]["busy"])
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


if __name__ == "__main__":
    unittest.main()
